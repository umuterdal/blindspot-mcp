"""Regression tests for Swift stored-property receiver chains.

``struct Box { let wallet: Wallet }`` with ``func run(b: Box) { b.wallet.pay() }``
resolves to ``Wallet.pay`` via the stored property type. Local initializers
(``let b = Box(...)``), property aliases (``let w = b.wallet``) and
``self.wallet.pay()`` use the same typing. Unknown, conflicting, computed
and closure-typed properties do not guess.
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


def _pending(content, path="swift/Props.swift"):
    from blindspot.indexing.strategies.fallback_strategy import (
        FallbackParsingStrategy,
    )

    _, file_info = FallbackParsingStrategy("swift").parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class SwiftPropertyReceiverTests(unittest.TestCase):
    def test_two_level_property_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Credit { var wallet: Wallet = Wallet() }\n"
            "class Bank {\n"
            "  var credit: Credit = Credit()\n"
            "  func go() { credit.wallet.pay() }\n"
            "}\n"
        )
        self.assertIn(("Bank.go", "Wallet.pay"), pending)
        self.assertNotIn(("Bank.go", "Credit.pay"), pending)

    def test_implicit_self_property_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Bank {\n"
            "  var wallet: Wallet = Wallet()\n"
            "  func go() { wallet.pay() }\n"
            "}\n"
        )
        self.assertIn(("Bank.go", "Wallet.pay"), pending)

    def test_custom_method_return_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Bank {\n"
            "  var wallet: Wallet = Wallet()\n"
            "  func getWallet() -> Wallet { return wallet }\n"
            "  func go() { getWallet().pay(); self.getWallet().pay() }\n"
            "}\n"
        )
        self.assertIn(("Bank.go", "Wallet.pay"), pending)
        self.assertNotIn(("Bank.go", "getWallet.pay"), pending)

    def test_static_factory_return_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Factory { static func make() -> Wallet { Wallet() } }\n"
            "class Bank {\n"
            "  func go() { Factory.make().pay(); let w = Factory.make(); w.pay() }\n"
            "}\n"
        )
        self.assertIn(("Bank.go", "Wallet.pay"), pending)
        self.assertNotIn(("Bank.go", "make.pay"), pending)

    def test_unknown_static_factory_does_not_guess(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Bank { func go() { Unknown.make().pay() } }\n"
        )
        self.assertNotIn(("Bank.go", "Wallet.pay"), pending)

    def test_unknown_chain_does_not_guess(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Credit { var wallet: Wallet = Wallet() }\n"
            "class Bank {\n"
            "  var credit: Credit = Credit()\n"
            "  func go() { missing.pay(); credit.missing.pay() }\n"
            "}\n"
        )
        self.assertNotIn(("Bank.go", "Wallet.pay"), pending)
        self.assertNotIn(("Bank.go", "Credit.pay"), pending)

    def test_param_property_chain_qualifies_member(self):
        pending = _pending(
            "struct Box { let wallet: Wallet }\n"
            "class Wallet { func pay() {} }\n"
            "func run(b: Box) { b.wallet.pay() }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "pay"), pending)

    def test_local_initializer_property_chain_qualifies_member(self):
        pending = _pending(
            "struct Box { let wallet: Wallet }\n"
            "class Wallet { func pay() {} }\n"
            "func run2() {\n"
            "  let b = Box(wallet: Wallet())\n"
            "  b.wallet.pay()\n"
            "}\n"
        )
        self.assertIn(("run2", "Wallet.pay"), pending)
        self.assertNotIn(("run2", "pay"), pending)

    def test_local_property_alias_inherits_type(self):
        pending = _pending(
            "struct Box { let wallet: Wallet }\n"
            "class Wallet { func pay() {} }\n"
            "func run(b: Box) {\n"
            "  let w = b.wallet\n"
            "  w.pay()\n"
            "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "pay"), pending)

    def test_self_property_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Box {\n"
            "  let wallet: Wallet\n"
            "  func run() { self.wallet.pay() }\n"
            "}\n"
        )
        self.assertIn(("Box.run", "Wallet.pay"), pending)
        self.assertNotIn(("Box.run", "pay"), pending)

    def test_self_property_alias_inherits_type(self):
        pending = _pending(
            "class Wallet { func pay() {} }\n"
            "class Box {\n"
            "  let wallet: Wallet\n"
            "  func go() { let w = self.wallet; w.pay() }\n"
            "}\n"
        )
        self.assertIn(("Box.go", "Wallet.pay"), pending)

    def test_unknown_and_conflicting_types_do_not_guess(self):
        unknown_box = _pending("func run(b: Box) { b.wallet.pay() }\n")
        self.assertNotIn(("run", "Wallet.pay"), unknown_box)
        conflicting_wallet = _pending(
            "struct Box { let wallet: Wallet }\n"
            "class Wallet { func pay() {} }\n"
            "struct Wallet { func pay() {} }\n"
            "func run(b: Box) { b.wallet.pay() }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), conflicting_wallet)
        conflicting_box = _pending(
            "struct Box { let wallet: Wallet }\n"
            "class Box { let wallet: Wallet }\n"
            "class Wallet { func pay() {} }\n"
            "func run(b: Box) { b.wallet.pay() }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), conflicting_box)

    def test_computed_and_closure_properties_do_not_guess(self):
        computed = _pending(
            "struct Box {\n"
            "  var wallet: Wallet { get { return Wallet() } }\n"
            "}\n"
            "class Wallet { func pay() {} }\n"
            "func run(b: Box) { b.wallet.pay() }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), computed)
        closure = _pending(
            "struct Box { let wallet: (Int) -> Wallet }\n"
            "class Wallet { func pay() {} }\n"
            "func run(b: Box) { b.wallet.pay() }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), closure)

    def test_property_chain_edge_resolves_to_class_method(self):
        edges = _build_edges({
            "swift/Wallet.swift": "class Wallet {\n  func pay() {}\n}\n",
            "swift/Props.swift": (
                "struct Box { let wallet: Wallet }\n"
                "func run(b: Box) { b.wallet.pay() }\n"
                "func run2(b: Box) { let w = b.wallet; w.pay() }\n"
            ),
        })
        self.assertIn(
            ("swift/Props.swift", "run", "swift/Wallet.swift", "Wallet.pay"),
            edges,
        )
        self.assertIn(
            ("swift/Props.swift", "run2", "swift/Wallet.swift", "Wallet.pay"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
