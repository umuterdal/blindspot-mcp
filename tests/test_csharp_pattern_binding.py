"""Regression tests for C# pattern-matching and ``as`` variable binding.

C# pattern variables (``if (o is Wallet w)``, single-statement ``if``,
``switch (o) { case Wallet w: }``, ``o is Wallet w && w.Pay() > 0``) and
``var w = o as Wallet`` must record ``var_types[w] = Wallet`` so that
``w.Pay()`` resolves to ``Wallet.Pay`` even when another class (``Other``)
declares a same-named ``Pay`` method.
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


_TYPE_FILES = {
    "Wallet.cs": (
        "namespace App.Models {\n"
        "    public class Wallet {\n"
        "        public void Pay() {}\n"
        "    }\n"
        "    public class Other {\n"
        "        public void Pay() {}\n"
        "    }\n"
        "}\n"
    ),
}


def _program(methods: str) -> dict:
    files = dict(_TYPE_FILES)
    files["Program.cs"] = (
        "using App.Models;\n\n"
        "namespace App.Web {\n"
        "    public class Program {\n"
        f"{methods}"
        "    }\n"
        "}\n"
    )
    return files


class CSharpPatternBindingTests(unittest.TestCase):
    def test_is_pattern_block_binds_variable(self):
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            if (o is Wallet w) {\n"
            "                w.Pay();\n"
            "            }\n"
            "        }\n"
        ))
        targets = {
            called
            for path, caller, called_path, called in edges
            if path == "Program.cs" and caller == "App.Web.Program.Run"
        }
        self.assertEqual(
            targets,
            {"App.Models.Wallet.Pay"},
        )

    def test_is_pattern_single_statement_if(self):
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            if (o is Wallet w) w.Pay();\n"
            "        }\n"
        ))
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Wallet.cs", "App.Models.Wallet.Pay"),
            edges,
        )
        self.assertNotIn(
            ("Program.cs", "App.Web.Program.Run", "Wallet.cs", "App.Models.Other.Pay"),
            edges,
        )

    def test_switch_case_pattern_binds_variable(self):
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            switch (o) {\n"
            "                case Wallet w:\n"
            "                    w.Pay();\n"
            "                    break;\n"
            "                default:\n"
            "                    break;\n"
            "            }\n"
            "        }\n"
        ))
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Wallet.cs", "App.Models.Wallet.Pay"),
            edges,
        )
        self.assertNotIn(
            ("Program.cs", "App.Web.Program.Run", "Wallet.cs", "App.Models.Other.Pay"),
            edges,
        )

    def test_as_expression_null_check_binds_variable(self):
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            var w = o as Wallet;\n"
            "            if (w != null) {\n"
            "                w.Pay();\n"
            "            }\n"
            "        }\n"
        ))
        self.assertIn(
            ("Program.cs", "App.Web.Program.Run", "Wallet.cs", "App.Models.Wallet.Pay"),
            edges,
        )
        self.assertNotIn(
            ("Program.cs", "App.Web.Program.Run", "Wallet.cs", "App.Models.Other.Pay"),
            edges,
        )

    def test_pattern_and_condition_multiline(self):
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            if (\n"
            "                o is Wallet w\n"
            "                && w.Pay() > 0\n"
            "            ) {\n"
            "                w.Pay();\n"
            "            }\n"
            "        }\n"
        ))
        targets = {
            called
            for path, caller, called_path, called in edges
            if path == "Program.cs" and caller == "App.Web.Program.Run"
        }
        self.assertEqual(targets, {"App.Models.Wallet.Pay"})

    def test_same_method_name_on_other_type_does_not_confuse(self):
        # Wallet and Other both declare Pay(): the pattern type picks Wallet
        # and an ``as Other`` picks Other, never cross-wired.
        edges = _build_edges(_program(
            "        public void UseWallet(object o) {\n"
            "            if (o is Wallet w) { w.Pay(); }\n"
            "        }\n"
            "        public void UseOther(object o) {\n"
            "            var x = o as Other;\n"
            "            if (x != null) { x.Pay(); }\n"
            "        }\n"
        ))
        wallet_calls = {
            (called_path, called)
            for path, caller, called_path, called in edges
            if path == "Program.cs" and caller == "App.Web.Program.UseWallet"
        }
        other_calls = {
            (called_path, called)
            for path, caller, called_path, called in edges
            if path == "Program.cs" and caller == "App.Web.Program.UseOther"
        }
        self.assertEqual(wallet_calls, {("Wallet.cs", "App.Models.Wallet.Pay")})
        self.assertEqual(other_calls, {("Wallet.cs", "App.Models.Other.Pay")})

    def test_pattern_variable_does_not_leak_outside_scope(self):
        # ``w`` is only bound inside the if-consequence: use in else branch
        # and after the statement must not resolve to Wallet.Pay.
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            if (o is Wallet w) {\n"
            "                w.Pay();\n"
            "            } else {\n"
            "                w.Pay();\n"
            "            }\n"
            "            w.Pay();\n"
            "        }\n"
        ))
        wallet_edges = [
            e for e in edges
            if e[0] == "Program.cs"
            and e[1] == "App.Web.Program.Run"
            and e[3] == "App.Models.Wallet.Pay"
        ]
        # Exactly one call site (inside the if block) resolves; the two
        # out-of-scope calls are not guessed.
        self.assertEqual(len(wallet_edges), 1)

    def test_negated_pattern_does_not_bind_type(self):
        edges = _build_edges(_program(
            "        public void Run(object o) {\n"
            "            if (o is not Wallet w) {\n"
            "                w.Pay();\n"
            "            }\n"
            "        }\n"
        ))
        targets = {
            called
            for path, caller, called_path, called in edges
            if path == "Program.cs" and caller == "App.Web.Program.Run"
        }
        self.assertNotIn("App.Models.Wallet.Pay", targets)
        self.assertNotIn("App.Models.Other.Pay", targets)


if __name__ == "__main__":
    unittest.main()
