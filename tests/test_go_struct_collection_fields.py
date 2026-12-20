"""Regression tests for Go struct collection-field range receivers.

``type Holder struct { Ws []*Wallet }`` with
``for _, w := range h.Ws { w.Pay() }`` resolves ``Wallet.Pay`` (map fields
and nested struct chains too). Unknown element types and direct field
receiver calls must not guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _build(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content.lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            edges = {
                (r[0], r[1])
                for r in conn.execute(
                    """
                    SELECT s_caller.short_name, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    """
                ).fetchall()
            }
        return edges
    finally:
        tmp.cleanup()


_BASE = """package main

type Wallet struct{}
func (w *Wallet) Pay() {}
"""


class GoStructCollectionFieldTests(unittest.TestCase):
    def test_slice_field_range(self):
        edges = _build({
            "go/a.go": _BASE + """
type Holder struct { Ws []*Wallet }
func go1(h *Holder) { for _, w := range h.Ws { w.Pay() } }
""",
        })
        self.assertIn(("go1", "Wallet.Pay"), edges)

    def test_map_field_range(self):
        edges = _build({
            "go/a.go": _BASE + """
type Holder struct { M map[string]*Wallet }
func go2(h *Holder) { for _, w := range h.M { w.Pay() } }
""",
        })
        self.assertIn(("go2", "Wallet.Pay"), edges)

    def test_nested_struct_field_range(self):
        edges = _build({
            "go/a.go": _BASE + """
type Inner struct { Ws []*Wallet }
type Holder struct { In *Inner }
func go3(h *Holder) { for _, w := range h.In.Ws { w.Pay() } }
""",
        })
        self.assertIn(("go3", "Wallet.Pay"), edges)

    def test_unknown_element_field_does_not_guess(self):
        edges = _build({
            "go/a.go": _BASE + """
type Holder struct { Ws []*Missing }
func go4(h *Holder) { for _, w := range h.Ws { w.Pay() } }
""",
        })
        self.assertNotIn(("go4", "Wallet.Pay"), edges)
        self.assertNotIn(("go4", "Missing.Pay"), edges)

    def test_field_itself_is_not_a_receiver(self):
        edges = _build({
            "go/a.go": _BASE + """
type Holder struct { Ws []*Wallet }
func go5(h *Holder) { h.Ws.Pay() }
""",
        })
        self.assertNotIn(("go5", "Wallet.Pay"), edges)


if __name__ == "__main__":
    unittest.main()
