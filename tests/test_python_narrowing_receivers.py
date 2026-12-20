"""Regression tests for Python isinstance / match type narrowing of receivers.

``if isinstance(x, Wallet): x.pay()`` and match class patterns narrow the
receiver only inside the guarded body/arm. Unknown classes, tuples and
wildcards must never guess a receiver type.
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


class PythonNarrowingReceiverTests(unittest.TestCase):
    def test_isinstance_if_body_narrows_receiver(self):
        pending = _pending(_WALLET + """
def go(x):
    if isinstance(x, Wallet):
        x.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_isinstance_does_not_narrow_outside_body(self):
        pending = _pending(_WALLET + """
def go(x):
    if isinstance(x, Wallet):
        pass
    x.pay()
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "x.pay"), pending)

    def test_isinstance_tuple_does_not_guess(self):
        pending = _pending(_WALLET + """
class Other:
    def pay(self): pass
def go(x):
    if isinstance(x, (Wallet, Other)):
        x.pay()
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)

    def test_isinstance_unknown_class_does_not_guess(self):
        pending = _pending("""
def go(x):
    if isinstance(x, Unknown):
        x.pay()
""")
        self.assertNotIn(("go", "Unknown.pay"), pending)

    def test_match_class_pattern_narrows_subject(self):
        pending = _pending(_WALLET + """
def go(x):
    match x:
        case Wallet():
            x.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_match_as_pattern_narrows_bound_name(self):
        pending = _pending(_WALLET + """
def go(x):
    match x:
        case Wallet() as w:
            w.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_match_sequence_class_as_pattern_narrows_name(self):
        pending = _pending(_WALLET + """
def go(x):
    match x:
        case [Wallet() as first, *rest]:
            first.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_match_wildcard_does_not_guess(self):
        pending = _pending(_WALLET + """
def go(x):
    match x:
        case _:
            x.pay()
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)

    def test_match_unknown_class_does_not_guess(self):
        pending = _pending("""
def go(x):
    match x:
        case Unknown():
            x.pay()
""")
        self.assertNotIn(("go", "Unknown.pay"), pending)


if __name__ == "__main__":
    unittest.main()
