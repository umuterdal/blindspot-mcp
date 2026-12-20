"""Regression tests for Dart nested field receiver chains.

``Holder { final Wallet wallet; }`` + ``h.wallet.pay()`` and nested
``Box { final Holder holder; }`` + ``b.holder.wallet.pay()`` resolve to
``Wallet.pay`` even when fields are declared on one-line class bodies.
Unknown fields keep the bare-method fallback (no guessed type).
"""

import unittest

from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy


def _pending(content):
    strategy = DartParsingStrategy()
    _symbols, file_info = strategy.parse_file("dart/sample.dart", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_ONE_LINE = (
    "class Wallet { void pay() {} }\n"
    "class Holder { final Wallet wallet; Holder(this.wallet); }\n"
)


class DartNestedFieldChainTests(unittest.TestCase):
    def test_one_line_field_receiver(self):
        pending = _pending(_ONE_LINE + "void run(Holder h) { h.wallet.pay(); }\n")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_nested_field_receiver(self):
        pending = _pending(
            _ONE_LINE
            + "class Box { final Holder holder; Box(this.holder); }\n"
            + "void run(Box b) { b.holder.wallet.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_multiline_field_receiver(self):
        pending = _pending(
            "class Wallet {\n  void pay() {}\n}\n"
            "class Holder {\n  final Wallet wallet;\n  Holder(this.wallet);\n}\n"
            "void run(Holder h) {\n  h.wallet.pay();\n}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_this_field_chain(self):
        pending = _pending(
            _ONE_LINE
            + "class App {\n"
              "  final Holder holder = Holder(Wallet());\n"
              "  void go() { this.holder.wallet.pay(); }\n"
              "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_unknown_field_does_not_guess(self):
        pending = _pending(
            _ONE_LINE
            + "class Box { final Holder holder; Box(this.holder); }\n"
            + "void run(Box b) { b.missing.pay(); }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
