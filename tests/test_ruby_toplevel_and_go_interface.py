"""Regression tests for Ruby top-level calls and Go interface-typed vars.

Ruby scripts call constants at file level (``Pricing.charge(1)``); those
calls previously produced no edge at all. Go code commonly declares a
custom type as an interface and assigns a concrete implementation
(``var p Pricer = &Pricing{}``) — the call must resolve through the
concrete type that owns the method.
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


class RubyTopLevelCallTests(unittest.TestCase):
    def test_top_level_constant_receiver_call_resolves(self):
        edges = _build_edges({
            "lib/pricing.rb": (
                "module Pricing\n"
                "  def self.charge(x)\n"
                "    x\n"
                "  end\n"
                "end\n"
            ),
            "lib/main.rb": "require_relative 'pricing'\nPricing.charge(1)\n",
        })
        self.assertIn(
            ("lib/main.rb", "__file_scope__", "lib/pricing.rb", "Pricing.charge"),
            edges,
        )

    def test_top_level_bare_call_resolves(self):
        edges = _build_edges({
            "lib/util.rb": "def helper(x)\n  x\nend\n",
            "lib/main.rb": "helper(1)\n",
        })
        self.assertIn(("lib/main.rb", "__file_scope__", "lib/util.rb", "helper"), edges)


class GoInterfaceVariableTests(unittest.TestCase):
    def test_interface_var_initialized_with_concrete_struct(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "pricing.go": (
                "package main\n\n"
                "type Pricer interface { Charge(x int) int }\n"
                "type Pricing struct{}\n\n"
                "func (p *Pricing) Charge(x int) int { return x }\n"
            ),
            "main.go": (
                "package main\n\n"
                "func run() int {\n"
                "\tvar p Pricer = &Pricing{}\n"
                "\treturn p.Charge(1)\n"
                "}\n"
            ),
        })
        self.assertIn(("main.go", "run", "pricing.go", "Pricing.Charge"), edges)

    def test_interface_var_one_line_body(self):
        edges = _build_edges({
            "go.mod": "module example.com/app\n\ngo 1.21\n",
            "pricing.go": (
                "package main\n\n"
                "type Pricer interface { Charge(x int) int }\n"
                "type Pricing struct{}\n\n"
                "func (p *Pricing) Charge(x int) int { return x }\n"
            ),
            "main.go": (
                "package main\n\n"
                "func run() int { var p Pricer = &Pricing{}; return p.Charge(1) }\n"
            ),
        })
        self.assertIn(("main.go", "run", "pricing.go", "Pricing.Charge"), edges)


if __name__ == "__main__":
    unittest.main()
