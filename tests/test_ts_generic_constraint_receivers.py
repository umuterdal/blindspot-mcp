"""Regression tests for TypeScript generic type-parameter constraint typing.

``function go<T extends Wallet>(w: T) { w.pay() }`` and
``class Repo<T extends Wallet> { go(w: T) { w.pay() } }`` resolve the
receiver ``w`` to the constraint class ``Wallet``. Non-class constraints
(``object``, inline object shapes, ``keyof``) must not guess.
"""

import os
import sqlite3
import tempfile
import unittest

from tests.test_ts_object_param_receivers import _HEADER, _pending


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
                SELECT s_caller.short_name, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                """
            ).fetchall()
        return set(rows)
    finally:
        tmp.cleanup()


class TSGenericConstraintReceiverTests(unittest.TestCase):
    def test_function_level_constraint_resolves(self):
        pending = _pending(
            _HEADER
            + "function go<T extends Wallet>(w: T) { w.pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_class_level_constraint_resolves(self):
        pending = _pending(
            _HEADER
            + "class Repo<T extends Wallet> { go(w: T) { w.pay(); } }\n"
        )
        self.assertIn(("Repo.go", "Wallet.pay"), pending)

    def test_second_constrained_type_parameter_resolves(self):
        pending = _pending(
            _HEADER
            + "function go<T, U extends Wallet>(w: U) { w.pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_primitive_object_constraint_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "function go<T extends object>(w: T) { w.pay(); }\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)

    def test_inline_object_constraint_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "function go<T extends { pay(): void }>(w: T) { w.pay(); }\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)

    def test_keyof_constraint_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "function go<T extends keyof Wallet>(w: T) { w.pay(); }\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)

    def test_class_level_object_constraint_does_not_guess(self):
        pending = _pending(
            _HEADER
            + "class Repo<T extends object> { go(w: T) { w.pay(); } }\n"
        )
        self.assertNotIn(("Repo.go", "Wallet.pay"), pending)

    def test_constraint_cross_file_edges(self):
        edges = _build_edges({
            "ts/a.ts": (
                "export class Wallet { pay() {} }\n"
                "export function go<T extends Wallet>(w: T) { w.pay(); }\n"
                "export class Repo<T extends Wallet> { run(w: T) { w.pay(); } }\n"
            ),
        })
        self.assertIn(("go", "Wallet.pay"), edges)
        self.assertIn(("Repo.run", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
