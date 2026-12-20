"""Regression tests for Python walrus and comprehension receiver typing.

- ``if (m := Money()): m.charge()`` types ``m`` from the walrus value.
- ``[m.charge() for m in items]`` / generator / set / dict comprehensions
  bind the loop target to the iterable's element type, including
  ``items: list[Money]`` and ``mapping.items()``.
- Comprehensions over unknown iterables do not guess.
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


MONEY = "class Money:\n    def charge(self): pass\n"


class PythonComprehensionReceiverTests(unittest.TestCase):
    def test_walrus_receiver_typing(self):
        edges = _build_edges({
            "py/a.py": MONEY,
            "py/w.py": (
                "from a import Money\ndef run():\n"
                "    if (m := Money()):\n        m.charge()\n"
            ),
        })
        self.assertIn(("py/w.py", "run", "py/a.py", "Money.charge"), edges)

    def test_list_comprehension_element_type(self):
        edges = _build_edges({
            "py/a.py": MONEY,
            "py/l.py": (
                "from a import Money\ndef run(items: list[Money]):\n"
                "    return [m.charge() for m in items]\n"
            ),
        })
        self.assertIn(("py/l.py", "run", "py/a.py", "Money.charge"), edges)

    def test_generator_and_dict_comprehension(self):
        edges = _build_edges({
            "py/a.py": MONEY,
            "py/g.py": (
                "from a import Money\ndef run(items: list[Money]):\n"
                "    return sum(1 for m in items if m.charge())\n"
            ),
            "py/d.py": (
                "from a import Money\ndef run(items: list[Money]):\n"
                "    return {m.charge(): m for m in items}\n"
            ),
        })
        self.assertIn(("py/g.py", "run", "py/a.py", "Money.charge"), edges)
        self.assertIn(("py/d.py", "run", "py/a.py", "Money.charge"), edges)

    def test_dict_items_comprehension_value(self):
        edges = _build_edges({
            "py/a.py": MONEY,
            "py/i.py": (
                "from a import Money\ndef run(mapping: dict[str, Money]):\n"
                "    return [v.charge() for k, v in mapping.items()]\n"
            ),
        })
        self.assertIn(("py/i.py", "run", "py/a.py", "Money.charge"), edges)

    def test_unknown_iterable_does_not_guess(self):
        edges = _build_edges({
            "py/a.py": MONEY,
            "py/u.py": (
                "from a import Money\ndef run(items):\n"
                "    return [m.charge() for m in items]\n"
            ),
        })
        self.assertNotIn(("py/u.py", "run", "py/a.py", "Money.charge"), edges)


if __name__ == "__main__":
    unittest.main()
