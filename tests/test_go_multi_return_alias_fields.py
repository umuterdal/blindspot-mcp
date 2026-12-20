"""Regression tests for Go multi-return typing, type aliases and func-field
return chains.

``func makeIt() (*Wallet, error)`` types the first assignment target;
``type W = Wallet`` / ``type W Wallet`` resolve receivers to ``Wallet``;
``struct { Fn func() Wallet }`` lets ``h.Fn().Pay()`` resolve to
``Wallet.Pay``. Unknown/error/generic types must not guess, and the second
return value must not be typed as the first.
"""

import unittest

from blindspot.indexing.strategies.go_strategy import GoParsingStrategy


def _pending(content):
    _symbols, file_info = GoParsingStrategy().parse_file("a.go", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_WALLET = """package app

type Wallet struct{}

func (w *Wallet) Pay() {}
"""


class GoMultiReturnAliasFieldTests(unittest.TestCase):
    def test_multi_return_first_value_typed(self):
        pending = _pending(_WALLET + """
func makeIt() (*Wallet, error) { return nil, nil }

func go() {
    w, err := makeIt()
    if err != nil { return }
    w.Pay()
}
""")
        self.assertIn(("go", "Wallet.Pay"), pending)
        self.assertIn(("go", "makeIt"), pending)

    def test_multi_return_second_value_not_typed(self):
        pending = _pending(_WALLET + """
func makeIt() (error, *Wallet) { return nil, nil }

func go() {
    err, w := makeIt()
    w.Pay()
    err.Pay()
}
""")
        self.assertNotIn(("go", "Wallet.Pay"), pending)

    def test_type_alias_receiver(self):
        pending = _pending(_WALLET + """
type W = Wallet

func go(w *W) { w.Pay() }
""")
        self.assertIn(("go", "Wallet.Pay"), pending)
        self.assertNotIn(("go", "W.Pay"), pending)

    def test_defined_type_receiver(self):
        pending = _pending(_WALLET + """
type W Wallet

func go(w *W) { w.Pay() }
""")
        self.assertIn(("go", "Wallet.Pay"), pending)

    def test_unknown_alias_does_not_guess(self):
        pending = _pending(_WALLET + """
func go(w *Missing) { w.Pay() }
""")
        self.assertNotIn(("go", "Wallet.Pay"), pending)

    def test_struct_func_field_return_chain(self):
        pending = _pending(_WALLET + """
type Holder struct { Fn func() Wallet }

func go(h *Holder) { h.Fn().Pay() }
""")
        self.assertIn(("go", "Wallet.Pay"), pending)

    def test_struct_func_field_multi_return_chain(self):
        pending = _pending(_WALLET + """
type Holder struct { Fn func() (*Wallet, error) }

func go(h *Holder) { h.Fn().Pay() }
""")
        self.assertIn(("go", "Wallet.Pay"), pending)

    def test_struct_func_field_unknown_return_does_not_guess(self):
        pending = _pending(_WALLET + """
type Holder struct { Fn func() Missing }

func go(h *Holder) { h.Fn().Pay() }
""")
        self.assertNotIn(("go", "Wallet.Pay"), pending)
        self.assertNotIn(("go", "Missing.Pay"), pending)

    def test_embedded_interface_promotion(self):
        pending = _pending(_WALLET + """
type Base interface { Pay() }
type Sub interface {
    Base
    Name() string
}

func go(s Sub) { s.Pay() }
""")
        self.assertIn(("go", "Base.Pay"), pending)


if __name__ == "__main__":
    unittest.main()
