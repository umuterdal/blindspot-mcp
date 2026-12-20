"""Regression tests for Rust Result/Option unwrap receiver chains.

``let w = make()?`` / ``make().unwrap()`` / ``make().expect(..)`` where the
function returns ``Result<Wallet, ()>`` infer ``Wallet``, and
``h.maybe.unwrap().pay()`` unwraps an ``Option<Wallet>`` field. Generic inner
types (``Result<T, ()>``) and unknown wrappers must not guess.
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
fn make() -> Result<Wallet, ()> { Ok(Wallet) }
"""


class RustResultUnwrapChainTests(unittest.TestCase):
    def test_try_question_mark_binding(self):
        pending = _pending(_WALLET + """
pub fn go() -> Result<(), ()> {
    let w = make()?;
    w.pay();
    Ok(())
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_unwrap_binding(self):
        pending = _pending(_WALLET + """
pub fn go2() {
    let w = make().unwrap();
    w.pay();
}
""")
        self.assertIn(("go2", "Wallet.pay"), pending)

    def test_expect_binding(self):
        pending = _pending(_WALLET + """
pub fn go2() {
    let w = make().expect("wallet");
    w.pay();
}
""")
        self.assertIn(("go2", "Wallet.pay"), pending)

    def test_option_field_unwrap_and_stdlib_call_suppressed(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet, pub maybe: Option<Wallet> }
pub fn go3(h: Holder) {
    h.wallet.pay();
    h.maybe.unwrap().pay();
}
""")
        self.assertIn(("go3", "Wallet.pay"), pending)
        self.assertNotIn(("go3", "Option.unwrap"), pending)
        self.assertNotIn(("go3", "Result.unwrap"), pending)

    def test_generic_result_inner_type_does_not_guess(self):
        pending = _pending("""
fn make() -> Result<T, ()> { todo!() }
pub fn go() {
    let w = make().unwrap();
    w.pay();
}
""")
        self.assertNotIn(("go", "T.pay"), pending)
        self.assertNotIn(("go", "Result.pay"), pending)

    def test_unwrap_on_unknown_variable_does_not_guess(self):
        pending = _pending("""
pub fn go(x: Unknown) {
    let w = x.unwrap();
    w.pay();
}
""")
        self.assertNotIn(("go", "Unknown.pay"), pending)


if __name__ == "__main__":
    unittest.main()
