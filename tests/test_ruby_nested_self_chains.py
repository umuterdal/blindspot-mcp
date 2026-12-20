"""Regression tests for Ruby nested ``self.<method>.<method>`` chains.

``self.box.get.pay`` where ``def box; Box.new; end`` and
``def get; Wallet.new; end`` resolves through instance-method return types
to ``Wallet.pay``, including when ``box`` is an ``attr_reader`` backed by a
typed instance variable. Untyped receivers still do not guess.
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
                handle.write(content)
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


_WALLET = "class Wallet\n  def pay; end\nend\n"
_OTHER = "class Other\n  def pay; end\nend\n"
_BOX = "class Box\n  def get\n    Wallet.new\n  end\nend\n"


class RubySelfMethodChainTests(unittest.TestCase):
    def test_self_method_chain_resolves(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + _BOX
                + "class App\n"
                "  def box\n    Box.new\n  end\n"
                "  def go\n    self.box.get.pay\n  end\n"
                "end\n"
            ),
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Box.get"), edges)
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "App.box"), edges)

    def test_attr_reader_ivar_chain_resolves(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + _BOX
                + "class App\n"
                "  attr_reader :box\n"
                "  def initialize\n    @box = Box.new\n  end\n"
                "  def go\n    self.box.get.pay\n  end\n"
                "end\n"
            ),
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)

    def test_other_class_not_linked(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + _OTHER
                + _BOX
                + "class App\n"
                "  def box\n    Box.new\n  end\n"
                "  def go\n    self.box.get.pay\n  end\n"
                "end\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Other.pay"), edges)

    def test_untyped_receiver_does_not_guess(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + "class App\n"
                "  def go(x)\n    x.get.pay\n  end\n"
                "end\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
