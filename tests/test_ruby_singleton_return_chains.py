"""Regression tests for Ruby singleton-method return-type chains.

`def self.create; new; end` on `Wallet` types `Wallet.create` as
`Wallet`, so `Wallet.create.pay` resolves to `Wallet.pay` in-process;
`def self.build; Wallet.new; end` works the same via constructor calls.
Unknown return values and local-variable containers are not guessed.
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


class RubySingletonReturnChainTests(unittest.TestCase):
    def test_new_returning_singleton_chain(self):
        edges = _build_edges({
            "rb/a.rb": (
                "class Wallet\n"
                "  def pay; end\n"
                "  def self.create; new; end\n"
                "end\n"
                "Wallet.create.pay\n"
            ),
        })
        self.assertIn(("rb/a.rb", "__file_scope__", "rb/a.rb", "Wallet.pay"), edges)

    def test_explicit_new_returning_singleton_chain(self):
        edges = _build_edges({
            "rb/a.rb": (
                "class Wallet\n"
                "  def pay; end\n"
                "  def self.build; Wallet.new; end\n"
                "end\n"
                "Wallet.build.pay\n"
            ),
        })
        self.assertIn(("rb/a.rb", "__file_scope__", "rb/a.rb", "Wallet.pay"), edges)

    def test_unknown_return_value_does_not_guess(self):
        edges = _build_edges({
            "rb/a.rb": (
                "class Wallet\n"
                "  def pay; end\n"
                "  def self.other; 1; end\n"
                "end\n"
                "Wallet.other.pay\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "__file_scope__", "rb/a.rb", "Wallet.pay"), edges)

    def test_local_variable_receiver_chain(self):
        edges = _build_edges({
            "rb/a.rb": (
                "class Wallet\n"
                "  def pay; end\n"
                "  def self.create; new; end\n"
                "end\n"
                "w = Wallet.create\n"
                "w.pay\n"
            ),
        })
        self.assertIn(("rb/a.rb", "__file_scope__", "rb/a.rb", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
