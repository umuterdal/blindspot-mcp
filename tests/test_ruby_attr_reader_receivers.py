"""Regression tests for Ruby attr_reader receiver typing.

`attr_reader :wallet` + `@wallet = Wallet.new` in `initialize` lets
`wallet.pay` inside the class resolve to `Wallet.pay`. An identifier that is
not an exposed accessor keeps the previous unknown-receiver behavior.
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


class RubyAttrReaderReceiverTests(unittest.TestCase):
    def test_attr_reader_uses_ivar_type(self):
        edges = _build_edges({
            "rb/c.rb": (
                "class Wallet\n  def pay; end\nend\n"
                "class Other\n  def pay; end\nend\n"
                "class App\n  attr_reader :wallet\n  def initialize\n    @wallet = Wallet.new\n  end\n"
                "  def go\n    wallet.pay\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/c.rb", "App.go", "rb/c.rb", "Wallet.pay"), edges)
        self.assertNotIn(("rb/c.rb", "App.go", "rb/c.rb", "Other.pay"), edges)

    def test_unexposed_ivar_not_used(self):
        edges = _build_edges({
            "rb/c.rb": (
                "class Wallet\n  def pay; end\nend\n"
                "class App\n  def initialize\n    @wallet = Wallet.new\n  end\n"
                "  def go\n    wallet.pay\n  end\nend\n"
            ),
        })
        self.assertNotIn(("rb/c.rb", "App.go", "rb/c.rb", "Wallet.pay"), edges)

    def test_attr_accessor_alias_and_cross_file(self):
        edges = _build_edges({
            "rb/w.rb": "class Wallet\n  def pay; end\nend\n",
            "rb/app.rb": (
                "class App\n  attr_accessor :wallet\n  def initialize\n    @wallet = Wallet.new\n  end\n"
                "  def go\n    wallet.pay\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/app.rb", "App.go", "rb/w.rb", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
