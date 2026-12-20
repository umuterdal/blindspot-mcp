"""Regression tests for ``typing.cast`` receiver typing in Python.

``w = cast(Wallet, x)`` (also ``mod.cast``) types ``w`` as ``Wallet`` so
``w.pay()`` resolves. Unknown or missing type targets must not guess.
"""

import unittest

from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy


def _pending(content):
    strategy = PythonParsingStrategy()
    _symbols, file_info = strategy.parse_file("py/sample.py", content.lstrip("\n"))
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_WALLET = """class Wallet:
    def pay(self): pass
"""


class PythonCastReceiverTests(unittest.TestCase):
    def test_cast_name_types_receiver(self):
        pending = _pending("from typing import cast\n" + _WALLET + """
def go(x):
    w = cast(Wallet, x)
    w.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_cast_attribute_form_types_receiver(self):
        pending = _pending("import typing\n" + _WALLET + """
def go(x):
    w = typing.cast(Wallet, x)
    w.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_cast_unknown_target_does_not_guess(self):
        pending = _pending("from typing import cast\n" + _WALLET + """
def go(x):
    w = cast(Unknown, x)
    w.pay()
""")
        self.assertNotIn(("go", "Unknown.pay"), pending)
        self.assertNotIn(("go", "Wallet.pay"), pending)

    def test_cast_without_type_arg_does_not_guess(self):
        pending = _pending("from typing import cast\n" + _WALLET + """
def go(x):
    w = cast()
    w.pay()
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
