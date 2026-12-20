"""Regression tests for Go interface method indexing, C++ ``auto``
initializer inference and Swift optional-chaining / guard-let typing.

- Go interface bodies (multi-line, single-line ``interface{ M() }`` and
  grouped ``type (... interface {...} ...)``) index ``Interface.Method``
  symbols so ``p.Charge(1)`` on an interface-typed variable resolves.
- C++ ``auto* m = new app::Money();`` and ``auto m = app::Money();`` infer
  ``app.Money`` and resolve ``m->charge()`` / ``m.charge()`` to
  ``app.Money.charge``.
- Swift ``p?.price()``, ``guard let q = p; q.price()`` and explicit
  ``let m: Money?`` infer the receiver type.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build(files):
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
            edges = {
                tuple(r)
                for r in conn.execute(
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
            }
            symbols = {
                tuple(r)
                for r in conn.execute(
                    """
                    SELECT f.path, s.short_name, s.type
                    FROM symbols s JOIN files f ON f.id = s.file_id
                    """
                ).fetchall()
            }
        return edges, symbols
    finally:
        tmp.cleanup()


class GoInterfaceMethodIndexingTests(unittest.TestCase):
    def test_interface_methods_indexed_and_calls_resolve(self):
        edges, symbols = _build({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "svc/svc.go": (
                "package svc\n\n"
                "type Pricer interface {\n"
                "\tCharge(x int) int\n"
                "\tRefund(x int) int\n"
                "}\n\n"
                "type Impl struct{}\n\n"
                "func (i *Impl) Charge(x int) int { return x }\n\n"
                "func Run(p Pricer) int {\n"
                "\treturn p.Charge(1)\n"
                "}\n"
            ),
            "cmd/main.go": (
                "package main\n\n"
                "import \"example.com/app/svc\"\n\n"
                "func Use(p svc.Pricer) int {\n"
                "\treturn p.Charge(1)\n"
                "}\n"
            ),
        })
        self.assertIn(("svc/svc.go", "Pricer.Charge", "method"), symbols)
        self.assertIn(("svc/svc.go", "Pricer.Refund", "method"), symbols)
        self.assertIn(("svc/svc.go", "Run", "svc/svc.go", "Pricer.Charge"), edges)
        self.assertIn(("cmd/main.go", "Use", "svc/svc.go", "Pricer.Charge"), edges)

    def test_single_line_and_grouped_interfaces_index_methods(self):
        _edges, symbols = _build({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "a.go": "package a\n\ntype Refunder interface{ Refund(int) int }\n",
            "b.go": (
                "package a\n\n"
                "type (\n"
                "\tCharger interface {\n"
                "\t\tCharge(int) int\n"
                "\t}\n"
                ")\n"
            ),
        })
        self.assertIn(("a.go", "Refunder.Refund", "method"), symbols)
        self.assertIn(("b.go", "Charger.Charge", "method"), symbols)


class CppAutoInferenceTests(unittest.TestCase):
    def test_auto_new_and_auto_call_infer_namespaced_type(self):
        edges, _ = _build({
            "Hdr.hpp": "namespace app { class Money { public: int charge(int x); }; }\n",
            "impl.cpp": "namespace app { int Money::charge(int x) { return x; } }\n",
            "other.hpp": "namespace other { class Money { public: int charge(int x); }; }\n",
            "other.cpp": "namespace other { int Money::charge(int x) { return x * 2; } }\n",
            "auto.cpp": (
                "#include \"Hdr.hpp\"\n"
                "int run() { auto* m = new app::Money(); return m->charge(1); }\n"
                "int run2() { auto m = app::Money(); return m.charge(2); }\n"
            ),
        })
        self.assertIn(("auto.cpp", "run", "impl.cpp", "app.Money.charge"), edges)
        self.assertIn(("auto.cpp", "run2", "impl.cpp", "app.Money.charge"), edges)
        self.assertNotIn(("auto.cpp", "run", "other.cpp", "other.Money.charge"), edges)


class SwiftOptionalTypingTests(unittest.TestCase):
    def test_optional_chaining_guard_let_and_explicit_optional(self):
        edges, _ = _build({
            "swift/A.swift": (
                "protocol Pricer {\n"
                "    func price() -> Int\n"
                "}\n"
                "class Money: Pricer {\n"
                "    func price() -> Int { return 1 }\n"
                "}\n"
            ),
            "swift/B.swift": (
                "func run(p: Pricer?) -> Int {\n"
                "    return p?.price() ?? 0\n"
                "}\n"
                "func go(p: Pricer?) -> Int {\n"
                "    guard let q = p else { return 0 }\n"
                "    return q.price()\n"
                "}\n"
                "func opt() -> Int {\n"
                "    let m: Money? = nil\n"
                "    return m?.price() ?? 0\n"
                "}\n"
            ),
        })
        self.assertIn(("swift/B.swift", "run", "swift/A.swift", "Pricer.price"), edges)
        self.assertIn(("swift/B.swift", "go", "swift/A.swift", "Pricer.price"), edges)
        self.assertIn(("swift/B.swift", "opt", "swift/A.swift", "Money.price"), edges)


if __name__ == "__main__":
    unittest.main()
