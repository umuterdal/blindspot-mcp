"""Regression tests for Ruby class-method / instance-method receiver chains.

``Factory.make.pay`` (singleton method returning ``Wallet.new``),
``m.make.pay`` (instance method returning ``Wallet.new``) and
``@m.make.pay`` resolve to ``Wallet.pay``. Unknown receivers and ambiguous
return types must not guess.
"""

import unittest

from blindspot.indexing.strategies.ruby_strategy import RubyParsingStrategy


def _pending(content):
    _, file_info = RubyParsingStrategy().parse_file("rb/a.rb", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_WALLET = """class Wallet
  def pay; end
end
"""


class RubyClassMethodReceiverChainTests(unittest.TestCase):
    def test_singleton_method_return_chain(self):
        pending = _pending(_WALLET + """
class Factory
  def self.make
    Wallet.new
  end
end
class App
  def go
    Factory.make.pay
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertIn(("App.go", "Factory.make"), pending)

    def test_instance_method_return_chain_on_typed_local(self):
        pending = _pending(_WALLET + """
class Maker
  def make
    Wallet.new
  end
end
class App
  def go
    m = Maker.new
    m.make.pay
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_instance_method_return_chain_on_ivar(self):
        pending = _pending(_WALLET + """
class Maker
  def make
    Wallet.new
  end
end
class App
  def initialize
    @m = Maker.new
  end
  def go
    @m.make.pay
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_unknown_receiver_method_chain_does_not_guess(self):
        pending = _pending(_WALLET + """
class App
  def go(x)
    x.make.pay
    Unknown.make.pay
  end
end
""")
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
