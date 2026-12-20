"""Regression tests for import-alias resolution in PHP/Rust/Kotlin.

``use function A\\charge as pay; pay(1)``, ``use a::charge as pay; pay(1)``
and ``import a.charge as pay; pay(1)`` must resolve to the original
imported name (not the local alias), and aliased calls must not be
cross-linked to same-named symbols in other modules.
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


class PHPFunctionAliasTests(unittest.TestCase):
    def test_use_function_alias_resolves_to_original(self):
        edges = _build_edges({
            "src/a.php": "<?php\nnamespace A;\nfunction charge($x) { return $x; }\n",
            "src/main.php": (
                "<?php\n"
                "use function A\\charge as pay;\n"
                "function run() { return pay(1); }\n"
            ),
        })
        self.assertIn(("src/main.php", "run", "src/a.php", "charge"), edges)

    def test_use_function_plain_import_resolves(self):
        edges = _build_edges({
            "src/a.php": "<?php\nnamespace A;\nfunction charge($x) { return $x; }\n",
            "src/main.php": (
                "<?php\n"
                "use function A\\charge;\n"
                "function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.php", "run", "src/a.php", "charge"), edges)

    def test_grouped_function_alias_resolves(self):
        edges = _build_edges({
            "src/a.php": "<?php\nnamespace A;\nfunction charge($x) { return $x; }\n",
            "src/main.php": (
                "<?php\n"
                "use function A\\{charge as pay};\n"
                "function run() { return pay(1); }\n"
            ),
        })
        self.assertIn(("src/main.php", "run", "src/a.php", "charge"), edges)


class RustAliasTests(unittest.TestCase):
    def test_use_function_alias_resolves_to_original(self):
        edges = _build_edges({
            "src/a.rs": "pub fn charge(x: i32) -> i32 { x }\n",
            "src/main.rs": (
                "mod a;\n"
                "use a::charge as pay;\n"
                "fn run() { pay(1); }\n"
                "fn main() { run(); }\n"
            ),
        })
        self.assertIn(("src/main.rs", "run", "src/a.rs", "charge"), edges)

    def test_grouped_use_alias_resolves_to_original(self):
        edges = _build_edges({
            "src/a.rs": "pub fn charge(x: i32) -> i32 { x }\n",
            "src/main.rs": (
                "mod a;\n"
                "use a::{charge as pay, fee};\n"
                "fn run() { pay(1); }\n"
                "fn main() { run(); }\n"
            ),
        })
        self.assertIn(("src/main.rs", "run", "src/a.rs", "charge"), edges)

    def test_ambiguous_aliased_bare_name_does_not_fan_out(self):
        edges = _build_edges({
            "src/a.rs": "pub fn charge(x: i32) -> i32 { x }\n",
            "src/b.rs": "pub fn charge(x: i32) -> i32 { x * 2 }\n",
            "src/main.rs": (
                "mod a;\n"
                "use a::charge as pay;\n"
                "fn run() { pay(1); }\n"
                "fn main() { run(); }\n"
            ),
        })
        targets = {e[2] for e in edges if e[1] == "run"}
        self.assertNotIn("src/b.rs", targets)

    def test_alias_type_annotation_and_return_type_resolve(self):
        edges = _build_edges({
            "src/dep.rs": (
                "pub struct Money;\n"
                "impl Money {\n"
                "    pub fn charge(&self, x: i32) -> i32 { x }\n"
                "}\n"
            ),
            "src/main.rs": (
                "use dep::Money as Bill;\n"
                "fn make() -> Bill { unimplemented!() }\n"
                "fn run() {\n"
                "    let a: Bill = make();\n"
                "    a.charge(1);\n"
                "    let b = make();\n"
                "    b.charge(2);\n"
                "}\n"
            ),
        })
        self.assertIn(("src/main.rs", "run", "src/dep.rs", "Money.charge"), edges)


class KotlinAliasTests(unittest.TestCase):
    def test_import_alias_resolves_to_original(self):
        edges = _build_edges({
            "src/A.kt": "package p\nfun charge(x: Int): Int = x\n",
            "src/Main.kt": (
                "package p\n"
                "import x.charge as pay\n"
                "fun run(): Int = pay(1)\n"
            ),
        })
        self.assertIn(("src/Main.kt", "run", "src/A.kt", "charge"), edges)

    def test_ambiguous_aliased_bare_name_does_not_fan_out(self):
        edges = _build_edges({
            "src/A.kt": "package p\nfun charge(x: Int): Int = x\n",
            "src/B.kt": "package p\nfun charge(x: Int): Int = x * 2\n",
            "src/Main.kt": (
                "package p\n"
                "import x.charge as pay\n"
                "fun run(): Int = pay(1)\n"
            ),
        })
        targets = {e[2] for e in edges if e[1] == "run"}
        self.assertNotIn("src/B.kt", targets)
        self.assertNotIn("src/A.kt", targets)

    def test_typealias_constructor_receiver_resolves(self):
        edges = _build_edges({
            "src/Money.kt": (
                "package app\n\nclass Money {\n    fun charge(x: Int) = x\n}\n"
            ),
            "src/Main.kt": (
                "package app\n\n"
                "typealias Bill = Money\n\n"
                "fun use() {\n"
                "    val b = Bill()\n"
                "    b.charge(1)\n"
                "}\n"
            ),
        })
        self.assertIn(("src/Main.kt", "use", "src/Money.kt", "Money.charge"), edges)

    def test_typealias_to_import_alias_resolves(self):
        edges = _build_edges({
            "src/other/Money.kt": (
                "package other\n\nclass Money {\n    fun charge(x: Int) = x\n}\n"
            ),
            "src/Main.kt": (
                "package app\n\n"
                "import other.Money as Cash\n"
                "typealias Bill = Cash\n\n"
                "fun go() {\n"
                "    val b = Bill()\n"
                "    b.charge(2)\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("src/Main.kt", "go", "src/other/Money.kt", "Money.charge"), edges
        )


if __name__ == "__main__":
    unittest.main()
