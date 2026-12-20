"""Regression tests for Go same-file function return receiver chains.

``make().Pay()`` and ``w := make(); w.Pay()`` where ``func make() *Wallet``
resolve to ``Wallet.Pay``; method return chains (``h.Get().Pay()``) work via
the existing chain marker. Unknown return types must not guess.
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
                tuple(r)
                for r in conn.execute(
                    """
                    SELECT sc.path, s_caller.short_name, cl.path, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    JOIN files sc ON sc.id = s_caller.file_id
                    JOIN files cl ON cl.id = s_called.file_id
                    """
                ).fetchall()
            }
        return edges
    finally:
        tmp.cleanup()


_GO_BASE = """package main

type Wallet struct{}
func (w *Wallet) Pay() {}
func make() *Wallet { return &Wallet{} }
"""


class GoFunctionReturnChainTests(unittest.TestCase):
    def test_direct_call_chain(self):
        edges = _build({
            "go/a.go": _GO_BASE + """
func go1() { make().Pay() }
""",
        })
        self.assertIn(("go/a.go", "go1", "go/a.go", "Wallet.Pay"), edges)

    def test_local_binding_chain(self):
        edges = _build({
            "go/a.go": _GO_BASE + """
func go2() {
    w := make()
    w.Pay()
}
""",
        })
        self.assertIn(("go/a.go", "go2", "go/a.go", "Wallet.Pay"), edges)

    def test_method_return_chain(self):
        edges = _build({
            "go/a.go": _GO_BASE + """
type Holder struct{}
func (h *Holder) Get() *Wallet { return nil }
func go3(h *Holder) { h.Get().Pay() }
""",
        })
        self.assertIn(("go/a.go", "go3", "go/a.go", "Wallet.Pay"), edges)

    def test_unknown_return_type_does_not_guess(self):
        edges = _build({
            "go/a.go": """package main

func makeUnknown() *Missing { return nil }
func go4() { makeUnknown().Pay() }
""",
        })
        self.assertNotIn(("go/a.go", "go4", "go/a.go", "Missing.Pay"), edges)
        self.assertNotIn(("go/a.go", "go4", "go/a.go", "Wallet.Pay"), edges)


if __name__ == "__main__":
    unittest.main()
