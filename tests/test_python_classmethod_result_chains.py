"""Regression tests for Python classmethod/staticmethod result chains.

- ``App.make().pay()`` resolves through the annoted return type of a
  same-file classmethod/staticmethod.
- ``w = App.make(); w.pay()`` binds the local to the annotated result.
- Unknown callees do not guess.
"""

import textwrap
import unittest


def _pending(content):
    from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

    _, info = PythonParsingStrategy().parse_file("py/a.py", content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(info, "pending_calls", None) or [])
    }


_HEADER = textwrap.dedent(
    """
    class Wallet:
        def pay(self):
            pass

    class App:
        @classmethod
        def make(cls) -> "Wallet":
            return Wallet()

        @staticmethod
        def build() -> "Wallet":
            return Wallet()

        def other(self):
            return 1
    """
)


class PythonClassMethodResultChainTests(unittest.TestCase):
    def test_classmethod_chain(self):
        pending = _pending(_HEADER + "def run():\n    App.make().pay()\n")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_staticmethod_chain(self):
        pending = _pending(_HEADER + "def run():\n    App.build().pay()\n")
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_local_from_classmethod(self):
        pending = _pending(
            _HEADER + "def run():\n    w = App.make()\n    w.pay()\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_unknown_class_method_does_not_guess(self):
        pending = _pending(_HEADER + "def run():\n    App.other().pay()\n")
        self.assertNotIn(("run", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
