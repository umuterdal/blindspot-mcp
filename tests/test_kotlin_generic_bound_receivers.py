"""Regression tests for Kotlin generic type-parameter bound receivers.

``class Repo<T : Wallet> { fun go(w: T) { w.pay() } }`` and
``fun <T : Wallet> go(w: T) { w.pay() }`` resolve the receiver to the
declared bound (``Wallet.pay``). Unbounded parameters and unknown bounds
must not produce edges.
"""

import os
import sqlite3
import tempfile
import unittest


def _build(files):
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
            edges = {
                (r[0], r[1])
                for r in conn.execute(
                    """
                    SELECT s_caller.short_name, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    """
                ).fetchall()
            }
        return edges
    finally:
        tmp.cleanup()


_BASE = """package app

class Wallet {
    fun pay() {}
}
class Other {
    fun pay() {}
}
"""


class KotlinGenericBoundReceiverTests(unittest.TestCase):
    def test_class_type_parameter_bound(self):
        edges = _build({
            "kotlin/K.kt": _BASE + """
class Repo<T : Wallet> {
    fun go(w: T) {
        w.pay()
    }
}
""",
        })
        self.assertIn(("Repo.go", "Wallet.pay"), edges)
        self.assertNotIn(("Repo.go", "Other.pay"), edges)

    def test_function_type_parameter_bound(self):
        edges = _build({
            "kotlin/K.kt": _BASE + """
fun <T : Wallet> go(w: T) {
    w.pay()
}
""",
        })
        self.assertIn(("go", "Wallet.pay"), edges)

    def test_multiple_bounds_resolve_independently(self):
        edges = _build({
            "kotlin/K.kt": _BASE + """
class Repo<T : Wallet, U : Other> {
    fun go(a: T, b: U) {
        a.pay()
        b.pay()
    }
}
""",
        })
        self.assertIn(("Repo.go", "Wallet.pay"), edges)
        self.assertIn(("Repo.go", "Other.pay"), edges)

    def test_interface_bound_resolves_to_interface(self):
        edges = _build({
            "kotlin/K.kt": _BASE + """
interface Payer {
    fun pay()
}
class Repo<T : Payer> {
    fun go(w: T) {
        w.pay()
    }
}
""",
        })
        self.assertIn(("Repo.go", "Payer.pay"), edges)

    def test_unbounded_and_unknown_bounds_do_not_guess(self):
        edges = _build({
            "kotlin/K.kt": _BASE + """
class Repo<T> {
    fun go(w: T) {
        w.pay()
    }
}
class Repo2<T : Missing> {
    fun go(w: T) {
        w.pay()
    }
}
""",
        })
        self.assertNotIn(("Repo.go", "Wallet.pay"), edges)
        self.assertNotIn(("Repo.go", "Other.pay"), edges)
        self.assertNotIn(("Repo2.go", "Wallet.pay"), edges)
        self.assertNotIn(("Repo2.go", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
