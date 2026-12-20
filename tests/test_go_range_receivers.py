"""Regression tests for Go range-loop receiver typing.

``for _, w := range ws`` where ``ws`` is a slice/array/map parameter with a
concrete element/value type must type ``w`` as that element type so
``w.Pay()`` resolves to ``Wallet.Pay``. A single-variable loop
(``for i := range ws``) iterates the index/key only and never binds the
element type; unknown collections (``[]T``, ``[]interface{}``, ``[]any``)
must not guess.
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
func (w *Wallet) Refund() {}
type Other struct{}
func (o *Other) Pay() {}
"""


class GoRangeReceiverTests(unittest.TestCase):
    def test_slice_pointer_element(self):
        pending = _pending(_HEADER + """
func Run(ws []*Wallet) {
    for _, w := range ws {
        w.Pay()
    }
}
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)
        self.assertNotIn(("Run", "Other.Pay"), pending)

    def test_slice_value_element(self):
        pending = _pending(_HEADER + """
func Run(ws []Wallet) {
    for _, w := range ws {
        w.Pay()
    }
}
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)

    def test_map_value_pointer_with_key(self):
        pending = _pending(_HEADER + """
func Run(m map[string]*Wallet) {
    for k, w := range m {
        w.Pay()
        _ = k
    }
}
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)

    def test_map_value_with_key_not_element(self):
        pending = _pending(_HEADER + """
func Run(m map[string]Wallet) {
    for k, w := range m {
        k.Pay()
        w.Pay()
    }
}
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)
        # The key is a string, never the value type; only the value call
        # resolves (deduped pending key -> one entry).
        self.assertEqual(len([c for c in pending if c[1] == "Wallet.Pay"]), 1)

    def test_single_line_for(self):
        pending = _pending(_HEADER + """
func Run(ws []*Wallet) { for _, w := range ws { w.Pay() } }
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)

    def test_array_parameter_element(self):
        pending = _pending(_HEADER + """
func Run(ws [3]*Wallet) { for _, w := range ws { w.Pay() } }
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)

    def test_index_only_loop_does_not_bind_element(self):
        pending = _pending(_HEADER + """
func Run(ws []*Wallet) {
    for i := range ws {
        i.Pay()
    }
}
""")
        self.assertNotIn(("Run", "Wallet.Pay"), pending)

    def test_generic_slice_element_does_not_guess(self):
        pending = _pending(_HEADER + """
func Run[T any](ws []T) {
    for _, w := range ws {
        w.Pay()
    }
}
""")
        self.assertNotIn(("Run", "Wallet.Pay"), pending)
        self.assertNotIn(("Run", "T.Pay"), pending)

    def test_interface_slice_element_does_not_guess(self):
        pending = _pending(_HEADER + """
func Run(ws []interface{}) {
    for _, w := range ws {
        w.Pay()
    }
}
""")
        self.assertNotIn(("Run", "Wallet.Pay"), pending)
        self.assertNotIn(("Run", "interface.Pay"), pending)

    def test_any_slice_element_does_not_guess(self):
        pending = _pending(_HEADER + """
func Run(ws []any) {
    for _, w := range ws {
        w.Pay()
    }
}
""")
        self.assertNotIn(("Run", "Wallet.Pay"), pending)
        self.assertNotIn(("Run", "any.Pay"), pending)

    def test_unknown_collection_does_not_guess(self):
        pending = _pending(_HEADER + """
func Run(ws Unknown) {
    for _, w := range ws {
        w.Pay()
    }
}
""")
        self.assertNotIn(("Run", "Wallet.Pay"), pending)

    def test_binding_restored_after_loop(self):
        pending = _pending(_HEADER + """
func Run(ws []*Wallet) {
    for _, w := range ws {
        w.Pay()
    }
    w.Refund()
}
""")
        self.assertIn(("Run", "Wallet.Pay"), pending)
        # After the loop closes, the loop variable is out of scope.
        self.assertNotIn(("Run", "Wallet.Refund"), pending)


if __name__ == "__main__":
    unittest.main()
