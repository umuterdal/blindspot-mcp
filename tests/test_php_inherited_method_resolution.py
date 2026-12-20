"""Regression tests for inherited PHP method resolution via ``$this->``.

``class Child extends Money { public function go() { $this->charge(); } }``
resolves to ``Money.charge`` (same file or cross-file) when ``Child`` does
not declare ``charge`` itself; an own method still wins, and unrelated
classes with the same method name are not targeted.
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


class PHPInheritedMethodTests(unittest.TestCase):
    def test_cross_file_parent_method(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\nnamespace App;\nclass Money {\n"
                "    public function charge() {}\n}\n"
            ),
            "php/B.php": (
                "<?php\nnamespace App;\nclass Child extends Money {\n"
                "    public function go() { $this->charge(); }\n}\n"
            ),
            "php/C.php": (
                "<?php\nnamespace App;\nclass Other {\n"
                "    public function charge() {}\n}\n"
            ),
        })
        self.assertIn(("php/B.php", "Child.go", "php/A.php", "Money.charge"), edges)
        self.assertNotIn(("php/B.php", "Child.go", "php/C.php", "Other.charge"), edges)

    def test_grandparent_chain(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\nnamespace App;\nclass Base {\n    public function charge() {}\n}\n"
                "class Middle extends Base {}\n"
                "class Child extends Middle {\n    public function go() { $this->charge(); }\n}\n"
            ),
        })
        self.assertIn(("php/A.php", "Child.go", "php/A.php", "Base.charge"), edges)

    def test_own_method_wins_over_parent(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\nnamespace App;\nclass Money {\n    public function charge() {}\n}\n"
            ),
            "php/B.php": (
                "<?php\nnamespace App;\nclass Child extends Money {\n"
                "    public function charge() {}\n"
                "    public function go() { $this->charge(); }\n}\n"
            ),
        })
        self.assertIn(("php/B.php", "Child.go", "php/B.php", "Child.charge"), edges)
        self.assertNotIn(("php/B.php", "Child.go", "php/A.php", "Money.charge"), edges)

    def test_trait_still_wins_over_parent(self):
        edges = _build_edges({
            "php/T.php": (
                "<?php\nnamespace App;\ntrait Charges {\n    public function charge() {}\n}\n"
            ),
            "php/P.php": (
                "<?php\nnamespace App;\nclass Money {\n    public function charge() {}\n}\n"
            ),
            "php/B.php": (
                "<?php\nnamespace App;\nclass Child extends Money {\n"
                "    use Charges;\n"
                "    public function go() { $this->charge(); }\n}\n"
            ),
        })
        self.assertIn(("php/B.php", "Child.go", "php/T.php", "Charges.charge"), edges)
        self.assertNotIn(("php/B.php", "Child.go", "php/P.php", "Money.charge"), edges)


if __name__ == "__main__":
    unittest.main()
