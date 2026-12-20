"""Regression tests for C# local-variable, alias and ``using static`` resolution.

- ``var m = new Money(); m.Charge()`` must infer ``Money`` from the
  initializer (tree-sitter-c-sharp leaves the declarator initializer
  unfielded, so the strategy previously ignored it).
- ``using Bill = App.Billing.Money; new Bill()`` must resolve to ``Money``.
- ``using static App.Billing.Helpers;`` must resolve unqualified calls to
  that static type across files.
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


class CSharpResolutionTests(unittest.TestCase):
    def test_var_initializer_infers_receiver_type(self):
        edges = _build_edges({
            "Money.cs": (
                "namespace App.Billing {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "Program.cs": (
                "using App.Billing;\n\n"
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        public void Run() {\n"
                "            var m = new Money();\n"
                "            m.Charge(1);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Money.cs", "App.Billing.Money.Charge"),
            edges,
        )

    def test_explicit_type_local_still_resolves(self):
        edges = _build_edges({
            "Money.cs": (
                "namespace App.Billing {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "Program.cs": (
                "using App.Billing;\n\n"
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        public void Run() {\n"
                "            var m = new Money();\n"
                "            m.Charge(1);\n"
                "            Money n = new Money();\n"
                "            n.Charge(2);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Money.cs", "App.Billing.Money.Charge"),
            edges,
        )

    def test_using_alias_constructor_resolves(self):
        edges = _build_edges({
            "Money.cs": (
                "namespace App.Billing {\n"
                "    public class Money {\n"
                "        public int Charge(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "Program.cs": (
                "using Bill = App.Billing.Money;\n\n"
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        public void Run() {\n"
                "            var m = new Bill();\n"
                "            m.Charge(1);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Money.cs", "App.Billing.Money"),
            edges,
        )
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Money.cs", "App.Billing.Money.Charge"),
            edges,
        )

    def test_using_static_resolves_unqualified_call(self):
        edges = _build_edges({
            "Helpers.cs": (
                "namespace App.Billing {\n"
                "    public static class Helpers {\n"
                "        public static int ComputeTotal(int x) { return x; }\n"
                "    }\n"
                "}\n"
            ),
            "Program.cs": (
                "using static App.Billing.Helpers;\n\n"
                "namespace App.Web {\n"
                "    public class Program {\n"
                "        public int Run(int x) {\n"
                "            return ComputeTotal(x);\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(
            (
                "Program.cs",
                "App.Web.Program.Run",
                "Helpers.cs",
                "App.Billing.Helpers.ComputeTotal",
            ),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
