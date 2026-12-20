"""Regression tests for Go embedded-struct field chains and promotion.

Go exposes field chains (`p.base.Save()`) and promotes methods of anonymous
embedded fields (`Pricing{Base}` -> `p.Save()` calls `Base.Save`). Calls on
the outer type must resolve to the embedded type that owns the method,
while a method declared directly on the outer type still wins.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(textwrap.dedent(content).lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT sc.path, s_caller.short_name,
                       cl.path, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                JOIN files sc ON sc.id = s_caller.file_id
                JOIN files cl ON cl.id = s_called.file_id
                """
            ).fetchall()
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


class GoEmbeddedStructTests(unittest.TestCase):
    def test_embedded_field_call_chain_resolves_cross_file(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "base.go": (
                "package main\n\n"
                "type Base struct{}\n\n"
                "func (b *Base) Save() {}\n"
            ),
            "pricing.go": (
                "package main\n\n"
                "type Pricing struct {\n"
                "\tbase Base\n"
                "}\n\n"
                "func (p *Pricing) Run() { p.base.Save() }\n"
            ),
        })
        self.assertIn(("pricing.go", "Pricing.Run", "base.go", "Base.Save"), edges)
        self.assertNotIn(("pricing.go", "Pricing.Run", "base.go", "Base.base"), edges)

    def test_promoted_method_on_embedded_struct_resolves_cross_file(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "base.go": (
                "package main\n\n"
                "type Base struct{}\n\n"
                "func (b *Base) Save() {}\n"
            ),
            "pricing.go": (
                "package main\n\n"
                "type Pricing struct {\n"
                "\tBase\n"
                "}\n\n"
                "func (p *Pricing) Run() { p.Save() }\n"
            ),
        })
        self.assertIn(("pricing.go", "Pricing.Run", "base.go", "Base.Save"), edges)
        self.assertNotIn(("pricing.go", "Pricing.Run", "pricing.go", "Pricing.Save"), edges)

    def test_own_method_wins_over_embedded_promotion(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "base.go": (
                "package main\n\n"
                "type Base struct{}\n\n"
                "func (b *Base) Save() {}\n"
            ),
            "pricing.go": (
                "package main\n\n"
                "type Pricing struct {\n"
                "\tBase\n"
                "}\n\n"
                "func (p *Pricing) Save() {}\n"
                "func (p *Pricing) Run() { p.Save() }\n"
            ),
        })
        self.assertIn(("pricing.go", "Pricing.Run", "pricing.go", "Pricing.Save"), edges)
        self.assertNotIn(("pricing.go", "Pricing.Run", "base.go", "Base.Save"), edges)


if __name__ == "__main__":
    unittest.main()
