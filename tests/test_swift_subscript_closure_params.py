"""Regression tests for Swift dictionary-subscript and typed-closure params.

``d: [String: Wallet]`` with ``if let w = d["a"] { w.pay() }`` and
``let f: (Wallet) -> Void = { w in w.pay() }`` resolve to ``Wallet.pay``.
Unknown dictionary value types must not guess.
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


_WALLET = "class Wallet { func pay() {} }\n"


class SwiftSubscriptClosureParamTests(unittest.TestCase):
    def test_dict_subscript_optional_binding(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                'func go(d: [String: Wallet]) {\n'
                '  if let w = d["a"] { w.pay() }\n'
                '}\n'
            ),
        })
        self.assertIn(("go", "Wallet.pay"), edges)

    def test_dict_subscript_local_binding(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                'func go2(d: [String: Wallet]) {\n'
                '  let w = d["a"]\n'
                '  w.pay()\n'
                '}\n'
            ),
        })
        self.assertIn(("go2", "Wallet.pay"), edges)

    def test_typed_closure_literal_param(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                "func go3() {\n"
                "  let f: (Wallet) -> Void = { w in w.pay() }\n"
                "  f(Wallet())\n"
                "}\n"
            ),
        })
        self.assertIn(("go3", "Wallet.pay"), edges)

    def test_unknown_dict_value_type_does_not_guess(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                'func go4(d: [String: Missing]) {\n'
                '  if let w = d["a"] { w.pay() }\n'
                '}\n'
            ),
        })
        self.assertNotIn(("go4", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
