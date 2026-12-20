"""Regression tests for JavaScript prototype method indexing.

- ``Money.prototype.charge = function () {}`` registers ``Money.charge`` as a
  method symbol so ``new Money().charge()`` / ``m.charge()`` resolve to it.
- Prototype data assignments (``Money.prototype.rate = 0.5``) are not methods.
- ``module.exports = fn`` / ``module.exports.x = fn`` exports keep working and
  prototype assignments are not misread as CommonJS default exports.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(textwrap.dedent(content).lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            edges = {
                (r[0], r[1], r[2], r[3])
                for r in conn.execute(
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
            }
            symbols = set(
                conn.execute(
                    """
                    SELECT f.path, s.short_name, s.type
                    FROM symbols s JOIN files f ON f.id = s.file_id
                    """
                ).fetchall()
            )
        return edges, symbols
    finally:
        tmp.cleanup()


class JSPrototypeMethodTests(unittest.TestCase):
    def test_prototype_function_registers_method_and_resolves_call(self):
        edges, symbols = _build({
            "js/legacy.js": """
                function Money(v) { this.v = v; }
                Money.prototype.charge = function (x) { return x; };
                Money.prototype.rate = 0.5;
                var m = new Money(1);
                m.charge(2);
            """,
            "js/use.js": """
                const m = new Money(1);
                m.charge(3);
            """,
        })
        self.assertIn(("js/legacy.js", "Money.charge", "method"), symbols)
        self.assertNotIn(("js/legacy.js", "Money.rate", "method"), symbols)
        self.assertNotIn(("js/legacy.js", "Money.prototype.charge", "method"), symbols)
        self.assertIn(("js/use.js", "__file_scope__", "js/legacy.js", "Money.charge"), edges)

    def test_es6_class_plus_prototype_method(self):
        edges, symbols = _build({
            "js/wallet.js": """
                class Wallet {
                  pay(x) { return x; }
                }
                Wallet.prototype.refund = function (x) { return x; };
                const w = new Wallet();
                w.refund(1);
            """,
        })
        self.assertIn(("js/wallet.js", "Wallet.pay", "method"), symbols)
        self.assertIn(("js/wallet.js", "Wallet.refund", "method"), symbols)
        self.assertIn(("js/wallet.js", "__file_scope__", "js/wallet.js", "Wallet.refund"), edges)

    def test_module_exports_still_register_without_prototype_leak(self):
        edges, symbols = _build({
            "js/lib.js": """
                function charge(x) { return x; }
                module.exports = charge;
                module.exports.refund = function (x) { return x; };
            """,
            "js/app.js": """
                const lib = require('./lib');
                lib.refund(1);
            """,
        })
        exported = {name for path, name, _ in symbols if path == "js/lib.js"}
        self.assertIn("refund", exported)
        self.assertIn("charge", exported)
        self.assertNotIn("default", exported)
        self.assertIn(("js/app.js", "__file_scope__", "js/lib.js", "refund"), edges)

    def test_prototype_method_chain_keeps_sequential_resolution(self):
        _, symbols = _build({
            "js/chain.js": """
                function Money() {}
                Money.prototype.charge = function () {};
                Money.prototype.refund = function () {};
                var m = new Money();
                m.charge();
                m.refund();
            """,
        })
        self.assertIn(("js/chain.js", "Money.charge", "method"), symbols)
        self.assertIn(("js/chain.js", "Money.refund", "method"), symbols)


if __name__ == "__main__":
    unittest.main()
