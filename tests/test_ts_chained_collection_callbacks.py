"""Regression tests for TypeScript chained collection callbacks.

``hs.filter(...).forEach(h => ...)`` keeps the element type through
``filter``/``slice``/...; ``hs.map(h => h.wallet).forEach(w => ...)``
propagates the arrow body's resolved type to the mapped collection.
Unknown receivers/chains do not guess.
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
    "class Wallet { pay() {} }\n"
    "class Other { pay() {} }\n"
    "class Holder { wallet: Wallet = new Wallet(); }\n"
)


class TSChainedCollectionCallbackTests(unittest.TestCase):
    def test_map_arrow_body_type_flows_to_for_each(self):
        pending = _pending(
            _HEADER
            + "export function go(hs: Holder[]) {\n"
              "  hs.map(h => h.wallet).forEach(w => w.pay());\n"
              "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)

    def test_map_arrow_body_type_sqlite_edge(self):
        edges = _build_edges({
            "ts/a.ts": _HEADER
            + "export function go(hs: Holder[]) {\n"
              "  hs.map(h => h.wallet).forEach(w => w.pay());\n"
              "}\n",
        })
        self.assertIn(("ts/a.ts", "go", "ts/a.ts", "Wallet.pay"), edges)

    def test_filter_keeps_element_type(self):
        edges = _build_edges({
            "ts/a.ts": _HEADER
            + "export function go(ws: Wallet[]) {\n"
              "  ws.filter(w => w !== null).map(w => w.pay());\n"
              "}\n",
        })
        self.assertIn(("ts/a.ts", "go", "ts/a.ts", "Wallet.pay"), edges)

    def test_filter_then_map_body_type(self):
        pending = _pending(
            _HEADER
            + "export function go(hs: Holder[]) {\n"
              "  hs.filter(h => h !== null).map(h => h.wallet).forEach(w => w.pay());\n"
              "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_unknown_collection_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "export function go(xs) {\n"
              "  xs.map(x => x).forEach(w => w.pay());\n"
              "}\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
