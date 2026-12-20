"""Regression tests for Rust struct field and method return receiver chains.

``h.wallet.pay()`` / ``let wallet = h.wallet; wallet.pay()`` infer ``Wallet``
from the struct field type, and ``h.get().pay()`` / ``let g = h.get(); g.pay()``
infer it from the method return type. Unknown fields, unknown return types,
ambiguous short method names and trait objects must not produce edges.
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


class RustFieldReturnChainTests(unittest.TestCase):
    def test_direct_field_call(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder { pub fn get(&self) -> &Wallet { &self.wallet } }
pub fn run(h: Holder) { h.wallet.pay(); }
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_let_bound_field_call(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder { pub fn get(&self) -> &Wallet { &self.wallet } }
pub fn run(h: Holder) {
    let wallet = h.wallet;
    wallet.pay();
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_method_return_chain(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder { pub fn get(&self) -> &Wallet { &self.wallet } }
pub fn run(h: Holder) { h.get().pay(); }
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertIn(("run", "Holder.get"), pending)

    def test_let_bound_method_return_call(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder { pub fn get(&self) -> &Wallet { &self.wallet } }
pub fn run(h: Holder) {
    let g = h.get();
    g.pay();
}
""")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_ref_and_mut_self_fields(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder {
    pub fn get(&self) -> &Wallet { &self.wallet }
    pub fn get_mut(&mut self) -> &mut Wallet { &mut self.wallet }
    pub fn run_ref(&self) { self.wallet.pay(); }
    pub fn run_mut(&mut self) { self.wallet.pay(); }
    pub fn run_chain(&self) { self.get().pay(); }
    pub fn run_chain_mut(&mut self) { self.get_mut().pay(); }
}
""")
        self.assertIn(("Holder.run_ref", "Wallet.pay"), pending)
        self.assertIn(("Holder.run_mut", "Wallet.pay"), pending)
        self.assertIn(("Holder.run_chain", "Wallet.pay"), pending)
        self.assertIn(("Holder.run_chain_mut", "Wallet.pay"), pending)

    def test_unknown_field_produces_no_edge(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
pub fn run(h: Holder) {
    h.missing.pay();
    let x = h.missing;
    x.pay();
}
""")
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_unknown_method_return_produces_no_edge(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder { pub fn get(&self) -> &Wallet { &self.wallet } }
pub fn run(h: Holder) {
    h.missing().pay();
    let g = h.missing();
    g.pay();
}
""")
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_ambiguous_short_method_name_no_fallback(self):
        pending = _pending(_WALLET + """
pub struct Other;
impl Other { pub fn get(&self) -> &Wallet { todo!() } }
pub struct Holder { pub wallet: Wallet }
impl Holder { pub fn get(&self) -> &Wallet { &self.wallet } }
pub fn run(x: Unknown) {
    let g = x.get();
    g.pay();
}
""")
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_generic_return_not_treated_as_receiver(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder {
    pub fn maybe(&self) -> Option<Wallet> { None }
    pub fn all(&self) -> Vec<Wallet> { Vec::new() }
}
pub fn run(h: Holder) {
    h.maybe().pay();
    h.all().pay();
}
""")
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_dyn_trait_object_return_produces_no_edge(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder {
    pub fn dyn_get(&self) -> &dyn Wallet { &self.wallet }
}
pub fn run(h: Holder) { h.dyn_get().pay(); }
""")
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_option_return_if_let_and_match(self):
        pending = _pending(_WALLET + """
pub struct Holder { pub wallet: Wallet }
impl Holder {
    pub fn maybe(&self) -> Option<Wallet> { None }
}
pub fn via_if_let(h: Holder) {
    if let Some(w) = h.maybe() { w.pay(); }
}
pub fn via_match(h: Holder) {
    match h.maybe() {
        Some(w) => w.pay(),
        None => {}
    }
}
""")
        self.assertIn(("via_if_let", "Wallet.pay"), pending)
        self.assertIn(("via_match", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
