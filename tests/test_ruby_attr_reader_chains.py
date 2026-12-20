"""Regression tests for Ruby ``attr_reader`` + typed-ivar receiver chains.

`attr_reader :wallet` + `@wallet = Wallet.new` lets `self.wallet.pay`
resolve to `Wallet.pay`; the reader call itself is emitted too.
`attr_accessor` also exposes the writer, multiple readers infer
independently, and singleton-method readers type their return. Unknown
or untyped readers never fabricate a class guess.
"""

import unittest


def _pending(content):
    from blindspot.indexing.strategies.ruby_strategy import RubyParsingStrategy

    _, file_info = RubyParsingStrategy().parse_file("rb/a.rb", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class RubyAttrReaderChainTests(unittest.TestCase):
    def test_self_reader_chain_emits_reader_and_target(self):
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
            "    wallet.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertIn(("App.go", "App.wallet"), pending)
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_bare_reader_chain_resolves_from_typed_ivar(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class Other\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  attr_reader :wallet\n"
            "  def initialize\n"
            "    @wallet = Wallet.new\n"
            "  end\n"
            "  def go\n"
            "    wallet.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Other.pay"), pending)

    def test_attr_accessor_reads_and_writes_wallet(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  attr_accessor :wallet\n"
            "  def initialize\n"
            "    @wallet = Wallet.new\n"
            "  end\n"
            "  def go\n"
            "    self.wallet.pay\n"
            "    wallet.pay\n"
            "    self.wallet = Wallet.new\n"
            "  end\n"
            "end\n"
        )
        self.assertIn(("App.go", "App.wallet"), pending)
        self.assertIn(("App.go", "App.wallet="), pending)
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_unknown_reader_does_not_guess_class(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  attr_reader :missing\n"
            "  def go\n"
            "    self.missing.pay\n"
            "    missing.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)

    def test_multiple_attr_readers_infer_independently(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class Bank\n"
            "  def transfer; end\n"
            "end\n"
            "class App\n"
            "  attr_reader :wallet, :bank\n"
            "  def initialize\n"
            "    @wallet = Wallet.new\n"
            "    @bank = Bank.new\n"
            "  end\n"
            "  def go\n"
            "    self.wallet.pay\n"
            "    self.bank.transfer\n"
            "  end\n"
            "end\n"
        )
        self.assertIn(("App.go", "App.wallet"), pending)
        self.assertIn(("App.go", "App.bank"), pending)
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertIn(("App.go", "Bank.transfer"), pending)
        self.assertNotIn(("App.go", "Wallet.transfer"), pending)

    def test_manual_singleton_reader_chain(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  def self.wallet\n"
            "    Wallet.new\n"
            "  end\n"
            "  def go\n"
            "    self.wallet.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertIn(("App.go", "App.wallet"), pending)
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_ivar_typed_in_other_class_not_guessed(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class Other\n"
            "  def initialize\n"
            "    @wallet = Wallet.new\n"
            "  end\n"
            "end\n"
            "class App\n"
            "  attr_reader :wallet\n"
            "  def go\n"
            "    self.wallet.pay\n"
            "    wallet.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)

    def test_ivar_assigned_from_method_call_not_guessed(self):
        pending = _pending(
            "class Wallet\n"
            "  def pay; end\n"
            "end\n"
            "class App\n"
            "  attr_reader :wallet\n"
            "  def initialize\n"
            "    @wallet = make()\n"
            "  end\n"
            "  def go\n"
            "    self.wallet.pay\n"
            "    wallet.pay\n"
            "  end\n"
            "end\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
