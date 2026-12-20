"""Regression tests for PHP namespaced class disambiguation.

Two namespaces commonly define the same short class name
(``A\\Charge`` / ``B\\Charge``). A caller's ``use`` import (or its own
namespace) must select the right class instead of fanning out or
giving up on the bare short name.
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
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


class PHPNamespaceDisambiguationTests(unittest.TestCase):
    def test_use_alias_selects_the_right_namespace(self):
        edges = _build_edges({
            "src/A/Charge.php": (
                "<?php\nnamespace A;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/B/Charge.php": (
                "<?php\nnamespace B;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/main.php": (
                "<?php\nuse A\\Charge as ACharge;\n"
                "function f() { $x = new ACharge(); $x->run(); }\n"
            ),
        })
        self.assertIn(("src/main.php", "f", "src/A/Charge.php", "Charge.run"), edges)
        self.assertNotIn(("src/main.php", "f", "src/B/Charge.php", "Charge.run"), edges)

    def test_plain_use_selects_the_imported_namespace(self):
        edges = _build_edges({
            "src/A/Charge.php": (
                "<?php\nnamespace A;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/B/Charge.php": (
                "<?php\nnamespace B;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/main.php": (
                "<?php\nuse A\\Charge;\n"
                "function f() { $x = new Charge(); $x->run(); }\n"
            ),
        })
        self.assertIn(("src/main.php", "f", "src/A/Charge.php", "Charge.run"), edges)
        self.assertNotIn(("src/main.php", "f", "src/B/Charge.php", "Charge.run"), edges)

    def test_same_namespace_sibling_resolves_without_use(self):
        edges = _build_edges({
            "src/A/Charge.php": (
                "<?php\nnamespace App;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/B/Charge.php": (
                "<?php\nnamespace Other;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/main.php": (
                "<?php\nnamespace App;\n"
                "function f() { $x = new Charge(); $x->run(); }\n"
            ),
        })
        self.assertIn(("src/main.php", "f", "src/A/Charge.php", "Charge.run"), edges)
        self.assertNotIn(("src/main.php", "f", "src/B/Charge.php", "Charge.run"), edges)

    def test_static_scoped_call_uses_alias_namespace(self):
        edges = _build_edges({
            "src/A/Charge.php": (
                "<?php\nnamespace A;\n"
                "class Charge { public static function run() {} }\n"
            ),
            "src/B/Charge.php": (
                "<?php\nnamespace B;\n"
                "class Charge { public static function run() {} }\n"
            ),
            "src/main.php": (
                "<?php\nuse A\\Charge as ACharge;\n"
                "function f() { ACharge::run(); }\n"
            ),
        })
        self.assertIn(("src/main.php", "f", "src/A/Charge.php", "Charge.run"), edges)
        self.assertNotIn(("src/main.php", "f", "src/B/Charge.php", "Charge.run"), edges)

    def test_unreferenced_namespace_collision_does_not_guess(self):
        edges = _build_edges({
            "src/A/Charge.php": (
                "<?php\nnamespace A;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/B/Charge.php": (
                "<?php\nnamespace B;\n"
                "class Charge { public function run() {} }\n"
            ),
            "src/main.php": (
                "<?php\nnamespace C;\n"
                "function f() { $x = new Charge(); $x->run(); }\n"
            ),
        })
        targets = {e[2] for e in edges if e[1] == "f"}
        self.assertNotIn("src/A/Charge.php", targets)
        self.assertNotIn("src/B/Charge.php", targets)


if __name__ == "__main__":
    unittest.main()
