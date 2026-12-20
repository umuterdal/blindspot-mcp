"""Regression tests for PHP ``: self`` / ``: static`` return-type chains.

``Wallet::make()->pay()`` and ``$w->init()->pay()`` resolve to
``Wallet.pay`` when the method declares ``: self`` or ``: static``. Unknown
or foreign return types must not guess.
"""

import unittest

from blindspot.indexing.strategies.php_strategy import PHPParsingStrategy


def _pending(content):
    strategy = PHPParsingStrategy()
    _symbols, file_info = strategy.parse_file("php/a.php", content.lstrip("\n"))
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class PHPSelfReturnChainTests(unittest.TestCase):
    def test_self_return_chain(self):
        pending = _pending("""<?php
class Wallet {
    public function pay() {}
    public function init(): self { return $this; }
}
class App {
    public function go(Wallet $w) { $w->init()->pay(); }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertIn(("App.go", "Wallet.init"), pending)

    def test_static_return_factory_chain(self):
        pending = _pending("""<?php
class Wallet {
    public function pay() {}
    public static function make(): static { return new static(); }
}
class App {
    public function go() { Wallet::make()->pay(); }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertIn(("App.go", "Wallet.make"), pending)

    def test_unknown_return_chain_does_not_guess(self):
        pending = _pending("""<?php
class Wallet {
    public function pay() {}
}
class App {
    public function go($x) { $x->init()->pay(); }
}
""")
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
