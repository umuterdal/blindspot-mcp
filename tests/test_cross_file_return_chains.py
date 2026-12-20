"""Regression tests for cross-file chained return-type resolution.

``var m = _f.Make(); m.Charge()`` (C#), ``m := svc.New(); m.Charge()`` (Go)
and ``auto x = makeMoney(); x.charge()`` (C++) where the callee lives in a
different file: the strategy emits a ``__chain__:<callee>|<member>`` marker
and the builder reads the return type from the callee's stored signature.
Conflicting return types for the same name must not guess.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(textwrap.dedent(content).lstrip("\n"))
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


class CrossFileChainResolutionTests(unittest.TestCase):
    def test_csharp_cross_file_method_return_chain(self):
        edges = _build_edges({
            "cs/Money.cs": (
                "namespace App.Billing {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "cs/Factory.cs": (
                "using App.Billing;\n\n"
                "namespace App.Web {\n"
                "    public class Factory {\n"
                "        public Money Make() { return new Money(); }\n"
                "    }\n"
                "}\n"
            ),
            "cs/Program.cs": (
                "using App.Billing;\n\n"
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        private Factory _f = new();\n"
                "        public void Run() {\n"
                "            var m = _f.Make();\n"
                "            m.Charge(1);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("cs/Program.cs", "App.Web.Program.Run", "cs/Money.cs", "App.Billing.Money.Charge"),
            edges,
        )

    def test_go_cross_package_constructor_return_chain(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "svc/svc.go": (
                "package svc\n\n"
                "type Money struct{}\n"
                "func (m Money) Charge(x int) int { return x }\n"
                "func New() *Money { return &Money{} }\n"
            ),
            "cmd/main.go": (
                "package main\n\n"
                "import \"example.com/app/svc\"\n\n"
                "func Run() int {\n"
                "\tm := svc.New()\n"
                "\treturn m.Charge(1)\n"
                "}\n"
            ),
        })
        self.assertIn(("cmd/main.go", "Run", "svc/svc.go", "Money.Charge"), edges)
        self.assertIn(("cmd/main.go", "Run", "svc/svc.go", "New"), edges)

    def test_cpp_auto_from_function_return_chain(self):
        edges = _build_edges({
            "h.hpp": "class Money { public: int charge(int x); };\nMoney makeMoney();\n",
            "m.cpp": (
                "#include \"h.hpp\"\n"
                "Money makeMoney() { return Money(); }\n"
                "int Money::charge(int x) { return x; }\n"
            ),
            "u.cpp": (
                "#include \"h.hpp\"\n"
                "int run() { auto x = makeMoney(); return x.charge(1); }\n"
            ),
        })
        self.assertIn(("u.cpp", "run", "h.hpp", "Money.charge"), edges)
        self.assertIn(("u.cpp", "run", "h.hpp", "makeMoney"), edges)

    def test_conflicting_return_types_do_not_guess(self):
        edges = _build_edges({
            "cs/Money.cs": (
                "namespace App.Billing {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "cs/Receipt.cs": (
                "namespace App.Billing {\n"
                "    public class Receipt {\n"
                "        public int Print(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "cs/A.cs": (
                "using App.Billing;\n"
                "namespace App.Web { public class A { public Money Make() { return new Money(); } } }\n"
            ),
            "cs/B.cs": (
                "using App.Billing;\n"
                "namespace App.Web { public class B { public Receipt Make() { return new Receipt(); } } }\n"
            ),
            "cs/Program.cs": (
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        public void Run() { var x = Make(); x.Charge(1); }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertFalse(
            [e for e in edges if e[0] == "cs/Program.cs"],
            f"Conflicting return types must not guess: {edges}",
        )


class MultiHopChainTests(unittest.TestCase):
    def test_csharp_multi_hop_return_chain(self):
        edges = _build_edges({
            "cs/Factory.cs": "public class Factory { public Wallet Make() { return new Wallet(); } }\n",
            "cs/Wallet.cs": (
                "public class Wallet { public Wallet Child() { return this; } "
                "public void Run(int x) {} }\n"
            ),
            "cs/App.cs": (
                "public class App {\n"
                "  private Factory _f = new Factory();\n"
                "  public void Go() { var a = _f.Make(); var b = a.Child(); b.Run(1); }\n"
                "}\n"
            ),
        })
        self.assertIn(("cs/App.cs", "App.Go", "cs/Wallet.cs", "Wallet.Run"), edges)

    def test_rust_unit_struct_local_receiver_type(self):
        edges = _build_edges({
            "rs/a.rs": (
                "pub struct Money;\n"
                "impl Money { pub fn charge(&self) {} }\n"
                "pub fn run() { let m = Money; m.charge(); }\n"
            ),
            "rs/b.rs": (
                "use crate::a::Money;\n"
                "pub fn go() { let m = Money; m.charge(); }\n"
            ),
        })
        self.assertIn(("rs/a.rs", "run", "rs/a.rs", "Money.charge"), edges)
        self.assertIn(("rs/b.rs", "go", "rs/a.rs", "Money.charge"), edges)

if __name__ == "__main__":
    unittest.main()
