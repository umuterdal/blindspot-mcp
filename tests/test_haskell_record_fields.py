"""Regression tests for Haskell record field indexing and call resolution.

``data Box = Box { wallet :: Wallet }`` indexes ``Box.wallet`` as a method
symbol, and a bare field application ``wallet b`` resolves to
``Box.wallet``. A top-level function with the same name (``amount``)
shadows the field selector, so ``amount (wallet b)`` resolves ``amount`` to
the function and ``wallet`` to the field. Ambiguous field owners across
types do not guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _symbols(content):
    from blindspot.indexing.strategies.fallback_strategy import (
        FallbackParsingStrategy,
    )

    symbols, _info = FallbackParsingStrategy("haskell").parse_file(
        "hs/A.hs", content
    )
    return {k.split("::")[-1]: v for k, v in symbols.items()}


def _build_edges(files):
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


_SRC = (
    "module A where\n"
    "data Wallet = Wallet { amount :: Int }\n"
    "data Box = Box { wallet :: Wallet }\n"
    "amount :: Wallet -> Int\n"
    "amount _ = 1\n"
    "app :: Box -> Int\n"
    "app b = amount (wallet b)\n"
)


class HaskellRecordFieldTests(unittest.TestCase):
    def test_record_fields_indexed_as_type_methods(self):
        by_name = _symbols(_SRC)
        self.assertEqual(by_name["Box.wallet"].type, "method")
        self.assertEqual(by_name["Wallet.amount"].type, "method")

    def test_field_application_resolves_to_field_method(self):
        edges = _build_edges({"hs/A.hs": _SRC})
        self.assertIn(("hs/A.hs", "app", "hs/A.hs", "Box.wallet"), edges)

    def test_function_shadows_same_named_field(self):
        edges = _build_edges({"hs/A.hs": _SRC})
        self.assertIn(("hs/A.hs", "app", "hs/A.hs", "amount"), edges)

    def test_cross_file_record_field(self):
        edges = _build_edges({
            "hs/Wallet.hs": (
                "module Wallet where\n"
                "data Wallet = Wallet { amount :: Int }\n"
            ),
            "hs/Box.hs": (
                "module Box where\n"
                "import Wallet\n"
                "data Box = Box { wallet :: Wallet }\n"
            ),
            "hs/App.hs": (
                "module App where\n"
                "import Wallet\n"
                "import Box\n"
                "app :: Box -> Int\n"
                "app b = amount (wallet b)\n"
            ),
        })
        self.assertIn(("hs/App.hs", "app", "hs/Box.hs", "Box.wallet"), edges)
        self.assertIn(("hs/App.hs", "app", "hs/Wallet.hs", "Wallet.amount"), edges)

    def test_ambiguous_field_owners_do_not_guess(self):
        edges = _build_edges({
            "hs/A.hs": (
                "module A where\n"
                "data Wallet = Wallet\n"
                "data Box = Box { wallet :: Wallet }\n"
                "data Bag = Bag { wallet :: Wallet }\n"
                "app :: Box -> Int\n"
                "app b = wallet b\n"
            ),
        })
        self.assertNotIn(("hs/A.hs", "app", "hs/A.hs", "Box.wallet"), edges)
        self.assertNotIn(("hs/A.hs", "app", "hs/A.hs", "Bag.wallet"), edges)

    def test_multiline_record_fields_indexed(self):
        by_name = _symbols(
            "module A where\n"
            "data Box = Box\n"
            "  { wallet :: Wallet\n"
            "  , count :: Int\n"
            "  }\n"
        )
        self.assertIn("Box.wallet", by_name)
        self.assertIn("Box.count", by_name)


if __name__ == "__main__":
    unittest.main()
