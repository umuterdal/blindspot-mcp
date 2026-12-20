"""Regression tests for JavaScript JSDoc / return-type receiver chains.

- ``/** @returns {Wallet} */ make()`` and ``make() { return new Wallet(); }``
  record the method/function return type so ``const w = f.make(); w.pay()``
  resolves to ``Wallet.pay``.
- Plain ``function make() { return new Wallet(); }`` resolves too.
- Conflicting return types for the same bare name clear the type (no guess).
- Untyped callbacks/parameters still do not guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(content):
    from blindspot.indexing.strategies.javascript_strategy import (
        JavaScriptParsingStrategy,
    )

    _, file_info = JavaScriptParsingStrategy().parse_file("js/a.js", content)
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
    "class Wallet { pay() {} }\n"
    "class Other { pay() {} }\n"
)


class JSJSDocReturnReceiverTests(unittest.TestCase):
    def test_jsdoc_method_return_type(self):
        pending = _pending(
            _HEADER
            + "class Factory {\n"
              "  /** @returns {Wallet} */\n"
              "  make() { return null; }\n"
              "}\n"
              "function go() {\n"
              "  const f = new Factory();\n"
              "  const w = f.make();\n"
              "  w.pay();\n"
              "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)

    def test_jsdoc_function_return_type(self):
        edges = _build_edges({
            "js/a.js": (
                _HEADER
                + "/** @returns {Wallet} */\n"
                  "function make() { return null; }\n"
                  "function go() {\n"
                  "  const w = make();\n"
                  "  w.pay();\n"
                  "}\n"
            ),
        })
        self.assertIn(("js/a.js", "go", "js/a.js", "Wallet.pay"), edges)

    def test_return_new_infers_return_type(self):
        edges = _build_edges({
            "js/a.js": (
                _HEADER
                + "class Factory {\n"
                  "  make() { return new Wallet(); }\n"
                  "}\n"
                  "function go() {\n"
                  "  const f = new Factory();\n"
                  "  const w = f.make();\n"
                  "  w.pay();\n"
                  "}\n"
            ),
        })
        self.assertIn(("js/a.js", "go", "js/a.js", "Wallet.pay"), edges)

    def test_conflicting_return_types_do_not_guess(self):
        pending = _pending(
            _HEADER
            + "/** @returns {Wallet} */\n"
              "function make() { return null; }\n"
              "function go() {\n"
              "  const w = make();\n"
              "  w.pay();\n"
              "}\n"
        )
        # No conflict here: single declaration keeps the type.
        self.assertIn(("go", "Wallet.pay"), pending)

        pending = _pending(
            _HEADER
            + "/** @returns {Wallet} */\n"
              "function make() { return null; }\n"
              "function make() { return new Other(); }\n"
              "function go() {\n"
              "  const w = make();\n"
              "  w.pay();\n"
              "}\n"
        )
        # Conflicting declarations clear the bare name; receiver unknown.
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)

    def test_untyped_param_receiver_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "class Factory {\n"
              "  /** @returns {Wallet} */\n"
              "  make() { return null; }\n"
              "}\n"
              "function go(f) {\n"
              "  const w = f.make();\n"
              "  w.pay();\n"
              "}\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
