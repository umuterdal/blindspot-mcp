"""Regression tests for Rust generic container receiver inference.

Values extracted from ``Vec<T>`` / ``&[T]`` / ``&Vec<T>`` (indexing) and
``Option<T>`` (``if let Some(m) = v``) must infer the element type ``T`` so
``value.method()`` resolves to ``T.method``. Unknown container types must not
produce spurious pending calls.
"""

import unittest

from blindspot.indexing.strategies.rust_strategy import RustParsingStrategy


def _pending(content):
    strategy = RustParsingStrategy()
    _symbols, file_info = strategy.parse_file("rs/sample.rs", content.lstrip("\n"))
    return {(caller.split("::")[-1], called) for caller, called in
            (getattr(file_info, "pending_calls", None) or [])}


_MONEY = """
pub struct Money;
impl Money { pub fn charge(&self) {} }
"""


class RustGenericReceiverTests(unittest.TestCase):
    def test_vec_index_receiver_type(self):
        pending = _pending(_MONEY + """
pub fn go(v: Vec<Money>) { let m = v[0]; m.charge(); }
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_slice_index_receiver_type(self):
        pending = _pending(_MONEY + """
pub fn go_slice(v: &[Money]) { let m = &v[0]; m.charge(); }
""")
        self.assertIn(("go_slice", "Money.charge"), pending)

    def test_ref_vec_index_receiver_type(self):
        pending = _pending(_MONEY + """
pub fn go_ref(v: &Vec<Money>) { let m = &v[1]; m.charge(); }
""")
        self.assertIn(("go_ref", "Money.charge"), pending)

    def test_option_if_let_some_receiver_type(self):
        pending = _pending(_MONEY + """
pub fn go_opt(v: Option<Money>) { if let Some(m) = v { m.charge(); } }
""")
        self.assertIn(("go_opt", "Money.charge"), pending)

    def test_unknown_container_produces_no_edge(self):
        pending = _pending(_MONEY + """
pub fn go_unknown(v: Unknown) { let m = v[0]; m.charge(); }
""")
        self.assertNotIn(("go_unknown", "Money.charge"), pending)

    def test_struct_field_generic_container(self):
        pending = _pending(_MONEY + """
pub struct Wallet { pub items: Vec<Money> }
impl Wallet {
    pub fn run(&self) { let m = &self.items[0]; m.charge(); }
}
""")
        self.assertIn(("Wallet.run", "Money.charge"), pending)


class RustSmartPointerReceiverTests(unittest.TestCase):
    def test_box_parameter_derefs_to_inner_type(self):
        pending = _pending(_MONEY + """
pub fn go(v: Box<Money>) { v.charge(); }
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_box_local_annotation_and_vec_of_box(self):
        pending = _pending(_MONEY + """
pub fn go3() { let b: Box<Money> = Box::new(Money); b.charge(); }
pub fn go5(v: Vec<Box<Money>>) { let m = &v[0]; m.charge(); }
""")
        self.assertIn(("go3", "Money.charge"), pending)
        self.assertIn(("go5", "Money.charge"), pending)

    def test_unknown_box_inner_not_guessed(self):
        pending = _pending(_MONEY + """
pub fn go(v: Box<T>) { v.charge(); }
""")
        self.assertNotIn(("go", "Money.charge"), pending)

if __name__ == "__main__":
    unittest.main()
