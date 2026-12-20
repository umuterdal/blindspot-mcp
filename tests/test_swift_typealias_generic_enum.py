"""Regression tests for Swift typealias, generic bounds and enum payloads.

``typealias W = Wallet`` resolves ``w: W`` to ``Wallet``; ``func go<T: Wallet>(t: T)``
types ``t`` as ``Wallet``; enum associated values (``case active(Wallet)``)
type ``if case .active(let w)`` / ``switch case let .active(w)`` bindings.
Unknown bounds or payload types must not guess.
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


class SwiftTypeAliasGenericEnumTests(unittest.TestCase):
    def test_typealias_parameter(self):
        pending = _pending(_WALLET + """
typealias W = Wallet
func go(w: W) { w.pay() }
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "W.pay"), pending)

    def test_generic_bound_parameter(self):
        pending = _pending(_WALLET + """
func go<T: Wallet>(t: T) { t.pay() }
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_generic_bound_unknown_does_not_guess(self):
        pending = _pending(_WALLET + """
func go<T: Missing>(t: T) { t.pay() }
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Missing.pay"), pending)

    def test_enum_if_case_binding(self):
        pending = _pending(_WALLET + """
enum State { case active(Wallet) }
func go(s: State) {
    if case .active(let w) = s { w.pay() }
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_enum_switch_case_binding(self):
        pending = _pending(_WALLET + """
enum State { case active(Wallet) }
func go(s: State) {
    switch s {
    case let .active(w): w.pay()
    default: break
    }
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_enum_unknown_payload_does_not_guess(self):
        pending = _pending(_WALLET + """
enum State { case active(Missing) }
func go(s: State) {
    if case .active(let w) = s { w.pay() }
}
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Missing.pay"), pending)


if __name__ == "__main__":
    unittest.main()
