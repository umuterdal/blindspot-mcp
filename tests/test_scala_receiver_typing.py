"""Regression tests for Scala typed receivers and in-class calls.

Constructor parameters (``class Service(m: Wallet)``), class fields
(``private val svc: Wallet = new Wallet()``), locally inferred values from
method return types and ``this``/``super`` calls qualify to the owning class
or superclass; ``Billing.charge(1)`` object calls keep working.
"""

import os
import sqlite3
import tempfile
import unittest


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content.lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT sc.path, s_caller.short_name,
                       cl.path, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                JOIN files sc ON sc.id = s_caller.file_id
                JOIN files cl ON cl.id = s_called.file_id
                """
            ).fetchall()
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


SCALA = """package app

class Wallet {
  def pay(): Unit = {}
}
class Other {
  def pay(): Unit = {}
}
class Base {
  def base(): Unit = {}
}
class Service(m: Wallet) extends Base {
  private val svc: Wallet = new Wallet()
  def go(): Unit = { m.pay(); svc.pay(); helper(); this.helper(); super.base(); val w = make(); w.pay(); make().pay() }
  def helper(): Unit = {}
  def make(): Wallet = new Wallet()
}
"""


class ScalaReceiverTypingTests(unittest.TestCase):
    def test_typed_receivers_and_in_class_calls(self):
        edges = _build_edges({"scala/A.scala": SCALA})
        self.assertIn(("scala/A.scala", "Service.go", "scala/A.scala", "Wallet.pay"), edges)
        self.assertIn(("scala/A.scala", "Service.go", "scala/A.scala", "Service.helper"), edges)
        self.assertIn(("scala/A.scala", "Service.go", "scala/A.scala", "Base.base"), edges)
        self.assertNotIn(("scala/A.scala", "Service.go", "scala/A.scala", "Other.pay"), edges)

    def test_chain_from_typed_local_and_method_return(self):
        edges = _build_edges({"scala/A.scala": SCALA})
        self.assertIn(("scala/A.scala", "Service.go", "scala/A.scala", "Wallet.pay"), edges)

    def test_object_qualified_call_still_resolves(self):
        edges = _build_edges({
            "scala/B.scala": (
                "package app\nobject Billing {\n  def charge(x: Int): Int = x\n}\n"
                "object Other {\n  def charge(x: Int): Int = x\n}\n"
                "object Main {\n  def run(): Unit = { Billing.charge(1) }\n}\n"
            ),
        })
        self.assertIn(("scala/B.scala", "Main.run", "scala/B.scala", "Billing.charge"), edges)
        self.assertNotIn(("scala/B.scala", "Main.run", "scala/B.scala", "Other.charge"), edges)

    def test_cross_file_typed_param(self):
        edges = _build_edges({
            "scala/Wallet.scala": "package app\nclass Wallet {\n  def pay(): Unit = {}\n}\n",
            "scala/Other.scala": "package app\nclass Other {\n  def pay(): Unit = {}\n}\n",
            "scala/Service.scala": (
                "package app\nclass Service(m: Wallet) {\n  def go(): Unit = { m.pay() }\n}\n"
            ),
        })
        self.assertIn(("scala/Service.scala", "Service.go", "scala/Wallet.scala", "Wallet.pay"), edges)
        self.assertNotIn(("scala/Service.scala", "Service.go", "scala/Other.scala", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
