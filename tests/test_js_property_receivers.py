"""Regression tests for JavaScript class field / static property receivers.

- ``wallet = new Wallet(); this.wallet.pay()`` resolves through the
  inferred field initializer type.
- ``static shared = new Wallet(); App.shared.pay()`` resolves via the
  static field type.
- Unknown field does not guess.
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


class JSPropertyReceiverTests(unittest.TestCase):
    def test_this_field_initializer_receiver(self):
        edges = _build_edges({
            "js/a.js": (
                "class Wallet { pay() { return 1; } }\n"
                "class App {\n"
                "  wallet = new Wallet();\n"
                "  go() { this.wallet.pay(); }\n"
                "}\n"
                "module.exports = { App, Wallet };\n"
            ),
        })
        self.assertIn(("js/a.js", "App.go", "js/a.js", "Wallet.pay"), edges)

    def test_static_property_receiver(self):
        edges = _build_edges({
            "js/a.js": (
                "class Wallet { pay() { return 1; } }\n"
                "class App {\n"
                "  static shared = new Wallet();\n"
                "  go() { App.shared.pay(); }\n"
                "}\n"
                "module.exports = { App, Wallet };\n"
            ),
        })
        self.assertIn(("js/a.js", "App.go", "js/a.js", "Wallet.pay"), edges)

    def test_constructor_assignment_receiver(self):
        edges = _build_edges({
            "js/a.js": (
                "class Wallet { pay() { return 1; } }\n"
                "class App {\n"
                "  constructor() { this.wallet = new Wallet(); }\n"
                "  go() { this.wallet.pay(); }\n"
                "}\n"
                "module.exports = { App, Wallet };\n"
            ),
        })
        self.assertIn(("js/a.js", "App.go", "js/a.js", "Wallet.pay"), edges)

    def test_destructured_this_field_receiver(self):
        edges = _build_edges({
            "js/a.js": (
                "class Wallet { pay() { return 1; } }\n"
                "class App {\n"
                "  wallet = new Wallet();\n"
                "  go() { const { wallet } = this; wallet.pay(); }\n"
                "}\n"
                "module.exports = { App, Wallet };\n"
            ),
        })
        self.assertIn(("js/a.js", "App.go", "js/a.js", "Wallet.pay"), edges)

    def test_unknown_static_property_does_not_guess(self):
        edges = _build_edges({
            "js/a.js": (
                "class Wallet { pay() { return 1; } }\n"
                "class App {\n"
                "  go() { App.missing.pay(); }\n"
                "}\n"
                "module.exports = { App, Wallet };\n"
            ),
        })
        self.assertNotIn(("js/a.js", "App.go", "js/a.js", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
