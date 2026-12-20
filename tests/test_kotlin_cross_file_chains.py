"""Regression tests for Kotlin cross-file return-type call chains.

Top-level ``fun make(): Wallet`` in another file with ``make().pay()`` and
``val w = make(); w.pay()`` resolves through the builder's stored-signature
chain to ``Wallet.pay``. Unknown callees must not produce an edge.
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


class KotlinCrossFileChainTests(unittest.TestCase):
    def test_cross_file_call_and_local_chain(self):
        edges = _build_edges({
            "kotlin/Wallet.kt": "package app\nclass Wallet {\n    fun pay() {}\n}\n",
            "kotlin/Factory.kt": "package app\nfun make(): Wallet {\n    return Wallet()\n}\n",
            "kotlin/App.kt": (
                "package app\n"
                "fun go() {\n"
                "    make().pay()\n"
                "    val w = make()\n"
                "    w.pay()\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("kotlin/App.kt", "go", "kotlin/Wallet.kt", "Wallet.pay"), edges
        )

    def test_unknown_cross_file_callee_does_not_guess(self):
        edges = _build_edges({
            "kotlin/App.kt": (
                "package app\n"
                "fun go() {\n"
                "    missing().pay()\n"
                "    val w = missing()\n"
                "    w.pay()\n"
                "}\n"
            ),
        })
        self.assertNotIn(
            ("kotlin/App.kt", "go", "kotlin/App.kt", "Wallet.pay"), edges
        )


if __name__ == "__main__":
    unittest.main()
