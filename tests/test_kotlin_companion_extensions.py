"""Regression tests for Kotlin companion extension functions.

``fun Wallet.Companion.make(): Wallet`` is declared as a companion extension;
``Wallet.make().pay()`` resolves ``Wallet.pay`` (and the local binding
``val w = Wallet.make(); w.pay()`` too). Plain receiver extensions and
companion-member functions keep working; unknown companions must not guess.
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
fun Wallet.Companion.make(): Wallet = Wallet()
"""


class KotlinCompanionExtensionTests(unittest.TestCase):
    def test_companion_extension_chain(self):
        edges = _build({
            "kotlin/a.kt": _BASE + """
class App {
    fun go() { Wallet.make().pay() }
}
""",
        })
        self.assertIn(("App.go", "Wallet.pay"), edges)

    def test_companion_extension_local_binding(self):
        edges = _build({
            "kotlin/a.kt": _BASE + """
class App {
    fun go() {
        val w = Wallet.make()
        w.pay()
    }
}
""",
        })
        self.assertIn(("App.go", "Wallet.pay"), edges)

    def test_plain_extension_still_works(self):
        edges = _build({
            "kotlin/a.kt": """
package app

class Wallet {
    fun pay() {}
}
fun Wallet.ext(): Wallet = this
class App {
    fun go(w: Wallet) { w.ext().pay() }
}
""",
        })
        self.assertIn(("App.go", "Wallet.pay"), edges)

    def test_unknown_companion_extension_does_not_guess(self):
        edges = _build({
            "kotlin/a.kt": """package app

class Wallet {
    fun pay() {}
}
class App {
    fun go() { Missing.make().pay() }
}
""",
        })
        self.assertNotIn(("App.go", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
