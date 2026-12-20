"""Regression tests for TypeScript inline object-literal parameter typing.

- ``function run(app: { wallet: Wallet }) { app.wallet.pay() }`` resolves
  ``app.wallet`` via the inline object type.
- Destructured ``{ wallet }: { wallet: Wallet }`` / alias ``{ wallet: w }``
  bind the local to the property type.
- Unknown properties and named interfaces (not expanded) do not guess.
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
    "export class Bank { save() {} }\n"
)


class TSObjectLiteralParamTests(unittest.TestCase):
    def test_inline_object_param_property_chain(self):
        pending = _pending(
            _HEADER
            + "function run(app: { wallet: Wallet }) { app.wallet.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_destructured_object_param_binding(self):
        pending = _pending(
            _HEADER
            + "function run({ wallet }: { wallet: Wallet }) { wallet.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_destructured_alias_and_multiple_props(self):
        pending = _pending(
            _HEADER
            + "function run({ wallet: w, b: bank }: "
              "{ wallet: Wallet; b: Bank }) { w.pay(); bank.save(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertIn(("run", "Bank.save"), pending)

    def test_unknown_property_on_object_param_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "function run(app: { wallet: Wallet }) { app.missing.pay(); }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_named_interface_param_not_expanded(self):
        pending = _pending(
            _HEADER
            + "interface Ctx { wallet: Wallet }\n"
              "function run(ctx: Ctx) { ctx.wallet.pay(); }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_destructured_local_from_object_param(self):
        pending = _pending(
            _HEADER
            + "function run(app: { wallet: Wallet }) {\n"
              "  const { wallet } = app;\n"
              "  wallet.pay();\n"
              "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_destructured_local_alias_from_object_param(self):
        pending = _pending(
            _HEADER
            + "function run(app: { wallet: Wallet }) {\n"
              "  const { wallet: w } = app;\n"
              "  w.pay();\n"
              "}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_destructured_local_unknown_key_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "function run(app: { wallet: Wallet }) {\n"
              "  const { missing } = app;\n"
              "  missing.pay();\n"
              "}\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_object_param_cross_file_refs(self):
        edges = _build_edges({
            "ts/w.ts": (
                "export class Wallet { pay() {} }\n"
            ),
            "ts/use.ts": (
                "import { Wallet } from './w';\n"
                "export function run(app: { wallet: Wallet }) {\n"
                "  app.wallet.pay();\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/use.ts", "run", "ts/w.ts", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
