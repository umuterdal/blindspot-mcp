"""Regression tests for PHP trait method resolution via ``$this->method()``.

A class that ``use``s a trait inherits its methods; ``$this->charge()`` inside
the class should resolve to the trait method (same-file or cross-file) rather
than to an unrelated class with a same-named method.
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


class PHPTraitResolutionTests(unittest.TestCase):
    def test_this_call_resolves_to_single_used_trait(self):
        edges = _build_edges({
            "src/Charges.php": (
                "<?php\nnamespace App\\Billing;\n\ntrait Charges {\n"
                "    public function charge($x) { return $x; }\n}\n"
            ),
            "src/Order.php": (
                "<?php\nnamespace App\\Billing;\n\nclass Order {\n"
                "    use Charges;\n"
                "    public function run() {\n        return $this->charge(1);\n    }\n}\n"
            ),
            "src/Other.php": (
                "<?php\nnamespace App\\Other;\n\nclass Other {\n"
                "    public function charge($x) { return $x; }\n}\n"
            ),
        })
        self.assertIn(
            ("src/Order.php", "Order.run", "src/Charges.php", "Charges.charge"), edges
        )
        self.assertNotIn(
            ("src/Order.php", "Order.run", "src/Other.php", "Other.charge"), edges
        )

    def test_own_method_wins_over_trait(self):
        edges = _build_edges({
            "src/Charges.php": (
                "<?php\nnamespace App\\Billing;\n\ntrait Charges {\n"
                "    public function charge($x) { return $x; }\n}\n"
            ),
            "src/Order.php": (
                "<?php\nnamespace App\\Billing;\n\nclass Order {\n"
                "    use Charges;\n"
                "    public function charge($x) { return $x * 2; }\n"
                "    public function run() {\n        return $this->charge(1);\n    }\n}\n"
            ),
        })
        self.assertIn(
            ("src/Order.php", "Order.run", "src/Order.php", "Order.charge"), edges
        )
        self.assertNotIn(
            ("src/Order.php", "Order.run", "src/Charges.php", "Charges.charge"), edges
        )

    def test_multiple_traits_do_not_guess(self):
        edges = _build_edges({
            "src/Charges.php": (
                "<?php\nnamespace App\\Billing;\n\ntrait Charges {\n"
                "    public function charge($x) { return $x; }\n}\n"
            ),
            "src/Refunds.php": (
                "<?php\nnamespace App\\Billing;\n\ntrait Refunds {\n"
                "    public function refund($x) { return $x; }\n}\n"
            ),
            "src/Order.php": (
                "<?php\nnamespace App\\Billing;\n\nclass Order {\n"
                "    use Charges, Refunds;\n"
                "    public function run() {\n        return $this->charge(1);\n    }\n}\n"
            ),
        })
        # Two traits are used and neither is locally knowable; do not guess
        # which trait owns the method.
        self.assertNotIn(
            ("src/Order.php", "Order.run", "src/Charges.php", "Charges.charge"), edges
        )


if __name__ == "__main__":
    unittest.main()
