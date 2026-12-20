"""Regression tests for Dart abstract/interface method declarations.

``abstract class Payer { void pay(); }`` with ``void go(Payer p) { p.pay(); }``
resolves ``Payer.pay`` even though the body-less declaration is not a regular
method. ``abstract interface class`` and multi-line declarations work the
same way; unknown receivers must not guess.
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
                (r[0], r[1])
                for r in conn.execute(
                    """
                    SELECT s_caller.short_name, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    """
                ).fetchall()
            }
        return edges
    finally:
        tmp.cleanup()


class DartAbstractMemberTests(unittest.TestCase):
    def test_one_line_abstract_class_method(self):
        edges = _build({
            "dart/a.dart": (
                "abstract class Payer { void pay(); }\n"
                "class App { void go(Payer p) { p.pay(); } }\n"
            ),
        })
        self.assertIn(("App.go", "Payer.pay"), edges)

    def test_abstract_interface_class_method(self):
        edges = _build({
            "dart/a.dart": (
                "abstract interface class Payer { void pay(); }\n"
                "class App { void go(Payer p) { p.pay(); } }\n"
            ),
        })
        self.assertIn(("App.go", "Payer.pay"), edges)

    def test_multiline_abstract_methods(self):
        edges = _build({
            "dart/a.dart": (
                "abstract class Payer {\n"
                "  void pay();\n"
                "  int fee(int x);\n"
                "}\n"
                "class App {\n"
                "  void go(Payer p) {\n"
                "    p.pay();\n"
                "    p.fee(1);\n"
                "  }\n"
                "}\n"
            ),
        })
        self.assertIn(("App.go", "Payer.pay"), edges)
        self.assertIn(("App.go", "Payer.fee"), edges)

    def test_unknown_receiver_does_not_guess(self):
        edges = _build({
            "dart/a.dart": (
                "class App {\n"
                "  void go(Missing p) {\n"
                "    p.pay();\n"
                "  }\n"
                "}\n"
            ),
        })
        self.assertNotIn(("App.go", "Payer.pay"), edges)


if __name__ == "__main__":
    unittest.main()
