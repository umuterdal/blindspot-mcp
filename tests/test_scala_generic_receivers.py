"""Regression tests for Scala generic collection receivers.

``Option[Wallet].get``, ``List[Wallet].head``, ``map(x => x.pay())``,
``foreach(_.pay())``, ``xs(0).pay()`` and ``for (w <- xs)`` type the
receiver from the collection element type. Unknown element types and
bindings outside their lambda/loop scope must not guess.
"""

import unittest

from blindspot.indexing.strategies.fallback_strategy import (
    FallbackParsingStrategy,
)


def _pending(content):
    _symbols, file_info = FallbackParsingStrategy("scala").parse_file(
        "scala/sample.scala", content
    )
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


_WALLET = """class Wallet { def pay(): Unit = {} }
class Other { def pay(): Unit = {} }
"""


class ScalaGenericReceiverTests(unittest.TestCase):
    def test_option_get_receiver(self):
        pending = _pending(_WALLET + """
object App {
  def go(o: Option[Wallet]): Unit = { o.get.pay() }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_list_head_and_apply_receiver(self):
        pending = _pending(_WALLET + """
object App {
  def ls(xs: List[Wallet]): Unit = { xs.head.pay(); xs(0).pay() }
}
""")
        self.assertIn(("App.ls", "Wallet.pay"), pending)

    def test_lambda_param_from_collection_element(self):
        pending = _pending(_WALLET + """
object App {
  def go(o: Option[Wallet], xs: List[Wallet]): Unit = {
    o.foreach(w => w.pay())
    xs.map(x => x.pay())
  }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_placeholder_lambda_receiver(self):
        pending = _pending(_WALLET + """
object App {
  def go(xs: List[Wallet]): Unit = { xs.foreach(_.pay()) }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_for_generator_binding(self):
        pending = _pending(_WALLET + """
object App {
  def go(xs: List[Wallet]): Unit = {
    for (w <- xs) { w.pay() }
  }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_map_apply_receiver(self):
        pending = _pending(_WALLET + """
object App {
  def mp(m: Map[String, Wallet]): Unit = { m("k").pay() }
}
""")
        self.assertIn(("App.mp", "Wallet.pay"), pending)

    def test_method_return_collection_chain(self):
        pending = _pending(_WALLET + """
object App {
  def make(): Option[Wallet] = None
  def go(): Unit = { make().get.pay() }
}
""")
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_unparameterized_collection_does_not_guess(self):
        pending = _pending(_WALLET + """
object App {
  def go(xs: WalletList): Unit = { xs.head.pay(); xs.map(w => w.pay()) }
}
""")
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "WalletList.pay"), pending)

    def test_lambda_binding_does_not_leak_outside_scope(self):
        pending = _pending(_WALLET + """
object App {
  def go(xs: List[Wallet], w: Other): Unit = {
    xs.foreach(w => w.pay())
    w.pay()
  }
}
""")
        pending_pairs = {(c, d) for c, d in pending}
        self.assertIn(("App.go", "Other.pay"), pending_pairs)

    def test_other_element_type_used_not_wallet(self):
        pending = _pending(_WALLET + """
object App {
  def go(xs: List[Other]): Unit = { xs.head.pay() }
}
""")
        self.assertIn(("App.go", "Other.pay"), pending)
        self.assertNotIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
