"""Regression tests for Ruby zero-argument (parenthesis-less) bare calls.

In tree-sitter-ruby a receiver-less call without parentheses (``charge``,
``refund``) parses as a plain ``identifier`` node rather than a ``call``.
Such identifiers inside a method body are pending calls that resolve through
the same owner/mixin/superclass logic as parenthesized bare calls, while
locals, parameters and keywords must not produce false calls.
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


class RubyZeroArgCallTests(unittest.TestCase):
    def test_same_class_bare_call_resolves_to_own_method(self):
        edges = _build_edges({
            "lib/money.rb": (
                "class Money\n"
                "  def pay\n"
                "    charge\n"
                "  end\n"
                "  def charge; end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/money.rb", "Money.pay", "lib/money.rb", "Money.charge"), edges)

    def test_cross_file_mixin_bare_calls_resolve(self):
        edges = _build_edges({
            "lib/chargeable.rb": (
                "module Chargeable\n"
                "  def charge\n"
                "    refund\n"
                "  end\n"
                "  def refund; end\n"
                "end\n"
            ),
            "lib/money.rb": (
                "require_relative 'chargeable'\n"
                "class Money\n"
                "  include Chargeable\n"
                "  def pay\n"
                "    charge\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/money.rb", "Money.pay", "lib/chargeable.rb", "Chargeable.charge"), edges)
        self.assertIn(
            ("lib/chargeable.rb", "Chargeable.charge", "lib/chargeable.rb", "Chargeable.refund"),
            edges,
        )

    def test_mixed_bare_and_assignment_calls_are_deduped(self):
        edges = _build_edges({
            "lib/money.rb": (
                "class Money\n"
                "  def run\n"
                "    charge\n"
                "    @x = charge\n"
                "  end\n"
                "  def charge; end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/money.rb", "Money.run", "lib/money.rb", "Money.charge"), edges)

    def test_parameters_and_local_variables_are_not_calls(self):
        edges = _build_edges({
            "lib/money.rb": (
                "class Money\n"
                "  def pay(x)\n"
                "    x = 1\n"
                "    x\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertEqual(edges, set())

    def test_attr_accessor_bare_call_resolves_to_money_name(self):
        edges = _build_edges({
            "lib/money.rb": (
                "class Money\n"
                "  attr_accessor :name\n"
                "  def show\n"
                "    name\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/money.rb", "Money.show", "lib/money.rb", "Money.name"), edges)

    def test_constructor_receiver_call_still_resolves(self):
        edges = _build_edges({
            "lib/money.rb": (
                "class Money\n"
                "  def charge; end\n"
                "  def run\n"
                "    m = Money.new\n"
                "    m.charge\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/money.rb", "Money.run", "lib/money.rb", "Money.charge"), edges)


if __name__ == "__main__":
    unittest.main()
