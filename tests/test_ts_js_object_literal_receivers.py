"""Regression tests for TS/JS object-literal property receiver typing.

``const o = { wallet: new Wallet() }`` with ``o.wallet.pay()`` and
``const { wallet } = o; wallet.pay()`` resolve to ``Wallet.pay`` in both
TypeScript and JavaScript strategies. Unknown property values and unknown
properties must not guess.
"""

import unittest

from blindspot.indexing.strategies.javascript_strategy import (
    JavaScriptParsingStrategy,
)
from blindspot.indexing.strategies.typescript_strategy import (
    TypeScriptParsingStrategy,
)


def _pending(strategy, content):
    path = "a.ts" if isinstance(strategy, TypeScriptParsingStrategy) else "a.js"
    _symbols, file_info = strategy.parse_file(path, content.lstrip("\n"))
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class TSJSLiteralObjectReceiverTests(unittest.TestCase):
    def test_ts_local_object_literal(self):
        pending = _pending(
            TypeScriptParsingStrategy(),
            "class Wallet { pay() {} }\n"
            "function go() { const o = { wallet: new Wallet() }; o.wallet.pay(); }\n",
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_ts_module_object_literal(self):
        pending = _pending(
            TypeScriptParsingStrategy(),
            "class Wallet { pay() {} }\n"
            "const o = { wallet: new Wallet() };\n"
            "function go() { o.wallet.pay(); }\n",
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_ts_destructured_local_from_object_literal(self):
        pending = _pending(
            TypeScriptParsingStrategy(),
            "class Wallet { pay() {} }\n"
            "function go() { const o = { wallet: new Wallet() }; "
            "const { wallet } = o; wallet.pay(); }\n",
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_js_local_object_literal(self):
        pending = _pending(
            JavaScriptParsingStrategy(),
            "class Wallet { pay() {} }\n"
            "function go() { const o = { wallet: new Wallet() }; o.wallet.pay(); }\n",
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_js_module_object_literal(self):
        pending = _pending(
            JavaScriptParsingStrategy(),
            "class Wallet { pay() {} }\n"
            "const o = { wallet: new Wallet() };\n"
            "function go() { o.wallet.pay(); }\n",
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_js_destructured_local_from_object_literal(self):
        pending = _pending(
            JavaScriptParsingStrategy(),
            "class Wallet { pay() {} }\n"
            "function go() { const o = { wallet: new Wallet() }; "
            "const { wallet } = o; wallet.pay(); }\n",
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_unknown_property_value_does_not_guess(self):
        for strategy in (TypeScriptParsingStrategy(), JavaScriptParsingStrategy()):
            pending = _pending(
                strategy,
                "class Wallet { pay() {} }\n"
                "function go() { const o = { wallet: makeIt(), other: 1 }; "
                "o.wallet.pay(); o.other.pay(); }\n",
            )
            self.assertNotIn(("go", "Wallet.pay"), pending)
            self.assertNotIn(("go", "Wallet.other"), pending)


if __name__ == "__main__":
    unittest.main()
