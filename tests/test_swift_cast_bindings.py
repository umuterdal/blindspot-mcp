"""Regression tests for Swift conditional cast bindings.

``if let w = x as? Wallet { w.pay() }``, ``guard let w = x as! Wallet`` and
``case let w as Wallet:`` type the bound variable as ``Wallet``. Unknown
cast targets must not guess (and must not inherit the source variable type).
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


class SwiftCastBindingTests(unittest.TestCase):
    def test_if_let_as_optional(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                "func go(x: Any) { if let w = x as? Wallet { w.pay() } }\n"
            ),
        })
        self.assertIn(("go", "Wallet.pay"), edges)

    def test_guard_let_as_forced(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                "func go(x: Any) { guard let w = x as! Wallet else { return }; w.pay() }\n"
            ),
        })
        self.assertIn(("go", "Wallet.pay"), edges)

    def test_switch_case_let_as(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                "func go(x: Any) { switch x { case let w as Wallet: w.pay(); default: break } }\n"
            ),
        })
        self.assertIn(("go", "Wallet.pay"), edges)

    def test_unknown_cast_target_does_not_guess(self):
        edges = _build({
            "swift/a.swift": _WALLET + (
                "func go(x: Any) { if let w = x as? Missing { w.pay() } }\n"
            ),
        })
        self.assertNotIn(("go", "Wallet.pay"), edges)
        self.assertNotIn(("go", "Any.pay"), edges)


if __name__ == "__main__":
    unittest.main()
