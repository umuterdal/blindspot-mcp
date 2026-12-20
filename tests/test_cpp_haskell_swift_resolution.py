"""Regression tests for the latest cross-language resolution upgrades.

- C++ namespace-qualified declared types (``app::Money m; m.charge(1)`` and
  ``app::Money* p = ...; p->charge(2)``) resolve to ``app.Money.charge`` and
  not to an identically named class in another namespace.
- Haskell ``import qualified A as X`` maps ``X.charge`` to module ``A``.
- Swift receiver-qualified calls typed from parameters/initializers resolve
  to the declared type's method (``p: Pricer`` -> ``Pricer.price``,
  ``let m = Money()`` -> ``Money.price``).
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


class CppNamespaceQualifiedTypeTests(unittest.TestCase):
    def test_namespace_qualified_declaration_and_pointer(self):
        edges = _build_edges({
            "cpp/Hdr.hpp": (
                "namespace app { class Money { public: int charge(int x); }; }\n"
            ),
            "cpp/impl.cpp": (
                "namespace app { int Money::charge(int x) { return x; } }\n"
            ),
            "cpp/other.hpp": (
                "namespace other { class Money { public: int charge(int x); }; }\n"
            ),
            "cpp/other.cpp": (
                "namespace other { int Money::charge(int x) { return x * 2; } }\n"
            ),
            "cpp/use.cpp": (
                "#include \"Hdr.hpp\"\n"
                "int run() { app::Money m; return m.charge(1); }\n"
                "int run2() { app::Money* p = new app::Money(); return p->charge(2); }\n"
            ),
        })
        self.assertIn(("cpp/use.cpp", "run", "cpp/impl.cpp", "app.Money.charge"), edges)
        self.assertIn(("cpp/use.cpp", "run2", "cpp/impl.cpp", "app.Money.charge"), edges)
        self.assertNotIn(("cpp/use.cpp", "run", "cpp/other.cpp", "other.Money.charge"), edges)


class HaskellQualifiedAliasTests(unittest.TestCase):
    def test_qualified_import_alias_resolves(self):
        edges = _build_edges({
            "hs/A.hs": "module A where\n\ncharge :: Int -> Int\ncharge x = x\n",
            "hs/B.hs": "module B where\n\ncharge :: Int -> Int\ncharge x = x * 2\n",
            "hs/Alias.hs": (
                "module Alias where\n"
                "import qualified A as X\n\n"
                "run :: Int\n"
                "run = X.charge 1\n"
            ),
        })
        self.assertIn(("hs/Alias.hs", "run", "hs/A.hs", "charge"), edges)
        self.assertNotIn(("hs/Alias.hs", "run", "hs/B.hs", "charge"), edges)


class SwiftTypedReceiverTests(unittest.TestCase):
    def test_param_and_initializer_typed_receivers(self):
        edges = _build_edges({
            "swift/Proto.swift": (
                "protocol Pricer {\n"
                "    func price() -> Int\n"
                "}\n"
            ),
            "swift/Impl.swift": (
                "class Money: Pricer {\n"
                "    func price() -> Int { return 1 }\n"
                "}\n"
            ),
            "swift/UseP.swift": (
                "func run(p: Pricer) -> Int {\n"
                "    return p.price()\n"
                "}\n"
                "func go() -> Int {\n"
                "    let m = Money()\n"
                "    return m.price()\n"
                "}\n"
            ),
        })
        self.assertIn(("swift/UseP.swift", "run", "swift/Proto.swift", "Pricer.price"), edges)
        self.assertIn(("swift/UseP.swift", "go", "swift/Impl.swift", "Money.price"), edges)


if __name__ == "__main__":
    unittest.main()
