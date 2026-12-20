"""Regression tests for the current turn's resolution upgrades.

- C# generic/array element inference: ``var list = _f.MakeAll(); var x =
  list[0]; x.Charge(1)`` infers ``Money`` from ``List<Money>`` / ``Money[]``.
- Kotlin extension disambiguation: two ``fun X.value()`` extensions with
  different receivers pick the one whose receiver matches the call's
  qualifier.
- Haskell/Scala qualified calls: ``A.charge 1`` / ``Billing.charge(1)`` resolve
  to the qualifier's module/object instead of suffix-matching every
  same-named function; ``import ... as`` aliases are followed.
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


class CSharpElementInferenceTests(unittest.TestCase):
    def test_generic_and_array_element_types_infer_receiver(self):
        # Same-file inference: return types are known while the caller is
        # walked (cross-file return-type lookup is a follow-up).
        edges = _build_edges({
            "cs/Program.cs": (
                "using System.Collections.Generic;\n\n"
                "namespace App.Web {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "    public class Factory {\n"
                "        public List<Money> MakeAll() { return new List<Money>(); }\n"
                "        public Money[] Arr() { return new Money[0]; }\n"
                "    }\n"
                "    public class Program {\n"
                "        private Factory _f = new();\n"
                "        public void Run() {\n"
                "            var list = _f.MakeAll();\n"
                "            var first = list[0];\n"
                "            first.Charge(1);\n"
                "            var arr = _f.Arr();\n"
                "            arr[0].Charge(2);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("cs/Program.cs", "App.Web.Program.Run", "cs/Program.cs", "App.Web.Money.Charge"),
            edges,
        )


class KotlinExtensionReceiverTests(unittest.TestCase):
    def test_same_extension_name_disambiguated_by_receiver(self):
        edges = _build_edges({
            "kotlin/Ext1.kt": (
                "package app\n\n"
                "class Money(val v: Int)\n\n"
                "fun Money.value(): Int = v\n"
            ),
            "kotlin/Ext2.kt": (
                "package app\n\n"
                "class Receipt(val v: Int)\n\n"
                "fun Receipt.value(): Int = v * 2\n"
            ),
            "kotlin/Use.kt": (
                "package app\n\n"
                "fun run(r: Receipt): Int = r.value()\n"
                "fun go(m: Money): Int = m.value()\n"
            ),
        })
        self.assertIn(("kotlin/Use.kt", "run", "kotlin/Ext2.kt", "value"), edges)
        self.assertIn(("kotlin/Use.kt", "go", "kotlin/Ext1.kt", "value"), edges)


class QualifiedFallbackCallTests(unittest.TestCase):
    def test_haskell_qualified_call_picks_named_module(self):
        edges = _build_edges({
            "hs/A.hs": "module A where\n\ncharge :: Int -> Int\ncharge x = x\n",
            "hs/B.hs": "module B where\n\ncharge :: Int -> Int\ncharge x = x * 2\n",
            "hs/Qual.hs": (
                "module Qual where\n"
                "import qualified A\n\n"
                "run :: Int\n"
                "run = A.charge 1\n"
            ),
        })
        self.assertIn(("hs/Qual.hs", "run", "hs/A.hs", "charge"), edges)
        self.assertNotIn(("hs/Qual.hs", "run", "hs/B.hs", "charge"), edges)

    def test_scala_qualified_object_call_and_import_alias(self):
        edges = _build_edges({
            "scala/Billing.scala": (
                "package app\n\n"
                "object Billing {\n  def charge(x: Int): Int = x\n}\n"
                "object Other {\n  def charge(x: Int): Int = x * 2\n}\n"
            ),
            "scala/Main.scala": (
                "package app\n\n"
                "object Main {\n  def run(): Int = Billing.charge(1)\n}\n"
            ),
            "scala/Alias.scala": (
                "package app\n\n"
                "import app.Billing as Bill\n\n"
                "object Alias {\n  def run(): Int = Bill.charge(2)\n}\n"
            ),
        })
        self.assertIn(("scala/Main.scala", "Main.run", "scala/Billing.scala", "Billing.charge"), edges)
        self.assertIn(("scala/Alias.scala", "Alias.run", "scala/Billing.scala", "Billing.charge"), edges)
        self.assertNotIn(
            ("scala/Main.scala", "Main.run", "scala/Billing.scala", "Other.charge"), edges
        )


if __name__ == "__main__":
    unittest.main()
