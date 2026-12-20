"""Regression tests for cross-file Python attribute and return-annotation typing.

``h.wallet.pay()`` where ``Holder`` lives in another module with an
annotated class/instance attribute, and ``w = h.get(); w.pay()`` /
``h.get().pay()`` where ``Holder.get`` returns ``Wallet`` in another module.
Unknown attributes/methods must not guess.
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


_WALLET = "class Wallet:\n    def pay(self): pass\n"


class PythonCrossFileAttributeTests(unittest.TestCase):
    def test_class_annotated_attribute_cross_file(self):
        edges = _build_edges({
            "pkg/__init__.py": "",
            "pkg/wallet.py": _WALLET,
            "pkg/holder.py": (
                "from pkg.wallet import Wallet\n"
                "class Holder:\n"
                "    wallet: Wallet\n"
            ),
            "pkg/app.py": (
                "from pkg.holder import Holder\n"
                "def go(h: Holder):\n"
                "    h.wallet.pay()\n"
            ),
        })
        self.assertIn(
            ("pkg/app.py", "go", "pkg/wallet.py", "Wallet.pay"), edges
        )

    def test_init_annotated_attribute_cross_file(self):
        edges = _build_edges({
            "pkg/__init__.py": "",
            "pkg/wallet.py": _WALLET,
            "pkg/holder.py": (
                "from pkg.wallet import Wallet\n"
                "class Holder:\n"
                "    def __init__(self):\n"
                "        self.wallet: Wallet = Wallet()\n"
            ),
            "pkg/app.py": (
                "from pkg.holder import Holder\n"
                "def go(h: Holder):\n"
                "    h.wallet.pay()\n"
            ),
        })
        self.assertIn(
            ("pkg/app.py", "go", "pkg/wallet.py", "Wallet.pay"), edges
        )

    def test_return_annotation_method_chain_cross_file(self):
        edges = _build_edges({
            "pkg/__init__.py": "",
            "pkg/wallet.py": _WALLET,
            "pkg/holder.py": (
                "from pkg.wallet import Wallet\n"
                "class Holder:\n"
                "    def __init__(self):\n"
                "        self.wallet = Wallet()\n"
                "    def get(self) -> Wallet:\n"
                "        return self.wallet\n"
            ),
            "pkg/app.py": (
                "from pkg.holder import Holder\n"
                "def go(h: Holder):\n"
                "    w = h.get()\n"
                "    w.pay()\n"
                "    h.get().pay()\n"
            ),
        })
        self.assertIn(
            ("pkg/app.py", "go", "pkg/wallet.py", "Wallet.pay"), edges
        )

    def test_property_getter_attribute_cross_file(self):
        edges = _build_edges({
            "pkg/__init__.py": "",
            "pkg/wallet.py": _WALLET,
            "pkg/holder.py": (
                "from pkg.wallet import Wallet\n"
                "class Holder:\n"
                "    def __init__(self):\n"
                "        self._wallet = Wallet()\n"
                "    @property\n"
                "    def wallet(self) -> Wallet:\n"
                "        return self._wallet\n"
            ),
            "pkg/app.py": (
                "from pkg.holder import Holder\n"
                "def go(h: Holder):\n"
                "    h.wallet.pay()\n"
                "    w = h.wallet\n"
                "    w.pay()\n"
            ),
        })
        self.assertIn(
            ("pkg/app.py", "go", "pkg/wallet.py", "Wallet.pay"), edges
        )

    def test_property_getter_same_file(self):
        edges = _build_edges({
            "app.py": (
                "class Wallet:\n"
                "    def pay(self): pass\n"
                "class Holder:\n"
                "    @property\n"
                "    def wallet(self) -> Wallet:\n"
                "        return Wallet()\n"
                "def go(h: Holder):\n"
                "    h.wallet.pay()\n"
            ),
        })
        self.assertIn(("app.py", "go", "app.py", "Wallet.pay"), edges)

    def test_property_without_annotation_does_not_guess(self):
        edges = _build_edges({
            "app.py": (
                "class Wallet:\n"
                "    def pay(self): pass\n"
                "class Holder:\n"
                "    @property\n"
                "    def wallet(self):\n"
                "        return None\n"
                "def go(h: Holder):\n"
                "    h.wallet.pay()\n"
            ),
        })
        called = {row[3] for row in edges}
        self.assertNotIn("Wallet.pay", called)

    def test_unknown_attribute_and_method_do_not_guess(self):
        edges = _build_edges({
            "pkg/__init__.py": "",
            "pkg/wallet.py": _WALLET,
            "pkg/holder.py": (
                "class Holder:\n"
                "    def get(self):\n"
                "        return None\n"
            ),
            "pkg/app.py": (
                "from pkg.holder import Holder\n"
                "def go(h: Holder):\n"
                "    w = h.get()\n"
                "    w.pay()\n"
                "    h.other.pay()\n"
            ),
        })
        called = {row[3] for row in edges}
        self.assertNotIn("Wallet.pay", called)
        self.assertNotIn("other.pay", called)


if __name__ == "__main__":
    unittest.main()
