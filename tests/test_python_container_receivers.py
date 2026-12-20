"""Regression tests for Python receiver-type inference through with/for/subscript."""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _parse(content, path="x.py"):
    from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

    return PythonParsingStrategy().parse_file(path, content)


def _pending(info):
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(info, "pending_calls", None) or [])
    }


def _build_edges(files):
    """Build an index for ``files`` and return (symbols, edges)."""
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
            symbols = {
                row[0]
                for row in conn.execute("SELECT symbol_id FROM symbols")
            }
            edges = {
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                )
            }
        return symbols, edges
    finally:
        tmp.cleanup()


class PythonWithReceiverTests(unittest.TestCase):
    def test_with_call_binds_target_type(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "def run():\n"
            "    with Money() as m:\n"
            "        m.charge()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("run", "Money.charge"), _pending(info))

    def test_with_multiple_items_bind_each_target(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "class Wallet:\n"
            "    def spend(self): pass\n"
            "def run():\n"
            "    with Money() as m, Wallet() as w:\n"
            "        m.charge()\n"
            "        w.spend()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("run", "Money.charge"), pending)
        self.assertIn(("run", "Wallet.spend"), pending)

    def test_with_cross_file_imported_class(self):
        _symbols, edges = _build_edges({
            "py/a.py": (
                "class Money:\n"
                "    def charge(self): pass\n"
            ),
            "py/with_.py": (
                "from a import Money\n"
                "def run():\n"
                "    with Money() as m:\n"
                "        m.charge()\n"
            ),
        })
        self.assertIn(("py/with_.py::run", "py/a.py::Money.charge"), edges)

    def test_with_context_manager_enter_return_type(self):
        content = (
            "class Wallet:\n"
            "    def pay(self): pass\n"
            "class Box:\n"
            "    def __enter__(self) -> Wallet:\n"
            "        return Wallet()\n"
            "    def __exit__(self, *a):\n"
            "        return False\n"
            "def run():\n"
            "    with Box() as w:\n"
            "        w.pay()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("run", "Wallet.pay"), _pending(info))

    def test_with_context_manager_untyped_enter_keeps_manager_type(self):
        content = (
            "class Wallet:\n"
            "    def pay(self): pass\n"
            "class Box:\n"
            "    def __enter__(self):\n"
            "        return self\n"
            "    def __exit__(self, *a):\n"
            "        return False\n"
            "def run():\n"
            "    with Box() as b:\n"
            "        b.pay()\n"
        )
        _symbols, info = _parse(content)
        self.assertNotIn(("run", "Wallet.pay"), _pending(info))
        self.assertIn(("run", "Box.pay"), _pending(info))


class PythonForReceiverTests(unittest.TestCase):
    def test_for_over_list_annotation(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "def run(items: list[Money]):\n"
            "    for m in items:\n"
            "        m.charge()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("run", "Money.charge"), _pending(info))

    def test_for_over_typing_wrappers(self):
        content = (
            "from typing import Iterable, List, Sequence\n"
            "class Money:\n"
            "    def charge(self): pass\n"
            "def a(items: List[Money]):\n"
            "    for m in items:\n"
            "        m.charge()\n"
            "def b(items: Sequence[Money]):\n"
            "    for m in items:\n"
            "        m.charge()\n"
            "def c(items: Iterable[Money]):\n"
            "    for m in items:\n"
            "        m.charge()\n"
            "def d(items: tuple[Money, ...]):\n"
            "    for m in items:\n"
            "        m.charge()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        for fn in ("a", "b", "c", "d"):
            self.assertIn((fn, "Money.charge"), pending)

    def test_for_over_dict_values_and_items(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "def values_loop(d: dict[str, Money]):\n"
            "    for v in d.values():\n"
            "        v.charge()\n"
            "def items_loop(d: dict[str, Money]):\n"
            "    for k, v in d.items():\n"
            "        v.charge()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("values_loop", "Money.charge"), pending)
        self.assertIn(("items_loop", "Money.charge"), pending)

    def test_for_over_varargs_and_literal_and_wrapper(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "def star(*args: Money):\n"
            "    for m in args:\n"
            "        m.charge()\n"
            "def lit():\n"
            "    for m in [Money()]:\n"
            "        m.charge()\n"
            "def wrapped(items: list[Money]):\n"
            "    for m in reversed(items):\n"
            "        m.charge()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        for fn in ("star", "lit", "wrapped"):
            self.assertIn((fn, "Money.charge"), pending)

    def test_for_cross_file_imported_class(self):
        _symbols, edges = _build_edges({
            "py/a.py": (
                "class Money:\n"
                "    def charge(self): pass\n"
            ),
            "py/for_.py": (
                "from a import Money\n"
                "def run(items: list[Money]):\n"
                "    for m in items:\n"
                "        m.charge()\n"
            ),
        })
        self.assertIn(("py/for_.py::run", "py/a.py::Money.charge"), edges)

    def test_for_unknown_or_mixed_iterables_do_not_infer(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "class Wallet:\n"
            "    def charge(self): pass\n"
            "def bare(items: list):\n"
            "    for m in items:\n"
            "        m.charge()\n"
            "def untyped(items):\n"
            "    for m in items:\n"
            "        m.charge()\n"
            "def mixed():\n"
            "    for m in [Money(), Wallet()]:\n"
            "        m.charge()\n"
            "def zipped(a: list[Money], b: list[Money]):\n"
            "    for m in zip(a, b):\n"
            "        m.charge()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertNotIn(("bare", "Money.charge"), pending)
        self.assertNotIn(("untyped", "Money.charge"), pending)
        self.assertNotIn(("mixed", "Money.charge"), pending)
        self.assertNotIn(("zipped", "Money.charge"), pending)


class PythonSubscriptReceiverTests(unittest.TestCase):
    def test_list_subscript_assign_infers_element_type(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "def run(items: list[Money]):\n"
            "    m = items[0]\n"
            "    m.charge()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("run", "Money.charge"), _pending(info))

    def test_dict_subscript_assign_infers_value_type(self):
        content = (
            "class Money:\n"
            "    def charge(self): pass\n"
            "def run(mapping: dict[str, Money]):\n"
            "    m = mapping['k']\n"
            "    m.charge()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("run", "Money.charge"), _pending(info))

    def test_subscript_cross_file_imported_class(self):
        _symbols, edges = _build_edges({
            "py/a.py": (
                "class Money:\n"
                "    def charge(self): pass\n"
            ),
            "py/idx.py": (
                "from a import Money\n"
                "def run(items: list[Money]):\n"
                "    m = items[0]\n"
                "    m.charge()\n"
            ),
        })
        self.assertIn(("py/idx.py::run", "py/a.py::Money.charge"), edges)


if __name__ == "__main__":
    unittest.main()
