"""Regression tests for Ruby own-method return chains without receiver.

`def make; Wallet.new; end` on `App` types `make.pay` (bare call) and
`self.make.pay` as `Wallet.pay`. Unknown methods and ambiguous return
types do not guess.
"""

import unittest

from blindspot.indexing.strategies.ruby_strategy import RubyParsingStrategy


def _pending(content):
    _, file_info = RubyParsingStrategy().parse_file("rb/a.rb", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_HEADER = (
    "class Wallet\n"
    "  def pay; end\n"
    "end\n"
    "class App\n"
    "  def make\n"
    "    Wallet.new\n"
    "  end\n"
    "  def run\n"
    "    %s\n"
    "  end\n"
    "end\n"
)


class RubyOwnMethodReturnChainTests(unittest.TestCase):
    def test_bare_own_method_return_chain(self):
        pending = _pending(_HEADER % "make.pay")
        self.assertIn(("App.run", "Wallet.pay"), pending)

    def test_self_own_method_return_chain(self):
        pending = _pending(_HEADER % "self.make.pay")
        self.assertIn(("App.run", "Wallet.pay"), pending)

    def test_local_from_own_method_return(self):
        pending = _pending(_HEADER % "w = make\n    w.pay")
        self.assertIn(("App.run", "Wallet.pay"), pending)

    def test_unknown_bare_method_does_not_guess(self):
        pending = _pending(_HEADER % "missing.pay")
        self.assertNotIn(("App.run", "Wallet.pay"), pending)

    def test_ambiguous_return_does_not_guess(self):
        pending = _pending(
            "class Wallet\n  def pay; end\nend\n"
            "class Other\n  def pay; end\nend\n"
            "class App\n"
            "  def make\n    Wallet.new\n  end\n"
            "  def make\n    Other.new\n  end\n"
            "  def run\n    make.pay\n  end\n"
            "end\n"
        )
        self.assertNotIn(("App.run", "Wallet.pay"), pending)
        self.assertNotIn(("App.run", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
