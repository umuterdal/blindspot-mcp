"""Regression tests for PHP cross-file return-type call chains.

``$w = Factory::make(); $w->pay()`` where ``Factory::make(): Wallet`` lives in
another file resolves through the builder's stored-signature return-type
chain to ``Wallet.pay``. Unknown factories must not produce an edge.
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


class PHPCrossFileChainTests(unittest.TestCase):
    def test_cross_file_factory_return_chain(self):
        edges = _build_edges({
            "php/Wallet.php": "<?php\nclass Wallet { public function pay() {} }\n",
            "php/Factory.php": (
                "<?php\nclass Factory { public static function make(): Wallet"
                " { return new Wallet(); } }\n"
            ),
            "php/App.php": (
                "<?php\nclass App { public function go() {"
                " $w = Factory::make(); $w->pay(); } }\n"
            ),
        })
        self.assertIn(
            ("php/App.php", "App.go", "php/Wallet.php", "Wallet.pay"), edges
        )
        self.assertIn(
            ("php/App.php", "App.go", "php/Factory.php", "Factory.make"), edges
        )

    def test_unknown_factory_does_not_guess(self):
        edges = _build_edges({
            "php/App.php": (
                "<?php\nclass App { public function go() {"
                " $w = Unknown::make(); $w->pay(); } }\n"
            ),
        })
        self.assertNotIn(
            ("php/App.php", "App.go", "php/App.php", "Wallet.pay"), edges
        )


if __name__ == "__main__":
    unittest.main()
