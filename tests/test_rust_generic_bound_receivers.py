"""Regression tests for Rust generic type-parameter bound receivers.

``fn go<T: Wallet>(w: T)`` / ``where T: Wallet`` / ``impl<T: Wallet>`` type
the generic parameter by its same-file concrete bound so ``w.pay()`` resolves
to ``Wallet.pay``. A bound on an in-file trait maps to the trait method
(``Pay.pay``). Unbound or unknown/foreign bounds must not resolve or emit a
bogus ``T.pay`` pending call.
"""

import os
import sqlite3
import tempfile
import unittest

from blindspot.indexing.strategies.rust_strategy import RustParsingStrategy


def _pending(content):
    strategy = RustParsingStrategy()
    _symbols, file_info = strategy.parse_file("rs/sample.rs", content.lstrip("\n"))
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content.lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT sc.path, s_caller.short_name,
                       cl.path, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                JOIN files sc ON sc.id = s_caller.file_id
                JOIN files cl ON cl.id = s_called.file_id
                """
            ).fetchall()
        return {tuple(r) for r in rows}
    finally:
        tmp.cleanup()


_WALLET = """
pub struct Wallet;
impl Wallet { pub fn pay(&self) {} }
"""


class RustGenericBoundReceiverTests(unittest.TestCase):
    def test_struct_trait_bound_param_resolves(self):
        pending = _pending(_WALLET + """
pub fn go<T: Wallet>(w: T) { w.pay(); }
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_ref_generic_bound_param_resolves(self):
        pending = _pending(_WALLET + """
pub fn go<T: Wallet>(w: &T) { w.pay(); }
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_where_clause_bound_resolves(self):
        pending = _pending(_WALLET + """
pub fn go<T>(w: T) where T: Wallet { w.pay(); }
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_multiple_bounds_pick_known_type(self):
        pending = _pending(_WALLET + """
pub fn go<T: Clone + Wallet>(w: T) { w.pay(); }
""")
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_impl_generic_bound_resolves(self):
        pending = _pending(_WALLET + """
pub struct Boxed<T>(T);
impl<T: Wallet> Boxed<T> {
    pub fn run(&self, w: T) { w.pay(); }
}
""")
        self.assertIn(("Boxed.run", "Wallet.pay"), pending)
        self.assertNotIn(("Boxed.run", "T.pay"), pending)

    def test_trait_bound_resolves_to_in_file_trait_method(self):
        pending = _pending("""
pub trait Pay { fn pay(&self); }
pub fn go<T: Pay>(w: T) { w.pay(); }
""")
        self.assertIn(("go", "Pay.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_unbound_generic_param_produces_no_edge(self):
        pending = _pending(_WALLET + """
pub fn go<T>(w: T) { w.pay(); }
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "T.pay"), pending)

    def test_unknown_or_foreign_bound_produces_no_edge(self):
        pending = _pending(_WALLET + """
pub fn go_unknown<T: Unknown>(w: T) { w.pay(); }
pub fn go_foreign<T: Clone>(w: T) { w.pay(); }
""")
        self.assertNotIn(("go_unknown", "Wallet.pay"), pending)
        self.assertNotIn(("go_unknown", "T.pay"), pending)
        self.assertNotIn(("go_foreign", "Wallet.pay"), pending)
        self.assertNotIn(("go_foreign", "T.pay"), pending)


class RustGenericBoundEdgeTests(unittest.TestCase):
    def test_bound_edges_end_to_end(self):
        edges = _build_edges({
            "rs/t.rs": """
                pub struct Wallet;
                impl Wallet { pub fn pay(&self) {} }
                pub trait Pay { fn pay(&self); }
                pub fn go<T: Wallet>(w: T) { w.pay(); }
                pub fn go_trait<T: Pay>(w: T) { w.pay(); }
                pub fn go_plain<T>(w: T) { w.pay(); }
                pub fn go_unknown<T: Unknown>(w: T) { w.pay(); }
            """,
        })
        self.assertIn(("rs/t.rs", "go", "rs/t.rs", "Wallet.pay"), edges)
        self.assertIn(("rs/t.rs", "go_trait", "rs/t.rs", "Pay.pay"), edges)
        self.assertFalse(
            any(edge[3].startswith("T.") for edge in edges), edges
        )
        self.assertFalse(
            any(edge[1] == "go_plain" for edge in edges), edges
        )
        self.assertFalse(
            any(edge[1] == "go_unknown" for edge in edges), edges
        )


if __name__ == "__main__":
    unittest.main()
