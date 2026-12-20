"""Regression tests for Swift ``self.m()`` / ``super.m()`` / bare in-class
calls and inherited method qualification.

``class Sub: Wallet`` with ``override func pay() { super.pay() }`` resolves
``super.pay()`` to ``Wallet.pay``; ``self.pay()`` and bare ``pay()`` in a
class body resolve to ``Sub.pay`` (or the nearest superclass that owns it).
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


class SwiftSuperSelfTests(unittest.TestCase):
    def test_super_call_resolves_to_parent_method(self):
        edges = _build_edges({
            "swift/A.swift": (
                "class Wallet {\n  func pay() {}\n}\n"
                "class Sub: Wallet {\n  override func pay() { super.pay() }\n}\n"
            ),
        })
        self.assertIn(("swift/A.swift", "Sub.pay", "swift/A.swift", "Wallet.pay"), edges)

    def test_self_and_bare_in_class_call_resolve_to_own_class(self):
        edges = _build_edges({
            "swift/A.swift": (
                "class Wallet {\n  func pay() {}\n  func go() { self.pay(); pay() }\n}\n"
            ),
        })
        self.assertIn(("swift/A.swift", "Wallet.go", "swift/A.swift", "Wallet.pay"), edges)

    def test_inherited_bare_call_resolves_to_parent_when_not_own(self):
        edges = _build_edges({
            "swift/A.swift": (
                "class Wallet {\n  func pay() {}\n}\n"
                "class Sub: Wallet {\n  func go() { py() }\n  func py() { pay() }\n}\n"
            ),
        })
        self.assertIn(("swift/A.swift", "Sub.py", "swift/A.swift", "Wallet.pay"), edges)

    def test_cross_file_constructor_receiver_still_resolves(self):
        edges = _build_edges({
            "swift/Wallet.swift": "class Wallet {\n  func pay() {}\n}\n",
            "swift/Use.swift": "func run() {\n  let w = Wallet()\n  w.pay()\n}\n",
        })
        self.assertIn(("swift/Use.swift", "run", "swift/Wallet.swift", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
