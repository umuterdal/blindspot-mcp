"""Regression tests for Go struct-field local assignments.

``w := h.W`` where ``Holder`` declares ``W *Wallet`` must type ``w`` as
``Wallet`` so ``w.Pay()`` resolves to ``Wallet.Pay``. Unknown fields do
not guess.
"""

import unittest

from blindspot.indexing.strategies.go_strategy import GoParsingStrategy


def _pending(content):
    strategy = GoParsingStrategy()
    _symbols, file_info = strategy.parse_file("go/sample.go", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_HEADER = """package a
type Wallet struct{}
func (w *Wallet) Pay() {}
type Inner struct{ W *Wallet }
type Holder struct{ W *Wallet; Inner Inner }
"""


class GoStructFieldLocalTests(unittest.TestCase):
    def test_local_from_struct_field_resolves_method(self):
        pending = _pending(_HEADER + """
func run(h *Holder) {
    w := h.W
    w.Pay()
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_nested_struct_field_local(self):
        pending = _pending(_HEADER + """
func run(h *Holder) {
    w := h.Inner.W
    w.Pay()
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_unknown_field_does_not_guess(self):
        pending = _pending(_HEADER + """
func run(h *Holder) {
    w := h.Missing
    w.Pay()
}
""")
        self.assertNotIn(("run", "Wallet.Pay"), pending)


if __name__ == "__main__":
    unittest.main()
