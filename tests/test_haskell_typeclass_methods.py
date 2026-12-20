"""Regression tests for Haskell typeclass method indexing and resolution.

- Indented ``name :: ...`` signatures and default implementations inside
  ``class C a where`` produce ``C.name`` method symbols (not dropped as
  indented lines).
- A bare call ``pay (Money 1)`` in a top-level function resolves to
  ``Payable.pay`` via suffix matching, and not to a same-named function in
  another language.
- The typeclass block closes when indentation returns to the header level.
- Cross-file typeclass methods resolve via the suffix index.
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


def _symbols_for(rel, content):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        path = os.path.join(tmp.name, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(textwrap.dedent(content).lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            return conn.execute(
                "SELECT symbol_id, short_name, type, line, signature "
                "FROM symbols"
            ).fetchall()
    finally:
        tmp.cleanup()


class HaskellTypeclassExtractionTests(unittest.TestCase):
    def test_class_method_signature_extracted(self):
        rows = _symbols_for(
            "hs/A.hs",
            "module A where\n"
            "\n"
            "class Payable a where\n"
            "  pay :: a -> Int\n"
            "\n"
            "run :: Int\n"
            "run = 1\n",
        )
        by_id = {row[0]: row for row in rows}
        self.assertIn("hs/A.hs::Payable.pay", by_id)
        sym = by_id["hs/A.hs::Payable.pay"]
        self.assertEqual(sym[2], "method")
        self.assertEqual(sym[3], 4)
        self.assertEqual(sym[4], "pay :: a -> Int")

    def test_default_implementation_extracted(self):
        rows = _symbols_for(
            "hs/C.hs",
            "module C where\n"
            "\n"
            "class C a where\n"
            "  go :: a -> Int\n"
            "  go x = 1\n",
        )
        by_id = {row[0]: row for row in rows}
        self.assertIn("hs/C.hs::C.go", by_id)
        self.assertEqual(by_id["hs/C.hs::C.go"][2], "method")
        # Signature line is the canonical location for the method.
        self.assertEqual(by_id["hs/C.hs::C.go"][3], 4)

    def test_class_scope_closes_on_dedent(self):
        rows = _symbols_for(
            "hs/C.hs",
            "module C where\n"
            "\n"
            "class C a where\n"
            "  go :: a -> Int\n"
            "  go x = 1\n"
            "\n"
            "other :: Int\n"
            "other = 1\n",
        )
        names = {row[1] for row in rows}
        self.assertIn("C.go", names)
        self.assertNotIn("C.other", names)
        self.assertIn("other", names)


class HaskellTypeclassResolutionTests(unittest.TestCase):
    def test_call_resolves_to_typeclass_method(self):
        edges = _build_edges({
            "hs/A.hs": (
                "module A where\n"
                "\n"
                "class Payable a where\n"
                "  pay :: a -> Int\n"
                "\n"
                "instance Payable Money where\n"
                "  pay m = 1\n"
                "\n"
                "newtype Money = Money Int\n"
                "\n"
                "run :: Int\n"
                "run = pay (Money 1)\n"
            ),
        })
        self.assertIn(
            ("hs/A.hs", "run", "hs/A.hs", "Payable.pay"), edges
        )

    def test_default_implementation_call_resolves(self):
        edges = _build_edges({
            "hs/C.hs": (
                "module C where\n"
                "\n"
                "class C a where\n"
                "  go :: a -> Int\n"
                "  go x = 1\n"
                "\n"
                "run :: Int\n"
                "run = go 1\n"
            ),
        })
        self.assertIn(("hs/C.hs", "run", "hs/C.hs", "C.go"), edges)

    def test_cross_file_typeclass_method_resolves(self):
        edges = _build_edges({
            "hs/M2.hs": (
                "module M2 where\n"
                "\n"
                "class D a where\n"
                "  fee :: a -> Int\n"
            ),
            "hs/M1.hs": (
                "module M1 where\n"
                "import M2\n"
                "\n"
                "newtype Money = Money Int\n"
                "\n"
                "run :: Int\n"
                "run = fee (Money 1)\n"
            ),
        })
        self.assertIn(("hs/M1.hs", "run", "hs/M2.hs", "D.fee"), edges)

    def test_call_does_not_link_to_other_language_pay(self):
        edges = _build_edges({
            "hs/A.hs": (
                "module A where\n"
                "\n"
                "class Payable a where\n"
                "  pay :: a -> Int\n"
                "\n"
                "run :: Int\n"
                "run = pay 1\n"
            ),
            "py/pay.py": "def pay(x):\n    return x\n",
        })
        self.assertIn(("hs/A.hs", "run", "hs/A.hs", "Payable.pay"), edges)
        self.assertFalse(
            [e for e in edges if e[2] == "py/pay.py"],
            f"Haskell call must not link to Python pay: {edges}",
        )

    def test_free_function_calls_still_resolve(self):
        edges = _build_edges({
            "hs/A.hs": (
                "module A where\n"
                "\n"
                "charge :: Int -> Int\n"
                "charge x = x\n"
                "\n"
                "helper :: Int -> Int\n"
                "helper x = x + 1\n"
                "\n"
                "run :: Int\n"
                "run = charge (helper 1)\n"
            ),
        })
        self.assertIn(("hs/A.hs", "run", "hs/A.hs", "charge"), edges)
        self.assertIn(("hs/A.hs", "run", "hs/A.hs", "helper"), edges)


if __name__ == "__main__":
    unittest.main()
