"""Regression tests for TypeScript factory return-type chains.

- ``import { make } from './a'; const w = make(); w.pay();`` resolves via the
  stored return annotation of ``make`` (cross-file ``__chain__`` marker).
- In-file ``const f = new Factory(); const w = f.make(); w.pay();`` resolves
  the member call's declared return type.
- Missing return annotation or conflicting factory return types do not guess.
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


class TSFactoryReturnChainTests(unittest.TestCase):
    def test_cross_file_imported_factory_return_type(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay(): number { return 1; } }\n"
                "export function make(): Wallet { return new Wallet(); }\n"
            ),
            "ts/b.ts": (
                "import { make } from './a';\nconst w = make();\nw.pay();\n"
            ),
        })
        self.assertIn(("ts/b.ts", "__file_scope__", "ts/a.ts", "Wallet.pay"), edges)
        self.assertIn(("ts/b.ts", "__file_scope__", "ts/a.ts", "make"), edges)

    def test_arrow_factory_and_namespace_import(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "export const mk = (): Wallet => new Wallet();\n"
            ),
            "ts/b.ts": (
                "import { mk } from './a';\nconst w = mk();\nw.pay();\n"
            ),
            "ts/c.ts": (
                "import * as ns from './a';\nconst w = ns.mk();\nw.pay();\n"
            ),
        })
        self.assertIn(("ts/b.ts", "__file_scope__", "ts/a.ts", "Wallet.pay"), edges)
        self.assertIn(("ts/c.ts", "__file_scope__", "ts/a.ts", "Wallet.pay"), edges)

    def test_in_file_method_return_chain(self):
        edges = _build_edges({
            "ts/c.ts": (
                "export class Factory { make(): Wallet { return new Wallet(); } }\n"
                "export class Wallet { pay() {} }\n"
                "const f = new Factory();\nconst w = f.make();\nw.pay();\n"
            ),
        })
        self.assertIn(("ts/c.ts", "__file_scope__", "ts/c.ts", "Wallet.pay"), edges)

    def test_missing_return_annotation_does_not_guess(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "export function make() { return new Wallet(); }\n"
            ),
            "ts/b.ts": (
                "import { make } from './a';\nconst w = make();\nw.pay();\n"
            ),
        })
        self.assertNotIn(("ts/b.ts", "__file_scope__", "ts/a.ts", "Wallet.pay"), edges)

    def test_conflicting_return_types_do_not_guess(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\nexport function make(): Wallet { return new Wallet(); }\n"
            ),
            "ts/b.ts": (
                "export class Receipt { pay() {} }\nexport function make(): Receipt { return new Receipt(); }\n"
            ),
            "ts/c.ts": (
                "import { make } from './x';\nconst w = make();\nw.pay();\n"
            ),
        })
        self.assertFalse([e for e in edges if e[0] == "ts/c.ts"])


if __name__ == "__main__":
    unittest.main()
