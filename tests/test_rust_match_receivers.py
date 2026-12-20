"""Regression tests for Rust ``match`` / ``let...else`` pattern bindings.

``Some(m)`` / ``Ok(m)`` arms must bind ``m`` to the inner type of the
scrutinee's ``Option<T>`` / ``Result<T, E>`` so ``m.charge()`` resolves to
``Money.charge``. Unknown scrutinee types must not produce edges.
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


_MONEY = """
pub struct Money;
impl Money { pub fn charge(&self) {} }
"""


class RustMatchReceiverTests(unittest.TestCase):
    def test_match_some_option_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Money>) {
    match v {
        Some(m) => m.charge(),
        None => {}
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_match_ok_result_binding(self):
        pending = _pending(_MONEY + """
pub fn go(r: Result<Money, String>) {
    match r {
        Ok(m) => m.charge(),
        Err(_) => {}
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_match_ref_option_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: &Option<Money>) {
    match v {
        Some(m) => m.charge(),
        None => {}
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_match_ref_scrutinee_option_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Money>) {
    match &v {
        Some(m) => m.charge(),
        None => {}
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_match_unknown_type_produces_no_edge(self):
        pending = _pending(_MONEY + """
pub fn go(x: Unknown) {
    match x {
        Some(m) => m.charge()
    }
}
""")
        self.assertNotIn(("go", "Money.charge"), pending)

    def test_match_wildcard_and_none_arms_skipped(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Money>) {
    match v {
        None => {}
        _ => {}
        Some(m) => m.charge(),
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_let_else_some_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Money>) {
    let Some(m) = v else { return; };
    m.charge();
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_let_else_ref_some_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: &Option<Money>) {
    let Some(m) = v else { return; };
    m.charge();
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_let_else_ok_binding(self):
        pending = _pending(_MONEY + """
pub fn go(r: Result<Money, String>) {
    let Ok(m) = r else { return; };
    m.charge();
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_match_nested_some_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Option<Money>>) {
    match v {
        Some(Some(m)) => m.charge(),
        _ => {}
    }
}
pub fn go_ref(v: Option<Option<Money>>) {
    match &v {
        Some(Some(m)) => m.charge(),
        _ => {}
    }
}
pub fn go_ref_pat(v: Option<Money>) {
    match v {
        Some(ref m) => m.charge(),
        _ => {}
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)
        self.assertIn(("go_ref", "Money.charge"), pending)
        self.assertIn(("go_ref_pat", "Money.charge"), pending)

    def test_match_nested_ok_some_binding(self):
        pending = _pending(_MONEY + """
pub fn go(r: Result<Option<Money>, String>) {
    match r {
        Ok(Some(m)) => m.charge(),
        _ => {}
    }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_if_let_nested_some_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Option<Money>>) {
    if let Some(Some(m)) = v { m.charge(); }
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_let_else_nested_some_binding(self):
        pending = _pending(_MONEY + """
pub fn go(v: Option<Option<Money>>) {
    let Some(Some(m)) = v else { return; };
    m.charge();
}
""")
        self.assertIn(("go", "Money.charge"), pending)

    def test_match_guard_uses_arm_binding(self):
        pending = _pending(_MONEY + """
impl Money { pub fn ok(&self) -> bool { true } }
pub fn go(v: Option<Money>) {
    match v {
        Some(m) if m.ok() => m.charge(),
        _ => {}
    }
}
""")
        self.assertIn(("go", "Money.ok"), pending)
        self.assertIn(("go", "Money.charge"), pending)

    def test_nested_unknown_type_produces_no_edge(self):
        pending = _pending(_MONEY + """
pub fn go(x: Unknown) {
    match x {
        Some(Some(m)) => m.charge(),
        _ => {}
    }
}
""")
        self.assertNotIn(("go", "Money.charge"), pending)


if __name__ == "__main__":
    unittest.main()
