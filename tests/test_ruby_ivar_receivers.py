"""Regression tests for Ruby instance variable receiver typing.

``@wallet = Wallet.new`` in ``initialize`` (or any method) types ``@wallet``
as ``Wallet`` so ``@wallet.pay`` resolves to ``Wallet.pay`` across files /
within the class; unrelated classes with the same method name are not
targeted.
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


class RubyIvarReceiverTests(unittest.TestCase):
    def test_ivar_assigned_in_initialize_typed_in_later_method(self):
        edges = _build_edges({
            "rb/R.rb": (
                "class Wallet\n  def pay; end\nend\n"
                "class Other\n  def pay; end\nend\n"
                "class App\n  def initialize\n    @wallet = Wallet.new\n  end\n"
                "  def go\n    @wallet.pay\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/R.rb", "App.go", "rb/R.rb", "Wallet.pay"), edges)
        self.assertNotIn(("rb/R.rb", "App.go", "rb/R.rb", "Other.pay"), edges)

    def test_cross_file_ivar_type(self):
        edges = _build_edges({
            "rb/wallet.rb": "class Wallet\n  def pay; end\nend\n",
            "rb/other.rb": "class Other\n  def pay; end\nend\n",
            "rb/app.rb": (
                "class App\n  def initialize\n    @wallet = Wallet.new\n  end\n"
                "  def go\n    @wallet.pay\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/app.rb", "App.go", "rb/wallet.rb", "Wallet.pay"), edges)
        self.assertNotIn(("rb/app.rb", "App.go", "rb/other.rb", "Other.pay"), edges)

    def test_ivar_assigned_outside_class_not_misattributed(self):
        edges = _build_edges({
            "rb/a.rb": (
                "class Wallet\n  def pay; end\nend\n"
                "class App\n  def go\n    @missing.pay\n  end\nend\n"
            ),
        })
        self.assertFalse(
            [e for e in edges if e[0] == "rb/a.rb" and e[1] == "App.go"],
            f"Unknown ivar must not resolve: {edges}",
        )


if __name__ == "__main__":
    unittest.main()
