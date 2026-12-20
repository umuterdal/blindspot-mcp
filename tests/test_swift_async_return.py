"""Regression tests for Swift factory calls returning a declared type.

``let w = await load(); w.pay()`` where ``func load() async -> Wallet``
binds ``w`` to ``Wallet`` so the call resolves to ``Wallet.pay``.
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


def _pending(content, path="swift/Async.swift"):
    from blindspot.indexing.strategies.fallback_strategy import (
        FallbackParsingStrategy,
    )

    _, file_info = FallbackParsingStrategy("swift").parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class SwiftAsyncReturnTests(unittest.TestCase):
    def test_await_factory_call_binds_local_type(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "func load() async -> Wallet { return Wallet() }\n"
            "func run() async { let w = await load(); w.pay() }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "pay"), pending)

    def test_sync_factory_call_binds_local_type(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "func load() -> Wallet { return Wallet() }\n"
            "func run() { let w = load(); w.pay() }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_async_throws_and_optional_try_await(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "func load() async throws -> Wallet? { return nil }\n"
            "func run() async { let w = try await load(); w.pay() }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_unknown_return_emits_no_typed_edge(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "func load() -> [Wallet] { return [] }\n"
            "func run() { let w = load(); w.pay() }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)
        self.assertIn(("run", "load"), pending)

    def test_async_factory_edge_resolves_to_class_method(self):
        edges = _build_edges({
            "swift/Wallet.swift": "class Wallet {\n  func pay() {}\n}\n",
            "swift/Async.swift": (
                "class Wallet { func pay() {} }\n"
                "func load() async -> Wallet { return Wallet() }\n"
                "func run() async { let w = await load(); w.pay() }\n"
            ),
        })
        self.assertIn(
            ("swift/Async.swift", "run", "swift/Async.swift", "Wallet.pay"), edges
        )


if __name__ == "__main__":
    unittest.main()
