"""Regression tests for Scala field-chain receiver typing.

``h.wallet.pay()`` / ``this.h.wallet.pay()`` / ``val x = h.wallet; x.pay()``
resolve through class fields (constructor params and vals) and
``w.selfRef().pay()`` resolves through the method return type. Unknown fields
do not guess a receiver type.
"""

import os
import sqlite3
import tempfile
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


class ScalaFieldChainReceiverTests(unittest.TestCase):
    def test_param_field_chain(self):
        pending = _pending(
            "class Wallet { def pay(): Unit = {} }\n"
            "class Holder(val wallet: Wallet)\n"
            "object App { def run(h: Holder): Unit = { h.wallet.pay() } }\n"
        )
        self.assertIn(("App.run", "Wallet.pay"), pending)

    def test_this_and_own_class_field_chain(self):
        pending = _pending(
            "class Wallet { def pay(): Unit = {} }\n"
            "class Holder(val wallet: Wallet) {\n"
            "  def run(): Unit = { this.wallet.pay() }\n"
            "}\n"
            "class App {\n"
            "  val h = new Holder(new Wallet())\n"
            "  def go(): Unit = { this.h.wallet.pay() }\n"
            "}\n"
        )
        self.assertIn(("Holder.run", "Wallet.pay"), pending)
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_val_alias_from_field_chain(self):
        pending = _pending(
            "class Wallet { def pay(): Unit = {} }\n"
            "class Holder(val wallet: Wallet)\n"
            "object App { def run(h: Holder): Unit = {\n"
            "  val x = h.wallet\n"
            "  x.pay()\n"
            "} }\n"
        )
        self.assertIn(("App.run", "Wallet.pay"), pending)

    def test_method_return_chain_selfref(self):
        header = (
            "class Wallet {\n"
            "  def selfRef(): Wallet = this\n"
            "  def pay(): Unit = {}\n"
            "}\n"
        )
        single = _pending(
            header + "object App { def run(w: Wallet): Unit = { w.selfRef().pay() } }\n"
        )
        multi = _pending(
            header
            + "object App {\n"
              "  def run(w: Wallet): Unit = {\n"
              "    w.selfRef().pay()\n"
              "  }\n"
              "}\n"
        )
        self.assertIn(("App.run", "Wallet.pay"), single)
        self.assertIn(("App.run", "Wallet.pay"), multi)

    def test_unknown_field_does_not_guess(self):
        pending = _pending(
            "class Wallet { def pay(): Unit = {} }\n"
            "class Other { def pay(): Unit = {} }\n"
            "class Holder(val wallet: Wallet)\n"
            "object App { def run(h: Holder): Unit = { h.missing.pay() } }\n"
        )
        self.assertNotIn(("App.run", "Wallet.pay"), pending)
        self.assertNotIn(("App.run", "Other.pay"), pending)
        self.assertIn(("App.run", "pay"), pending)

    def test_sqlite_refs_edge_for_field_chain(self):
        edges = _build_edges({
            "scala/Wallet.scala": (
                "package app\nclass Wallet {\n  def pay(): Unit = {}\n}\n"
                "class Other {\n  def pay(): Unit = {}\n}\n"
            ),
            "scala/App.scala": (
                "package app\nclass Holder(val wallet: Wallet)\n"
                "object App {\n"
                "  def run(h: Holder): Unit = { h.wallet.pay() }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("scala/App.scala", "App.run", "scala/Wallet.scala", "Wallet.pay"),
            edges,
        )
        self.assertNotIn(
            ("scala/App.scala", "App.run", "scala/Wallet.scala", "Other.pay"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
