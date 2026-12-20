"""Regression tests for Kotlin extension / call return-type receiver chains.

``fun Wallet.ext(): Wallet`` with ``w.ext().pay()`` resolves the extension
``ext`` and ``Wallet.pay``; ``get().pay()`` / ``val w = get(); w.pay()`` resolve via a
declared return type. Unknown or conflicting return types do not guess.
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
                tuple(r)
                for r in conn.execute(
                    """
                    SELECT sc.path, s_caller.short_name, cl.path, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    JOIN files sc ON sc.id = s_caller.file_id
                    JOIN files cl ON cl.id = s_called.file_id
                    """
                ).fetchall()
            }
            pending = {
                (r[0], r[1])
                for r in conn.execute("SELECT caller, called FROM pending_calls")
            }
        return edges, pending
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


class KotlinExtensionReturnChainTests(unittest.TestCase):
    def test_extension_return_chain_resolves(self):
        edges, _ = _build({
            "kotlin/K.kt": _BASE + """
fun Wallet.ext(): Wallet {
    return this
}
class App {
    fun go(w: Wallet) { w.ext().pay() }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "ext"), edges)
        self.assertIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Other.pay"), edges)

    def test_extension_local_binding(self):
        edges, _ = _build({
            "kotlin/K.kt": _BASE + """
fun Wallet.ext(): Wallet {
    return this
}
class App {
    fun go(w: Wallet) {
        val x = w.ext()
        x.pay()
    }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Other.pay"), edges)

    def test_class_method_return_chain(self):
        edges, _ = _build({
            "kotlin/K.kt": _BASE + """
class App {
    fun get(): Wallet { return Wallet() }
    fun go() { get().pay() }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Other.pay"), edges)

    def test_top_level_function_return_local(self):
        edges, _ = _build({
            "kotlin/K.kt": _BASE + """
fun make(): Wallet { return Wallet() }
class App {
    fun go() {
        val w = make()
        w.pay()
    }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)

    def test_unknown_return_type_does_not_guess(self):
        edges, pending = _build({
            "kotlin/K.kt": _BASE + """
class App {
    fun go(u: Unknown) { u.ext().pay() }
}
""",
        })
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Other.pay"), edges)

    def test_conflicting_return_types_do_not_guess(self):
        edges, _ = _build({
            "kotlin/K.kt": _BASE + """
class A { fun make(): Wallet { return Wallet() } }
class B { fun make(): Other { return Other() } }
class App {
    fun go() { make().pay() }
}
""",
        })
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
