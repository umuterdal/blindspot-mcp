"""Regression tests for Kotlin collection receiver typing.

`items: List<Wallet>` yields `Wallet` for `items[0]`, `for (w in items)` and
`items.forEach { it.pay() }`; class properties with a generic collection type
work the same way while unrelated classes with the same method name are not
targeted.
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


PAYABLE = """package app

class Wallet {
    fun pay() {}
}
class Other {
    fun pay() {}
}
"""


class KotlinCollectionReceiverTests(unittest.TestCase):
    def test_list_parameter_index_and_for_loop(self):
        edges, _ = _build({
            "kotlin/K.kt": PAYABLE + """
fun run(items: List<Wallet>) {
    val w = items[0]
    w.pay()
    for (x in items) { x.pay() }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Other.pay"), edges)

    def test_map_parameter_value_type(self):
        edges, _ = _build({
            "kotlin/K.kt": PAYABLE + """
fun run(map: Map<String, Wallet>) {
    val w = map["a"]
    w.pay()
}
""",
        })
        self.assertIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Other.pay"), edges)

    def test_class_property_collection(self):
        edges, _ = _build({
            "kotlin/K.kt": PAYABLE + """
class App {
    val wallets: List<Wallet> = emptyList()
    fun go() { wallets[0].pay() }
    fun go2() { val w = wallets[0]; w.pay() }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "App.go", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertIn(("kotlin/K.kt", "App.go2", "kotlin/K.kt", "Wallet.pay"), edges)

    def test_for_each_lambda_binds_it_to_element_type(self):
        edges, pending = _build({
            "kotlin/K.kt": PAYABLE + """
fun run(items: List<Wallet>) {
    items.forEach { it.pay() }
}
""",
        })
        self.assertIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt::run", "List.forEach"), pending)

    def test_unknown_collection_does_not_guess(self):
        edges, _ = _build({
            "kotlin/K.kt": PAYABLE + """
fun run(items: List) {
    val w = items[0]
    w.pay()
}
""",
        })
        self.assertNotIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Other.pay"), edges)

    def test_stdlib_accessor_chains_resolve_without_list_pending(self):
        edges, pending = _build({
            "kotlin/K.kt": PAYABLE + """
fun run(list: List<Wallet>) {
    list.first().pay()
    list.get(0).pay()
    list.last().pay()
    val w = list.first()
    w.pay()
}
fun runMap(map: Map<String, Wallet>) {
    map.get("a")?.pay()
}
""",
        })
        self.assertIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertIn(("kotlin/K.kt", "runMap", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt::run", "List.first"), pending)
        self.assertNotIn(("kotlin/K.kt::run", "List.get"), pending)
        self.assertNotIn(("kotlin/K.kt::run", "List.last"), pending)
        self.assertNotIn(("kotlin/K.kt::runMap", "Map.get"), pending)

    def test_nested_generic_container_does_not_guess(self):
        edges, _ = _build({
            "kotlin/K.kt": PAYABLE + """
fun run(list: List<List<Wallet>>) {
    list.first().first().pay()
}
""",
        })
        self.assertNotIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Wallet.pay"), edges)
        self.assertNotIn(("kotlin/K.kt", "run", "kotlin/K.kt", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
