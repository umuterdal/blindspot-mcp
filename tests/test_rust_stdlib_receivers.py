"""Regression tests for Rust stdlib iterator/closure receiver typing.

``Option<Wallet>.map``, ``Vec<Wallet>.iter().for_each``, ``HashMap``
``.get(...).unwrap()`` / ``.values()`` and ``for w in v.iter()`` infer the
element type, including tuple patterns ``|(k, w)|``. Generic/unknown
elements must not guess, and stdlib calls must not leak as pending refs.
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


class RustStdlibReceiverTests(unittest.TestCase):
    def test_option_map_closure(self):
        pending = _pending(_WALLET + """
pub fn go(o: Option<Wallet>) {
    o.map(|w| w.pay());
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Option.map"), pending)

    def test_vec_iter_foreach_closure(self):
        pending = _pending(_WALLET + """
pub fn go(v: Vec<Wallet>) {
    v.iter().for_each(|w| w.pay());
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Vec.for_each"), pending)
        self.assertNotIn(("go", "Wallet.for_each"), pending)

    def test_vec_first_unwrap_and_for_iter(self):
        pending = _pending(_WALLET + """
pub fn go(v: Vec<Wallet>) {
    v.first().unwrap().pay();
    for w in v.iter() { w.pay(); }
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Wallet.first"), pending)

    def test_postfix_adapters_suppressed(self):
        pending = _pending(_WALLET + """
pub fn go(v: Vec<Wallet>) {
    v.iter().map(|w| w.pay()).count();
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Wallet.map"), pending)
        self.assertNotIn(("go", "Wallet.count"), pending)

    def test_hashmap_get_and_values(self):
        pending = _pending(_WALLET + """
pub fn go(m: std::collections::HashMap<String, Wallet>) {
    m.get("k").unwrap().pay();
    m.values().for_each(|w| w.pay());
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "HashMap.get"), pending)

    def test_hashmap_iter_tuple_pattern(self):
        pending = _pending(_WALLET + """
pub fn go(m: std::collections::HashMap<String, Wallet>) {
    m.iter().for_each(|(k, w)| w.pay());
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_option_as_ref_unwrap(self):
        pending = _pending(_WALLET + """
pub fn go(o: &Option<Wallet>) {
    o.as_ref().unwrap().pay();
}
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_generic_element_does_not_guess(self):
        pending = _pending("""
pub fn go<T>(v: Vec<T>, o: Option<T>) {
    v.first().unwrap().pay();
    v.iter().for_each(|w| w.pay());
    o.map(|w| w.pay());
}
""")
        self.assertNotIn(("go", "T.pay"), pending)
        self.assertNotIn(("go", "Wallet.pay"), pending)

    def test_closure_binding_does_not_leak(self):
        pending = _pending(_WALLET + """
pub struct Other;
impl Other { pub fn pay(&self) {} }
pub fn go(v: Vec<Wallet>, w: Other) {
    v.iter().for_each(|w| w.pay());
    w.pay();
}
""")
        self.assertIn(("go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
