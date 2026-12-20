"""Regression tests for Python class attribute container typing.

``self.ws = ws`` where ``ws: list[Wallet]`` and annotated class attributes
``ws: list[Wallet]`` / ``m: dict[str, Wallet]`` let ``self.ws[0].pay()``,
``for w in self.ws: w.pay()``, ``self.m["a"].pay()`` and
``for w in self.m.values(): w.pay()`` resolve to ``Wallet.pay``. Unknown
attributes must not guess.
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


class PythonClassContainerAttributeTests(unittest.TestCase):
    def test_ctor_injected_list_attribute_index(self):
        pending = _pending(_WALLET + """
class App:
    def __init__(self, ws: list[Wallet]):
        self.ws = ws
    def go(self):
        self.ws[0].pay()
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_ctor_injected_list_attribute_for_loop(self):
        pending = _pending(_WALLET + """
class App:
    def __init__(self, ws: list[Wallet]):
        self.ws = ws
    def go(self):
        for w in self.ws:
            w.pay()
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_annotated_class_list_attribute(self):
        pending = _pending(_WALLET + """
class App:
    ws: list[Wallet]
    def go(self):
        for w in self.ws:
            w.pay()
        self.ws[0].pay()
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_ctor_injected_dict_attribute(self):
        pending = _pending(_WALLET + """
class App:
    def __init__(self, m: dict[str, Wallet]):
        self.m = m
    def go(self):
        for w in self.m.values():
            w.pay()
        self.m["a"].pay()
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_unknown_attribute_container_does_not_guess(self):
        pending = _pending(_WALLET + """
class App:
    def go(self):
        for w in self.ws:
            w.pay()
        self.m["a"].pay()
""")
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
