"""Regression tests for Rust trait method qualification and resolution.

Default and required trait methods are indexed as ``Trait.method`` and
``value.method()`` resolves through ``impl Trait for Type`` (trait default
methods + ``&impl Trait`` / ``&dyn Trait`` parameter types), while concrete
``Type.method`` definitions keep precedence.
"""

import os
import sqlite3
import tempfile
import unittest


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
            symbols = {
                (r[0], r[1], r[2])
                for r in conn.execute(
                    """
                    SELECT f.path, s.short_name, s.type
                    FROM symbols s JOIN files f ON f.id = s.file_id
                    """
                ).fetchall()
            }
        return edges_dict(rows), symbols
    finally:
        tmp.cleanup()


def edges_dict(rows):
    return {tuple(r) for r in rows}


class RustTraitMethodTests(unittest.TestCase):
    def test_trait_methods_symbols_and_default_dispatch(self):
        edges, symbols = _build_edges({
            "rs/t.rs": """
                pub trait Ext { fn extra(&self) {} fn req(&self); }
                pub struct Money;
                impl Ext for Money { fn own(&self) {} }
                pub fn go() { let m = Money; m.extra(); m.own(); }
            """,
        })
        self.assertIn(("rs/t.rs", "Ext.extra", "method"), symbols)
        self.assertIn(("rs/t.rs", "Ext.req", "method"), symbols)
        self.assertIn(("rs/t.rs", "go", "rs/t.rs", "Ext.extra"), edges)
        self.assertIn(("rs/t.rs", "go", "rs/t.rs", "Money.own"), edges)

    def test_concrete_method_wins_over_trait_default(self):
        edges, _ = _build_edges({
            "rs/t.rs": """
                pub trait Ext { fn extra(&self) {} }
                pub struct Money;
                impl Ext for Money { fn extra(&self) {} }
                pub fn go() { let m = Money; m.extra(); }
            """,
        })
        self.assertIn(("rs/t.rs", "go", "rs/t.rs", "Money.extra"), edges)
        self.assertNotIn(("rs/t.rs", "go", "rs/t.rs", "Ext.extra"), edges)

    def test_impl_and_dyn_trait_parameters(self):
        edges, _ = _build_edges({
            "rs/t.rs": """
                pub trait Ext { fn extra(&self) {} fn req(&self); }
                pub fn default_ext(m: &impl Ext) { m.extra(); }
                pub fn dynamic(m: &dyn Ext) { m.req(); }
            """,
        })
        self.assertIn(("rs/t.rs", "default_ext", "rs/t.rs", "Ext.extra"), edges)
        self.assertIn(("rs/t.rs", "dynamic", "rs/t.rs", "Ext.req"), edges)

    def test_self_call_resolves_trait_default_inside_impl(self):
        edges, _ = _build_edges({
            "rs/t.rs": """
                pub trait Ext { fn extra(&self) {} }
                pub struct Money;
                impl Ext for Money {
                    pub fn go(&self) { self.extra(); }
                }
            """,
        })
        self.assertIn(("rs/t.rs", "Money.go", "rs/t.rs", "Ext.extra"), edges)

    def test_unrelated_type_with_same_method_is_not_targeted(self):
        edges, _ = _build_edges({
            "rs/t.rs": """
                pub trait Ext { fn extra(&self) {} }
                pub struct Money;
                impl Ext for Money {}
                pub fn go() { let m = Money; m.extra(); }
            """,
            "rs/other.rs": """
                pub struct Other;
                impl Other { pub fn extra(&self) {} }
                pub fn go(o: &Other) { o.extra(); }
            """,
        })
        self.assertIn(("rs/t.rs", "go", "rs/t.rs", "Ext.extra"), edges)
        self.assertIn(("rs/other.rs", "go", "rs/other.rs", "Other.extra"), edges)
        self.assertNotIn(("rs/t.rs", "go", "rs/other.rs", "Other.extra"), edges)


if __name__ == "__main__":
    unittest.main()
