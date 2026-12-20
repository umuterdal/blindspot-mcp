"""Regression tests for Ruby instance-method return-type chains.

`def get; Wallet.new; end` on `Holder` types `h.get` as `Wallet`, so
`h.get.pay` resolves to `Wallet.pay`. Ambiguous/unknown return values are
not guessed.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(content):
    from blindspot.indexing.strategies.ruby_strategy import RubyParsingStrategy

    _, file_info = RubyParsingStrategy().parse_file("rb/a.rb", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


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


_HEADER = (
    "class Wallet\n"
    "  def pay; end\n"
    "end\n"
    "class Holder\n"
    "  def get\n"
    "    Wallet.new\n"
    "  end\n"
    "end\n"
)


class RubyInstanceMethodReturnChainTests(unittest.TestCase):
    def test_instance_method_return_chain(self):
        pending = _pending(_HEADER + "h = Holder.new\nh.get.pay\n")
        self.assertIn(("__file_scope__", "Wallet.pay"), pending)

    def test_instance_method_return_local(self):
        pending = _pending(_HEADER + "h = Holder.new\nw = h.get\nw.pay\n")
        self.assertIn(("__file_scope__", "Wallet.pay"), pending)

    def test_unknown_instance_method_does_not_guess(self):
        pending = _pending(_HEADER + "h = Holder.new\nh.missing.pay\n")
        self.assertNotIn(("__file_scope__", "Wallet.pay"), pending)

    def test_edge_in_sqlite_refs(self):
        edges = _build_edges({
            "rb/a.rb": _HEADER + "h = Holder.new\nh.get.pay\n",
        })
        self.assertIn(("rb/a.rb", "__file_scope__", "rb/a.rb", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
