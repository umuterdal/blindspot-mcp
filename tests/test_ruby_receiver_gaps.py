"""Regression tests for Ruby receiver-typing gaps.

Covers untyped parameter receivers (must not guess own-class methods),
chained ``Wallet.new.pay`` receivers, ``attr_reader`` chains resolved
through a class's typed instance variable (including top-level callers),
``||=`` instance-variable assignment typing, and parameter types inferred
from constant constructor defaults (positional and keyword).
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


_WALLET = "class Wallet\n  def pay; end\nend\n"
_OTHER = "class Other\n  def pay; end\nend\n"


class RubyUntypedParameterReceiverTests(unittest.TestCase):
    def test_untyped_parameter_does_not_emit_own_class_fallback(self):
        pending = _pending(
            _WALLET
            + "class Holder\n  def get\n    Wallet.new\n  end\nend\n"
            "class App\n  def go(h)\n    h.get.pay\n  end\nend\n"
        )
        self.assertNotIn(("App.go", "App.get"), pending)

    def test_untyped_parameter_does_not_guess(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + "class Holder\n  def get\n    Wallet.new\n  end\nend\n"
                "class App\n  def go(h)\n    h.get.pay\n  end\nend\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "App.get"), edges)

    def test_unknown_method_on_untyped_parameter_does_not_guess(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + "class App\n  def go(h)\n    h.missing.pay\n  end\nend\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "App.missing"), edges)


class RubyConstructorChainTests(unittest.TestCase):
    def test_wallet_new_pay_chain_resolves(self):
        pending = _pending(
            _WALLET
            + "class App\n  def go\n    Wallet.new.pay\n  end\nend\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "App.new"), pending)

    def test_wallet_new_pay_chain_sqlite_edge(self):
        edges = _build_edges({
            "rb/a.rb": _WALLET + "class App\n  def go\n    Wallet.new.pay\n  end\nend\n",
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)

    def test_wallet_new_tap_block_chain(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + "class App\n  def go\n    Wallet.new.tap { |w| w.pay }\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)

    def test_constructor_chain_does_not_misattribute_new_to_self(self):
        pending = _pending(
            _WALLET
            + "class App\n  def initialize\n    Wallet.new.pay\n  end\nend\n"
        )
        self.assertIn(("App.initialize", "Wallet.pay"), pending)
        self.assertNotIn(("App.initialize", "App.new"), pending)


class RubyAttrReaderClassChainTests(unittest.TestCase):
    _SRC = (
        _WALLET
        + "class Holder\n"
        "  attr_reader :w\n"
        "  def initialize\n"
        "    @w = Wallet.new\n"
        "  end\n"
        "end\n"
    )

    def test_reader_chain_on_typed_local_resolves_from_ivar(self):
        edges = _build_edges({
            "rb/a.rb": (
                self._SRC
                + "class App\n  def go\n    h = Holder.new\n    h.w.pay\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Holder.w"), edges)

    def test_reader_chain_on_toplevel_local_resolves(self):
        pending = _pending(self._SRC + "h = Holder.new\nh.w.pay\n")
        self.assertIn(("__file_scope__", "Wallet.pay"), pending)
        self.assertNotIn(("__file_scope__", "None.w"), pending)
        self.assertNotIn(("__file_scope__", "App.w"), pending)

    def test_unknown_reader_does_not_guess(self):
        edges = _build_edges({
            "rb/a.rb": (
                self._SRC
                + "class App\n  def go\n    h = Holder.new\n    h.missing.pay\n  end\nend\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Holder.missing"), edges)

    def test_reader_chain_with_other_class_does_not_leak(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + _OTHER
                + "class Holder\n"
                "  attr_reader :w\n"
                "  def initialize\n"
                "    @w = Wallet.new\n"
                "  end\n"
                "end\n"
                "class App\n  def go\n    h = Holder.new\n    h.w.pay\n  end\nend\n"
            ),
        })
        self.assertNotIn(("rb/a.rb", "App.go", "rb/a.rb", "Other.pay"), edges)


class RubyOrAssignIvarTests(unittest.TestCase):
    def test_or_assign_types_ivar(self):
        pending = _pending(
            _WALLET
            + "class App\n  def go\n    @w ||= Wallet.new\n    @w.pay\n  end\nend\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_or_assign_ivar_sqlite_edge_cross_method(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + "class App\n"
                "  def setup\n    @w ||= Wallet.new\n  end\n"
                "  def go\n    @w.pay\n  end\n"
                "end\n"
            ),
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)

    def test_non_const_or_assign_does_not_guess(self):
        pending = _pending(
            _WALLET
            + "class App\n  def go\n    @w ||= make\n    @w.pay\n  end\nend\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


class RubyDefaultParameterTypeTests(unittest.TestCase):
    def test_optional_parameter_default_types_receiver(self):
        pending = _pending(
            _WALLET
            + "class App\n  def go(w = Wallet.new)\n    w.pay\n  end\nend\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_keyword_parameter_default_types_receiver(self):
        edges = _build_edges({
            "rb/a.rb": (
                _WALLET
                + "class App\n  def go(w: Wallet.new)\n    w.pay\n  end\nend\n"
            ),
        })
        self.assertIn(("rb/a.rb", "App.go", "rb/a.rb", "Wallet.pay"), edges)

    def test_non_constant_default_does_not_guess(self):
        pending = _pending(
            _WALLET
            + "class App\n  def go(w = make)\n    w.pay\n  end\nend\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)

    def test_default_does_not_emit_spurious_new_call(self):
        pending = _pending(
            _WALLET
            + "class App\n  def go(w = Wallet.new)\n    w.pay\n  end\nend\n"
        )
        self.assertNotIn(("App.go", "App.new"), pending)


if __name__ == "__main__":
    unittest.main()
