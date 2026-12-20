"""Regression tests for Swift array element receiver typing.

``xs.first?.pay()`` / ``xs[0].pay()`` / ``for w in xs`` / ``xs.forEach {
w in w.pay() }`` / ``xs.forEach { $0.pay() }`` infer the element type from
``[Wallet]`` parameters and locals. Non-array receivers and unknown
element types must not produce guessed receivers.
"""

import unittest

from blindspot.indexing.strategies.fallback_strategy import (
    FallbackParsingStrategy,
)


def _pending(content):
    _symbols, file_info = FallbackParsingStrategy("swift").parse_file(
        "A.swift", content
    )
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_WALLET = """class Wallet { func pay() {} }
"""


class SwiftArrayElementReceiverTests(unittest.TestCase):
    def test_first_and_subscript_receiver(self):
        pending = _pending(_WALLET + """
func go(xs: [Wallet]) {
    xs.first?.pay()
    xs[0].pay()
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "first.pay"), pending)

    def test_for_in_loop_binding(self):
        pending = _pending(_WALLET + """
func go(xs: [Wallet]) {
    for w in xs { w.pay() }
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_for_each_named_and_dollar0_closure(self):
        pending = _pending(_WALLET + """
func go(xs: [Wallet]) {
    xs.forEach { w in w.pay() }
    xs.forEach { $0.pay() }
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_typed_array_local(self):
        pending = _pending(_WALLET + """
func go() {
    let xs: [Wallet] = []
    xs[0].pay()
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_non_array_does_not_bind(self):
        pending = _pending(_WALLET + """
func go(w: Wallet) {
    for x in w { x.pay() }
}
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "x.pay"), pending)


if __name__ == "__main__":
    unittest.main()
