"""Regression tests for Python PEP 604 optional container receivers.

``ws: list[Wallet] | None`` with ``for w in ws or []: w.pay()`` and
``m: dict[str, Wallet] | None`` with ``for k, v in (m or {}).items(): v.pay()``
resolve to ``Wallet.pay``. Unions of two different containers must not guess.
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


class PythonOptionalContainerTests(unittest.TestCase):
    def test_optional_list_for_or_empty(self):
        pending = _pending(_WALLET + """
def go(ws: list[Wallet] | None):
    for w in ws or []:
        w.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_optional_list_direct_for(self):
        pending = _pending(_WALLET + """
def go(ws: list[Wallet] | None):
    for w in ws:
        w.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_optional_dict_items_or_empty(self):
        pending = _pending(_WALLET + """
def go(m: dict[str, Wallet] | None):
    for k, v in (m or {}).items():
        v.pay()
""")
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_optional_list_class_attribute(self):
        pending = _pending(_WALLET + """
class App:
    ws: list[Wallet] | None = None
    def go(self):
        for w in self.ws or []:
            w.pay()
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_union_of_two_containers_does_not_guess(self):
        pending = _pending(_WALLET + """
class Other:
    def pay(self): pass
def go(ws: list[Wallet] | list[Other]):
    for w in ws:
        w.pay()
""")
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
