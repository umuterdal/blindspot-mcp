"""Regression tests for TypeScript prototype / static method indexing.

- ``Wallet.prototype.refund = function (x: number) {}`` and arrow variants
  register ``Wallet.refund`` as a method symbol so ``new Wallet().refund()`` /
  ``w.refund()`` resolve to it.
- Static assignments ``Wallet.refund = function () {}`` are registered too.
- Non-function RHS (``Wallet.prototype.rate = 0.5``) and ``constructor``
  assignments are not methods.
- Cross-file slots (``use.js`` / ``use.ts``) resolve to ``Wallet.refund``.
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


class TSPrototypeMethodTests(unittest.TestCase):
    def test_ts_prototype_function_registers_method_and_resolves_call(self):
        edges, symbols = _build({
            "ts/a.ts": """
                export class Wallet {
                  pay(x: number) { return x; }
                }
                Wallet.prototype.refund = function (x: number) { return x; };
                const w = new Wallet();
                w.refund(1);
            """,
        })
        self.assertIn(("ts/a.ts", "Wallet.pay", "method"), symbols)
        self.assertIn(("ts/a.ts", "Wallet.refund", "method"), symbols)
        self.assertIn(("ts/a.ts", "__file_scope__", "ts/a.ts", "Wallet.refund"), edges)

    def test_ts_prototype_arrow_registers_method(self):
        edges, symbols = _build({
            "ts/a.ts": """
                class Wallet {
                  pay(x: number) { return x; }
                }
                Wallet.prototype.topUp = (x: number): number => x;
                const w = new Wallet();
                w.topUp(5);
            """,
        })
        self.assertIn(("ts/a.ts", "Wallet.topUp", "method"), symbols)
        self.assertIn(("ts/a.ts", "__file_scope__", "ts/a.ts", "Wallet.topUp"), edges)

    def test_ts_static_function_assignment_registers_method(self):
        edges, symbols = _build({
            "ts/a.ts": """
                class Wallet {
                  pay(x: number) { return x; }
                }
                Wallet.refund = function (x: number) { return x; };
                Wallet.refund(1);
            """,
        })
        self.assertIn(("ts/a.ts", "Wallet.refund", "method"), symbols)
        self.assertIn(("ts/a.ts", "__file_scope__", "ts/a.ts", "Wallet.refund"), edges)

    def test_ts_non_function_rhs_and_constructor_are_not_methods(self):
        _, symbols = _build({
            "ts/a.ts": """
                class Wallet {
                  pay(x: number) { return x; }
                }
                Wallet.prototype.rate = 0.5;
                Wallet.prototype.constructor = function () {};
            """,
        })
        short_names = {name for path, name, _ in symbols if path == "ts/a.ts"}
        self.assertNotIn("Wallet.rate", short_names)
        self.assertNotIn("Wallet.prototype.rate", short_names)
        self.assertNotIn("Wallet.constructor", short_names)

    def test_ts_prototype_resolves_cross_file_js_and_ts_callers(self):
        edges, _ = _build({
            "ts/a.ts": """
                export class Wallet {
                  pay(x: number) { return x; }
                }
                Wallet.prototype.refund = function (x: number) { return x; };
                Wallet.prototype.m = (x: number): number => x;
                export const x = new Wallet();
                x.refund(1);
            """,
            "use.js": """
                const w = new Wallet();
                w.refund(1);
            """,
            "use.ts": """
                import { Wallet } from './ts/a';
                const w = new Wallet();
                w.refund(2);
                w.m(2);
            """,
        })
        self.assertIn(("use.js", "__file_scope__", "ts/a.ts", "Wallet.refund"), edges)
        self.assertIn(("use.ts", "__file_scope__", "ts/a.ts", "Wallet.refund"), edges)
        self.assertIn(("use.ts", "__file_scope__", "ts/a.ts", "Wallet.m"), edges)
        self.assertIn(("ts/a.ts", "__file_scope__", "ts/a.ts", "Wallet.refund"), edges)


if __name__ == "__main__":
    unittest.main()
