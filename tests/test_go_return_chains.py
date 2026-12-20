"""Regression tests for Go chained method-return receiver typing.

- Interface method signatures omit ``func`` (``Find(id int) *Wallet``): a call
  through an interface parameter (``w := r.Find(1); w.Pay()``) resolves the
  returned *Wallet's method.
- Method call on a typed receiver in another package (``w := s.Wallet();
  w.Pay()``) chains through ``Service.Wallet``'s return signature.
- Same-file method return chain (``m := b.Money(); m.Charge()``) keeps working.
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
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


class GoReturnChainTests(unittest.TestCase):
    def test_interface_method_return_type_chain(self):
        edges = _build_edges({
            "go/a/a.go": (
                "package a\n\n"
                "type Wallet struct{}\nfunc (w *Wallet) Pay() {}\n\n"
                "type Repo interface {\n\tFind(id int) *Wallet\n}\n"
            ),
            "go/b/b.go": (
                "package b\n\nimport \"x/a\"\n\n"
                "func run(r a.Repo) {\n\tw := r.Find(1)\n\tw.Pay()\n}\n"
            ),
        })
        self.assertIn(("go/b/b.go", "run", "go/a/a.go", "Repo.Find"), edges)
        self.assertIn(("go/b/b.go", "run", "go/a/a.go", "Wallet.Pay"), edges)

    def test_method_return_qualified_package_type(self):
        edges = _build_edges({
            "go/a/a.go": (
                "package a\n\n"
                "type Wallet struct{}\nfunc (w *Wallet) Pay() {}\n"
            ),
            "go/c/c.go": (
                "package c\n\nimport \"x/a\"\n\n"
                "type Service struct{}\n"
                "func (s *Service) Wallet() *a.Wallet { return &a.Wallet{} }\n"
                "func run2(s *Service) {\n\tw := s.Wallet()\n\tw.Pay()\n}\n"
            ),
        })
        self.assertIn(("go/c/c.go", "run2", "go/c/c.go", "Service.Wallet"), edges)
        self.assertIn(("go/c/c.go", "run2", "go/a/a.go", "Wallet.Pay"), edges)

    def test_same_file_method_return_chain(self):
        edges = _build_edges({
            "go/d/d.go": (
                "package d\n\n"
                "type Money struct{}\nfunc (m *Money) Charge() {}\n"
                "type Box struct{}\n"
                "func (b *Box) Money() Money { return Money{} }\n"
                "func run3(b *Box) {\n\tm := b.Money()\n\tm.Charge()\n}\n"
            ),
        })
        self.assertIn(("go/d/d.go", "run3", "go/d/d.go", "Money.Charge"), edges)

    def test_unknown_return_type_does_not_guess(self):
        edges = _build_edges({
            "go/a/a.go": (
                "package a\n\ntype Wallet struct{}\nfunc (w *Wallet) Pay() {}\n"
            ),
            "go/b/b.go": (
                "package b\n\nimport \"x/a\"\n\n"
                "type Repo interface {\n\tFind(id int) interface{}\n}\n"
                "func run(r Socket) {\n\tw := r.Find(1)\n\tw.Pay()\n}\n"
            ),
        })
        self.assertNotIn(("go/b/b.go", "run", "go/a/a.go", "Wallet.Pay"), edges)


class GoCollectionReceiverTests(unittest.TestCase):
    def test_slice_map_chan_parameter_element_types(self):
        edges = _build_edges({
            "go/g.go": (
                "package main\n\n"
                "type Wallet struct{}\nfunc (w Wallet) Pay() {}\n"
                "type Other struct{}\nfunc (o Other) Pay() {}\n"
                "func run(items []Wallet) {\n\tw := items[0]\n\tw.Pay()\n}\n"
                "func run2(m map[string]Wallet) {\n\tw := m[\"a\"]\n\tw.Pay()\n}\n"
                "func run3(ch chan Wallet) {\n\tw := <-ch\n\tw.Pay()\n}\n"
            ),
        })
        self.assertIn(("go/g.go", "run", "go/g.go", "Wallet.Pay"), edges)
        self.assertIn(("go/g.go", "run2", "go/g.go", "Wallet.Pay"), edges)
        self.assertIn(("go/g.go", "run3", "go/g.go", "Wallet.Pay"), edges)
        self.assertNotIn(("go/g.go", "run", "go/g.go", "Other.Pay"), edges)

    def test_unknown_indexed_type_does_not_guess(self):
        edges = _build_edges({
            "go/g.go": (
                "package main\n\n"
                "type Wallet struct{}\nfunc (w Wallet) Pay() {}\n"
                "func run() {\n\tw := Unknown\n\tw.Pay()\n}\n"
            ),
        })
        self.assertNotIn(("go/g.go", "run", "go/g.go", "Wallet.Pay"), edges)

if __name__ == "__main__":
    unittest.main()
