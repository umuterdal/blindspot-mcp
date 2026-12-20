"""Regression tests for Go local collection and variadic range receivers.

``ws := []*Wallet{}`` / ``var ws []*Wallet`` / ``ws := make([]*Wallet, 0)`` /
``m := map[string]*Wallet{}`` / variadic ``ws ...*Wallet`` bind the range
value variable to the element type so ``w.Pay()`` resolves. Unknown element
types must not guess.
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


class GoCollectionRangeReceiverTests(unittest.TestCase):
    def test_local_slice_literal(self):
        edges = _build({
            "go/a.go": _BASE + """
func go1() {
    ws := []*Wallet{}
    for _, w := range ws { w.Pay() }
}
""",
        })
        self.assertIn(("go1", "Wallet.Pay"), edges)

    def test_local_var_slice(self):
        edges = _build({
            "go/a.go": _BASE + """
func go2() {
    var ws []*Wallet
    for _, w := range ws { w.Pay() }
}
""",
        })
        self.assertIn(("go2", "Wallet.Pay"), edges)

    def test_local_map_and_make(self):
        edges = _build({
            "go/a.go": _BASE + """
func go3() {
    m := map[string]*Wallet{}
    for _, w := range m { w.Pay() }
}
func go4() {
    ws := make([]*Wallet, 0)
    for _, w := range ws { w.Pay() }
}
func go5() {
    m := make(map[string]*Wallet)
    for _, w := range m { w.Pay() }
}
""",
        })
        self.assertIn(("go3", "Wallet.Pay"), edges)
        self.assertIn(("go4", "Wallet.Pay"), edges)
        self.assertIn(("go5", "Wallet.Pay"), edges)

    def test_variadic_parameter(self):
        edges = _build({
            "go/a.go": _BASE + """
func go6(ws ...*Wallet) {
    for _, w := range ws { w.Pay() }
}
""",
        })
        self.assertIn(("go6", "Wallet.Pay"), edges)

    def test_unknown_element_type_does_not_guess(self):
        edges = _build({
            "go/a.go": _BASE + """
func go7() {
    ws := []*Missing{}
    for _, w := range ws { w.Pay() }
}
func go8(xs ...*Missing) {
    for _, w := range xs { w.Pay() }
}
""",
        })
        self.assertNotIn(("go7", "Wallet.Pay"), edges)
        self.assertNotIn(("go8", "Wallet.Pay"), edges)


if __name__ == "__main__":
    unittest.main()
