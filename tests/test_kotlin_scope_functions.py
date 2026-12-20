"""Regression tests for Kotlin scope function receiver resolution.

``with(x) { ... }``, ``x.apply { ... }``, ``x.also { it... }``, ``x.run { ... }``
and ``x.let { it... }`` resolve calls inside the lambda against the receiver
type, and stdlib scope function names never produce bogus ``Type.apply`` /
``Type.also`` / ``Type.run`` pending calls.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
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
            pending = {
                (r[0], r[1])
                for r in conn.execute(
                    "SELECT caller, called FROM pending_calls"
                ).fetchall()
            }
            symbols = {
                (r[0], r[1], r[2])
                for r in conn.execute(
                    """
                    SELECT f.path, s.short_name, s.type
                    FROM symbols s JOIN files f ON f.id = s.file_id
                    """
                ).fetchall()
            }
        edges = {(r[0], r[1], r[2], r[3]) for r in rows}
        return edges, pending, symbols
    finally:
        tmp.cleanup()


WALLET_PREFIX = """
package app

class Wallet {
    fun pay() {}
}
"""


class KotlinScopeFunctionTests(unittest.TestCase):
    def test_with_resolves_unqualified_call_to_receiver(self):
        edges, _pending, _symbols = _build_edges({
            "kotlin/A.kt": WALLET_PREFIX + """
fun run() {
    val w = Wallet()
    with(w) { pay() }
}
""",
        })
        self.assertIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "with"), edges)
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.with"), edges)

    def test_also_binds_it_and_skips_stdlib_name(self):
        edges, pending, _symbols = _build_edges({
            "kotlin/A.kt": WALLET_PREFIX + """
fun run() {
    val w = Wallet()
    w.also { it.pay() }
}
""",
        })
        self.assertIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.also"), edges)
        called = {called for _caller, called in pending}
        self.assertNotIn("Wallet.also", called)
        self.assertNotIn("Wallet.also", {called.rsplit("::", 1)[-1] for called in called})

    def test_apply_and_run_resolve_receiver_and_skip_stdlib_names(self):
        edges, pending, _symbols = _build_edges({
            "kotlin/A.kt": WALLET_PREFIX + """
fun run() {
    val w = Wallet()
    w.apply { pay() }
    w.run { pay() }
}
""",
        })
        self.assertIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.apply"), edges)
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.run"), edges)
        called = {called for _caller, called in pending}
        self.assertNotIn("Wallet.apply", called)
        self.assertNotIn("Wallet.run", called)

    def test_let_binds_it_to_receiver(self):
        edges, _pending, _symbols = _build_edges({
            "kotlin/A.kt": WALLET_PREFIX + """
fun run() {
    val w = Wallet()
    w.let { it.pay() }
}
""",
        })
        self.assertIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.let"), edges)

    def test_unknown_receiver_produces_no_edges(self):
        edges, pending, symbols = _build_edges({
            "kotlin/A.kt": WALLET_PREFIX + """
fun run(unknown: Any) {
    with(unknown) { pay() }
}
""",
        })
        self.assertNotIn(("kotlin/A.kt", "run", "kotlin/A.kt", "Wallet.pay"), edges)
        self.assertIn(("kotlin/A.kt", "run", "function"), symbols)
        called = {called for _caller, called in pending}
        self.assertFalse(any("pay" in called_name for called_name in called))
        self.assertNotIn("with", called)
        self.assertNotIn("Wallet.with", called)


if __name__ == "__main__":
    unittest.main()
