"""Regression tests for Go generic type literal inference.

``b := &Box[int]{...}``, ``c := Box[int]{...}`` and
``var d *Box[int] = &Box[int]{...}`` must type the variable as ``Box`` so
receiver calls resolve to ``Box.Get`` instead of vanishing.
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


class GoGenericLiteralTests(unittest.TestCase):
    def test_generic_composite_literals_resolve_receiver_method(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "box/box.go": (
                "package box\n\n"
                "type Box[T any] struct{ V T }\n\n"
                "func (b *Box[T]) Get() T { return b.V }\n"
            ),
            "main.go": (
                "package main\n\n"
                "import \"example.com/app/box\"\n\n"
                "func Run() int {\n"
                "\tb := &box.Box[int]{V: 1}\n"
                "\tc := box.Box[int]{V: 2}\n"
                "\tvar d *box.Box[int] = &box.Box[int]{V: 3}\n"
                "\treturn b.Get() + c.Get() + d.Get()\n"
                "}\n"
            ),
        })
        self.assertIn(("main.go", "Run", "box/box.go", "Box.Get"), edges)

    def test_generic_literal_same_file(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "main.go": (
                "package main\n\n"
                "type Box[T any] struct{ V T }\n\n"
                "func (b *Box[T]) Get() T { return b.V }\n\n"
                "func Run() int {\n"
                "\tb := &Box[int]{V: 1}\n"
                "\tc := Box[string]{V: \"a\"}\n"
                "\tvar d *Box[float64] = &Box[float64]{V: 3}\n"
                "\treturn b.Get() + len(c.Get()) + int(d.Get())\n"
                "}\n"
            ),
        })
        self.assertIn(("main.go", "Run", "main.go", "Box.Get"), edges)


if __name__ == "__main__":
    unittest.main()
