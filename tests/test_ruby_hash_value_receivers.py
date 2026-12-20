"""Regression tests for Ruby hash-literal value receivers.

``h = { a: Wallet.new }; h[:a].pay`` and ``h.each { |k, v| v.pay }`` /
``h.values.each { |v| v.pay }`` resolve the value type to ``Wallet.pay``.
Mixed hashes and single-parameter hash blocks must not guess.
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
class Other
  def pay; end
end
class App
"""


class RubyHashValueReceiverTests(unittest.TestCase):
    def test_hash_subscript_receiver(self):
        pending = _pending(_WALLET + """  def go
    h = { w: Wallet.new }
    h[:w].pay
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Other.pay"), pending)

    def test_hash_subscript_local_alias(self):
        pending = _pending(_WALLET + """  def go
    h = { w: Wallet.new }
    x = h[:w]
    x.pay
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_hash_each_two_params_value(self):
        pending = _pending(_WALLET + """  def go
    h = { a: Wallet.new }
    h.each { |k, v| v.pay }
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_hash_values_each(self):
        pending = _pending(_WALLET + """  def go
    h = { a: Wallet.new }
    h.values.each { |v| v.pay }
  end
end
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_mixed_hash_does_not_guess(self):
        pending = _pending(_WALLET + """  def go
    h = { a: Wallet.new, b: Other.new }
    h[:a].pay
  end
end
""")
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Other.pay"), pending)

    def test_single_param_hash_block_does_not_guess(self):
        pending = _pending(_WALLET + """  def go
    h = { a: Wallet.new }
    h.each { |v| v.pay }
  end
end
""")
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
