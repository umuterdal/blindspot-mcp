"""Regression tests for TypeScript field-chain and array element receivers.

- ``b.wallet.pay()`` where ``b: Box`` and ``Box.wallet: Wallet`` resolves
  to ``Wallet.pay`` (both parameter and ``new Box()`` local forms).
- Nested ``this.box.wallet.pay()`` resolves hop by hop through declared
  fields (same-file and cross-file).
- Flat collection element types resolve through ``for (const w of items)``,
  ``Array<Wallet>`` generics, ``items[0]``, and ``items.forEach/map(w => ...)``
  arrow callbacks, including class fields ``wallets: Wallet[]``.
- Unknown types, fields and nested arrays (``any[]``, ``Wallet[][]``) never
  guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(content):
    from blindspot.indexing.strategies.typescript_strategy import (
        TypeScriptParsingStrategy,
    )

    _, file_info = TypeScriptParsingStrategy().parse_file("ts/a.ts", content)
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


_HEADER = (
    "export class Wallet { pay() {} }\n"
    "export class Box { wallet = new Wallet(); }\n"
)


class TSFieldChainReceiverTests(unittest.TestCase):
    def test_param_field_chain(self):
        pending = _pending(
            _HEADER
            + "export function run(b: Box) { b.wallet.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Box.wallet.pay"), pending)

    def test_new_local_field_chain(self):
        pending = _pending(
            _HEADER
            + "export function run() { const b = new Box(); b.wallet.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Box.wallet.pay"), pending)

    def test_this_nested_field_chain(self):
        pending = _pending(
            _HEADER
            + "export class App {\n"
              "  box: Box;\n"
              "  go() { this.box.wallet.pay(); }\n"
              "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Box.wallet.pay"), pending)

    def test_field_chain_cross_file(self):
        edges = _build_edges({
            "ts/w.ts": "export class Wallet { pay() {} }\n",
            "ts/box.ts": (
                "import { Wallet } from './w';\n"
                "export class Box { wallet = new Wallet(); }\n"
            ),
            "ts/use.ts": (
                "import { Box } from './box';\n"
                "export function run(b: Box) { b.wallet.pay(); }\n"
            ),
        })
        self.assertIn(("ts/use.ts", "run", "ts/w.ts", "Wallet.pay"), edges)
        self.assertNotIn(("ts/use.ts", "run", "ts/box.ts", "Box.wallet.pay"), edges)

    def test_unknown_field_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "export function run(b: Box) { b.missing.pay(); }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)


class TSArrayElementReceiverTests(unittest.TestCase):
    def test_for_of_array_element_param(self):
        pending = _pending(
            _HEADER
            + "export function run(items: Wallet[]) {\n"
              "  for (const w of items) { w.pay(); }\n"
              "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_for_of_array_generic_param(self):
        pending = _pending(
            _HEADER
            + "export function run(items: Array<Wallet>) {\n"
              "  for (const w of items) { w.pay(); }\n"
              "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_class_collection_field_foreach_arrow(self):
        pending = _pending(
            _HEADER
            + "export class App {\n"
              "  wallets: Wallet[] = [];\n"
              "  go() { this.wallets.forEach(w => w.pay()); }\n"
              "}\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Wallet.forEach"), pending)

    def test_param_foreach_and_map_arrow(self):
        pending = _pending(
            _HEADER
            + "export function run(items: Wallet[]) {\n"
              "  items.forEach(w => w.pay());\n"
              "  items.map(w => w.pay());\n"
              "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Wallet.forEach"), pending)
        self.assertNotIn(("run", "Wallet.map"), pending)

    def test_subscript_element_receiver(self):
        pending = _pending(
            _HEADER
            + "export function run(items: Wallet[]) {\n"
              "  items[0].pay();\n"
              "  const w = items[0];\n"
              "  w.pay();\n"
              "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_unknown_and_nested_collections_do_not_guess(self):
        for declaration in ("items: any[]", "items: Wallet[][]"):
            pending = _pending(
                _HEADER
                + f"export function run({declaration}) {{\n"
                  "  for (const w of items) { w.pay(); }\n"
                  "  items.forEach(w => w.pay());\n"
                  "}\n"
            )
            self.assertNotIn(
                ("run", "Wallet.pay"),
                pending,
                f"unexpected guess for {declaration}: {pending}",
            )


if __name__ == "__main__":
    unittest.main()
