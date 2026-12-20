"""Regression tests for TypeScript class field / static property receivers.

- ``private wallet = new Wallet(); this.wallet.pay()`` resolves through the
  inferred field initializer type.
- ``staticmethod``-style static property: ``App.shared.pay()`` resolves via
  ``static shared = new Wallet()``.
- Explicit annotation on a field still wins; unknown / ``any`` fields do not
  guess.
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


class TSPropertyReceiverTests(unittest.TestCase):
    def test_this_field_initializer_receiver(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  private wallet = new Wallet();\n"
                "  go() { this.wallet.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)

    def test_static_property_receiver(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  static shared = new Wallet();\n"
                "  go() { App.shared.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)

    def test_explicit_field_annotation_receiver(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  private wallet: Wallet;\n"
                "  go() { this.wallet.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)

    def test_unknown_field_does_not_guess(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  private wallet: any;\n"
                "  go() { this.wallet.pay(); }\n"
                "}\n"
            ),
        })
        self.assertNotIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)

    def test_destructured_this_field_receiver(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  wallet = new Wallet();\n"
                "  go() { const { wallet } = this; wallet.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)

    def test_destructured_alias_and_unknown_key(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  wallet = new Wallet();\n"
                "  go() { const { wallet: w, missing } = this; w.pay(); missing.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)
        self.assertNotIn(("ts/a.ts", "App.go", "ts/a.ts", "missing.pay"), edges)

    def test_getter_property_receiver(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  wallet = new Wallet();\n"
                "  get service(): Wallet { return this.wallet; }\n"
                "  go() { this.service.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)

    def test_param_getter_and_field_receiver(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  wallet = new Wallet();\n"
                "  get service(): Wallet { return this.wallet; }\n"
                "  run(a: App) { a.service.pay(); a.wallet.pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("ts/a.ts", "App.run", "ts/a.ts", "Wallet.pay"), edges)

    def test_param_unknown_property_does_not_guess(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  wallet: any;\n"
                "  run(a: App) { a.wallet.pay(); a.missing.pay(); }\n"
                "}\n"
            ),
        })
        self.assertNotIn(("ts/a.ts", "App.run", "ts/a.ts", "Wallet.pay"), edges)
        self.assertNotIn(("ts/a.ts", "App.run", "ts/a.ts", "App.missing.pay"), edges)

    def test_unknown_static_property_does_not_guess(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "class App {\n"
                "  static shared: any;\n"
                "  go() { App.shared.pay(); }\n"
                "}\n"
            ),
        })
        self.assertNotIn(("ts/a.ts", "App.go", "ts/a.ts", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
