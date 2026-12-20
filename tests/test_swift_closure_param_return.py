"""Regression tests for Swift closure parameters typed by their return type.

``func go(make: () -> Wallet) { make().pay() }`` binds ``make`` to
``Wallet`` so ``make().pay()`` and ``let w = make(); w.pay()`` resolve to
``Wallet.pay``. Unknown, tuple, array, missing or conflicting type
declarations do not guess.
"""

import os
import sqlite3
import tempfile
import unittest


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


def _pending(content, path="swift/Closure.swift"):
    from blindspot.indexing.strategies.fallback_strategy import (
        FallbackParsingStrategy,
    )

    _, file_info = FallbackParsingStrategy("swift").parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class SwiftClosureParamReturnTests(unittest.TestCase):
    def test_simple_closure_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class App {\n"
            "  func go(make: () -> Wallet) { make().pay() }\n"
            "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "pay"), pending)

    def test_escaping_closure_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class App {\n"
            "  func go(make: @escaping () -> Wallet) { make().pay() }\n"
            "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_sendable_async_closure_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class App {\n"
            "  func go(make: @Sendable (Int) async throws -> Wallet?) {\n"
            "    make(1)?.pay()\n"
            "  }\n"
            "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_local_bound_from_closure_call_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class App {\n"
            "  func go(make: () -> Wallet) { let w = make(); w.pay() }\n"
            "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_optional_closure_param_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class App {\n"
            "  func go(make: ((Int) -> Wallet)?) { make?(1)?.pay() }\n"
            "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_unknown_tuple_and_array_returns_do_not_guess(self):
        for param_type in ("() -> (Wallet, Int)", "() -> [Wallet]", "() -> ?"):
            with self.subTest(param_type=param_type):
                pending = _pending(
                    "class Wallet { func pay() {} }\n"
                    "class App {\n"
                    f"  func go(make: {param_type}) {{ make().pay() }}\n"
                    "}\n"
                )
                self.assertNotIn(("App.go", "Wallet.pay"), pending)

    def test_missing_or_conflicting_wallet_type_does_not_guess(self):
        missing = _pending(
            "class App {\n"
            "  func go(make: () -> Wallet) { make().pay() }\n"
            "}\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), missing)
        conflicting = _pending(
            "class Wallet { func pay() {} }\n"
            "struct Wallet { func pay() {} }\n"
            "class App {\n"
            "  func go(make: () -> Wallet) { make().pay() }\n"
            "}\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), conflicting)

    def test_closure_param_edge_resolves_to_class_method(self):
        edges = _build_edges({
            "swift/Wallet.swift": "class Wallet {\n  func pay() {}\n}\n",
            "swift/Closure.swift": (
                "class Wallet { func pay() {} }\n"
                "class App {\n"
                "  func go(make: () -> Wallet) { make().pay() }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("swift/Closure.swift", "App.go", "swift/Closure.swift", "Wallet.pay"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
