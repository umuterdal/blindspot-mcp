"""Regression tests for Rust ``for`` loop receiver typing.

The loop variable must take the element type of the iterated collection
(``&Vec<Wallet>``, ``Vec<Wallet>``, ``&[Wallet]``, ``items.iter()``,
``items.iter().enumerate()``, ``items.into_iter()``) so ``w.pay()`` resolves
to ``Wallet.pay``. Unknown or nested generic element types must not be
guessed, and stdlib iterator constructors must not leave pending noise.
"""

import unittest

from blindspot.indexing.strategies.rust_strategy import RustParsingStrategy


def _pending(content):
    strategy = RustParsingStrategy()
    _symbols, file_info = strategy.parse_file("rs/sample.rs", content.lstrip("\n"))
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_WALLET = """
pub struct Wallet;
impl Wallet { pub fn pay(&self) {} }
"""


class RustForLoopReceiverTests(unittest.TestCase):
    def test_for_ref_vec(self):
        pending = _pending(_WALLET + """
pub fn run(items: Vec<Wallet>) {
    for w in &items { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_for_vec_by_value(self):
        pending = _pending(_WALLET + """
pub fn run(items: Vec<Wallet>) {
    for w in items { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_for_slice(self):
        pending = _pending(_WALLET + """
pub fn run(items: &[Wallet]) {
    for w in items { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_for_ref_vec_param(self):
        pending = _pending(_WALLET + """
pub fn run(items: &Vec<Wallet>) {
    for w in items { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_for_vec_iter(self):
        pending = _pending(_WALLET + """
pub fn run(items: Vec<Wallet>) {
    for w in items.iter() { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Vec.iter"), pending)

    def test_for_enumerate_tuple_pattern(self):
        pending = _pending(_WALLET + """
pub fn run(items: Vec<Wallet>) {
    for (i, w) in items.iter().enumerate() { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Vec.iter"), pending)

    def test_for_into_iter(self):
        pending = _pending(_WALLET + """
pub fn run(items: Vec<Wallet>) {
    for w in items.into_iter() { w.pay(); }
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Vec.into_iter"), pending)

    def test_for_unknown_generic_element_not_guessed(self):
        pending = _pending(_WALLET + """
pub fn run_generic(items: Vec<T>) {
    for w in items { w.pay(); }
}
pub fn run_dyn(items: Vec<Box<dyn Wallet>>) {
    for w in items { w.pay(); }
}
pub fn run_option(items: Vec<Option<Wallet>>) {
    for w in &items { w.pay(); }
}
""")
        self.assertNotIn(("run_generic", "Wallet.pay"), pending)
        self.assertNotIn(("run_dyn", "Wallet.pay"), pending)
        self.assertNotIn(("run_option", "Wallet.pay"), pending)

    def test_for_loop_var_does_not_leak(self):
        pending = _pending(_WALLET + """
pub fn run(items: Vec<Wallet>) {
    for w in &items { w.pay(); }
    w.refund();
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Wallet.refund"), pending)

    def test_for_does_not_confuse_other_type(self):
        pending = _pending(_WALLET + """
pub struct Other;
impl Other { pub fn pay(&self) {} }
pub fn run_wallet(items: Vec<Wallet>) {
    for w in items { w.pay(); }
}
pub fn run_other(items: Vec<Other>) {
    for w in items { w.pay(); }
}
""")
        self.assertIn(("run_wallet", "Wallet.pay"), pending)
        self.assertIn(("run_other", "Other.pay"), pending)
        self.assertNotIn(("run_other", "Wallet.pay"), pending)
        self.assertNotIn(("run_wallet", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
