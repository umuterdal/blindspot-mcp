"""Regression tests for Go type-switch and type-assertion receiver typing.

``switch x := v.(type) { case *Wallet: x.Pay() }`` must resolve ``x`` to
``Wallet`` for single-type cases (pointer ``*`` stripped), stay silent for
multi-type cases (no guessing), and leave ordinary switches untouched.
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
type Other struct{}
func (o *Other) Pay() {}
"""


class GoTypeSwitchTests(unittest.TestCase):
    def test_type_switch_pointer_case(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    switch x := v.(type) {
    case *Wallet:
        x.Pay()
    }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_type_switch_value_case(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    switch x := v.(type) {
    case Wallet:
        x.Pay()
    }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_type_switch_multi_type_case_no_guess(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    switch x := v.(type) {
    case *Wallet, *Other:
        x.Pay()
    }
}
""")
        self.assertNotIn(("run", "Wallet.Pay"), pending)
        self.assertNotIn(("run", "Other.Pay"), pending)

    def test_type_switch_multiple_single_cases(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    switch x := v.(type) {
    case *Wallet:
        x.Pay()
    case *Other:
        x.Pay()
    }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)
        self.assertIn(("run", "Other.Pay"), pending)

    def test_type_switch_default_does_not_guess(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    switch x := v.(type) {
    default:
        x.Pay()
    }
}
""")
        self.assertNotIn(("run", "Wallet.Pay"), pending)

    def test_normal_switch_untouched(self):
        pending = _pending(_HEADER + """
func run() {
    x := &Wallet{}
    switch 1 {
    case 1:
        x.Pay()
    }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_init_switch_does_not_retype(self):
        pending = _pending(_HEADER + """
func run() {
    x := &Wallet{}
    switch x := get(); {
    case true:
        x.Pay()
    }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_type_assertion_in_if(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    if w, ok := v.(*Wallet); ok {
        w.Pay()
    }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_type_assertion_outside_body_not_bound(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    if w, ok := v.(*Wallet); ok {
        w.Pay()
    }
    w.Pay()
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)
        # Only the call inside the guarded block resolves (one pending key).
        self.assertEqual(len([c for c in pending if c[1] == "Wallet.Pay"]), 1)

    def test_single_line_type_switch(self):
        pending = _pending(_HEADER + """
func run(v interface{}) { switch x := v.(type) { case *Wallet: x.Pay() } }
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_single_assert_assign_same_line(self):
        pending = _pending(_HEADER + """
func run(v interface{}) { w := v.(*Wallet); w.Pay() }
""")
        self.assertIn(("run", "Wallet.Pay"), pending)

    def test_single_assert_assign_multiline(self):
        pending = _pending(_HEADER + """
func run(v interface{}) {
    w := v.(*Wallet)
    w.Pay()
}
func run2(v interface{}) {
    w, ok := v.(*Wallet)
    if ok { w.Pay() }
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)
        self.assertIn(("run2", "Wallet.Pay"), pending)

    def test_single_assert_if_header_not_rebound(self):
        # `if w, ok := v.(*Wallet); ok {` is handled by the block-scoped if
        # path; the standalone assignment pattern must not re-bind outside.
        pending = _pending(_HEADER + """
func run(v interface{}) {
    if w, ok := v.(*Wallet); ok {
        w.Pay()
    }
}
func run2(v interface{}) {
    _ = v
    w.Pay()
}
""")
        self.assertIn(("run", "Wallet.Pay"), pending)
        self.assertNotIn(("run2", "Wallet.Pay"), pending)


if __name__ == "__main__":
    unittest.main()
