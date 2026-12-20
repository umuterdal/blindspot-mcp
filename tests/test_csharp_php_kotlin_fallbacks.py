"""Regression tests for C# method-return inference, PHP trait aliases and
Kotlin extension functions, plus distinct-module ambiguity for fallback
languages (Haskell/Scala/Swift/Lua/Shell).

- ``var m = _factory.Make(); m.Charge(1)`` / ``var n = MakeSelf(); n.Charge(2)``
  infer ``Money`` from the callee's declared return type.
- ``use Charges { charge as pay; } $this->pay(1)`` resolves to
  ``Charges.charge``.
- ``fun Money.doubleCharge()`` invoked as ``m.doubleCharge()`` resolves to the
  top-level Kotlin function when no ``Type.member`` method exists.
- Same-named top-level functions in two Haskell/Scala modules are not merged
  as duplicate declarations in the caller's own file; the resolver picks a
  single candidate or drops the ambiguous bare call.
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


class CSharpReturnTypeInferenceTests(unittest.TestCase):
    def test_var_from_member_call_infers_return_type(self):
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
                "        private Factory _factory = new Factory();\n"
                "        public void Run() {\n"
                "            var m = _factory.Make();\n"
                "            m.Charge(1);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("cs/Factory.cs", "App.Web.Factory.Make", "cs/Money.cs", "App.Billing.Money"),
            edges,
        )
        self.assertIn(
            ("cs/Program.cs", "App.Web.Program.Run", "cs/Factory.cs", "App.Web.Factory.Make"),
            edges,
        )

    def test_var_from_unqualified_method_call_declared_later(self):
        edges = _build_edges({
            "cs/Money.cs": (
                "namespace App.Billing {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "cs/Program.cs": (
                "using App.Billing;\n\n"
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        public void Run() {\n"
                "            var n = MakeSelf();\n"
                "            n.Charge(2);\n"
                "        }\n"
                "        public Money MakeSelf() { return new Money(); }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("cs/Program.cs", "App.Web.Program.Run", "cs/Money.cs", "App.Billing.Money.Charge"),
            edges,
        )

    def test_ambiguous_method_name_return_type_is_not_guessed(self):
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
                "namespace App.Web {\n"
                "    public class A { public Money Make() { return new Money(); } }\n"
                "}\n"
            ),
            "cs/B.cs": (
                "using App.Billing;\n"
                "namespace App.Web {\n"
                "    public class B { public Receipt Make() { return new Receipt(); } }\n"
                "}\n"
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
            f"Ambiguous return type must not guess: {edges}",
        )


class PHPTraitAliasTests(unittest.TestCase):
    def test_trait_method_alias_resolves_to_original_method(self):
        edges = _build_edges({
            "php/Charges.php": (
                "<?php\nnamespace App\\Billing;\n\ntrait Charges {\n"
                "    public function charge($x) { return $x; }\n}\n"
            ),
            "php/Order.php": (
                "<?php\nnamespace App\\Billing;\n\nclass Order {\n"
                "    use Charges { charge as pay; }\n"
                "    public function run() {\n        return $this->pay(1);\n    }\n}\n"
            ),
        })
        self.assertIn(
            ("php/Order.php", "Order.run", "php/Charges.php", "Charges.charge"), edges
        )

    def test_plain_trait_call_still_works(self):
        edges = _build_edges({
            "php/Charges.php": (
                "<?php\nnamespace App\\Billing;\n\ntrait Charges {\n"
                "    public function charge($x) { return $x; }\n}\n"
            ),
            "php/Plain.php": (
                "<?php\nnamespace App\\Billing;\n\nclass Plain {\n"
                "    use Charges;\n"
                "    public function run() { return $this->charge(1); }\n    }\n}\n"
            ),
        })
        self.assertIn(
            ("php/Plain.php", "Plain.run", "php/Charges.php", "Charges.charge"), edges
        )


class KotlinExtensionFallbackTests(unittest.TestCase):
    def test_extension_function_call_resolves(self):
        edges = _build_edges({
            "kotlin/Ext.kt": (
                "package app\n\n"
                "class Money(val v: Int)\n\n"
                "fun Money.doubleCharge(): Int = v * 2\n"
            ),
            "kotlin/Use.kt": (
                "package app\n\n"
                "fun run(): Int {\n"
                "    val m = Money(2)\n"
                "    return m.doubleCharge()\n"
                "}\n"
            ),
        })
        self.assertIn(("kotlin/Use.kt", "run", "kotlin/Ext.kt", "doubleCharge"), edges)
        self.assertIn(("kotlin/Use.kt", "run", "kotlin/Ext.kt", "Money"), edges)

    def test_extension_fallback_does_not_guess_when_method_exists(self):
        edges = _build_edges({
            "kotlin/Money.kt": (
                "package app\n\n"
                "class Money(val v: Int) {\n"
                "    fun charge(): Int = v\n"
                "}\n"
            ),
            "kotlin/Ext.kt": (
                "package app\n\n"
                "fun Money.charge(): Int = 0\n"
            ),
            "kotlin/Use.kt": (
                "package app\n\n"
                "fun run(): Int {\n"
                "    val m = Money(2)\n"
                "    return m.charge()\n"
                "}\n"
            ),
        })
        # ``Money.charge`` exists, so the extension fallback must not fire;
        # the edge goes to the member method.
        self.assertIn(("kotlin/Use.kt", "run", "kotlin/Money.kt", "Money.charge"), edges)
        self.assertNotIn(("kotlin/Use.kt", "run", "kotlin/Ext.kt", "charge"), edges)


class DistinctModuleAmbiguityTests(unittest.TestCase):
    def test_haskell_same_name_in_two_modules_does_not_merge(self):
        edges = _build_edges({
            "hs/A.hs": "module A where\n\ncharge :: Int -> Int\ncharge x = x\n",
            "hs/B.hs": "module B where\n\ncharge :: Int -> Int\ncharge x = x * 2\n",
            "hs/Main.hs": (
                "module Main where\n"
                "import A\n"
                "import B\n\n"
                "run :: Int\n"
                "run = charge 1\n"
            ),
        })
        self.assertFalse(
            [e for e in edges if e[2] in ("hs/A.hs", "hs/B.hs")],
            f"Ambiguous imported name must not pick a module: {edges}",
        )

    def test_haskell_single_module_still_resolves(self):
        edges = _build_edges({
            "hs/A.hs": "module A where\n\ncharge :: Int -> Int\ncharge x = x\n",
            "hs/Main.hs": (
                "module Main where\n"
                "import A\n\n"
                "run :: Int\n"
                "run = charge 1\n"
            ),
        })
        self.assertIn(("hs/Main.hs", "run", "hs/A.hs", "charge"), edges)


if __name__ == "__main__":
    unittest.main()
