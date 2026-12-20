"""Regression tests for Ruby block-parameter receiver typing.

``[Wallet.new].each { |w| w.pay }`` and ``ws = [Wallet.new]; ws.each { |w| }``
type the block parameter from the array element type; ``Wallet.new.tap { |w| }``
types it from the receiver; ``&:pay`` records ``Wallet.pay``. Unknown receivers
and mixed/unknown arrays must not guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _build(files):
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
            edges = {
                tuple(r)
                for r in conn.execute(
                    """
                    SELECT sc.path, s_caller.short_name, cl.path, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    JOIN files sc ON sc.id = s_caller.file_id
                    JOIN files cl ON cl.id = s_called.file_id
                    """
                ).fetchall()
            }
        return edges
    finally:
        tmp.cleanup()


_BASE = """class Wallet
  def pay; end
end
class Other
  def pay; end
end
class App
"""


class RubyBlockParamReceiverTests(unittest.TestCase):
    def test_literal_array_each_block(self):
        edges = _build({
            "ruby/a.rb": _BASE + """  def go
    [Wallet.new].each { |w| w.pay }
  end
end
""",
        })
        self.assertIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Other.pay"), edges)

    def test_array_variable_each_do_block(self):
        edges = _build({
            "ruby/a.rb": _BASE + """  def go
    ws = [Wallet.new]
    ws.each do |w|
      w.pay
    end
  end
end
""",
        })
        self.assertIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Other.pay"), edges)

    def test_tap_block_receiver_type(self):
        edges = _build({
            "ruby/a.rb": _BASE + """  def go
    Wallet.new.tap { |w| w.pay }
  end
end
""",
        })
        self.assertIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Wallet.pay"), edges)

    def test_symbol_to_proc_block_argument(self):
        edges = _build({
            "ruby/a.rb": _BASE + """  def go
    [Wallet.new].each(&:pay)
  end
end
""",
        })
        self.assertIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Other.pay"), edges)

    def test_unknown_and_mixed_arrays_do_not_guess(self):
        edges = _build({
            "ruby/a.rb": _BASE + """  def go(ws)
    ws.each { |w| w.pay }
    [Wallet.new, Other.new].each { |w| w.pay }
  end
end
""",
        })
        self.assertNotIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("ruby/a.rb", "App.go", "ruby/a.rb", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
