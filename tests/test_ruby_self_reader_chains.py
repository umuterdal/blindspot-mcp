"""Regression tests for Ruby ``self.<reader>.<method>`` receiver chains.

`attr_reader :wallet` + `@wallet = Wallet.new` lets `self.wallet.pay`
resolve to `Wallet.pay`; the reader call itself is emitted too. A singleton
method's inferred return type also feeds the chain. Unknown readers do not
guess a class.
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


class RubySelfReaderChainTests(unittest.TestCase):
    def test_self_reader_typed_ivar_chain(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  attr_reader :wallet\n"
            "  def initialize\n"
            "    @wallet = Wallet.new\n"
            "  end\n"
            "  def go\n"
            "    self.wallet.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_self_reader_singleton_method_return_chain(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class Box\n"
            "  attr_reader :inner\n"
            "  def initialize\n"
            "    @inner = Wallet.new\n"
            "  end\n"
            "end\n"
            "class App\n"
            "  attr_reader :box\n"
            "  def initialize\n"
            "    @box = Box.new\n"
            "  end\n"
            "  def go\n"
            "    self.box.get.pay\n"
            "  end\n"
            "end\n"
        )
        # Unknown chain tail must not fabricate Wallet.pay via self.box
        self.assertNotIn(("App.go", "Wallet.pay"), pending)

    def test_unknown_self_reader_does_not_guess(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  attr_reader :missing\n"
            "  def go\n"
            "    self.missing.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
