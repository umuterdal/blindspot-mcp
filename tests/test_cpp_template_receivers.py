"""Regression tests for C++ template class receiver typing.

Templated class parameters/locals (`Box<int> b`) resolve methods to the
base class symbol (`Box.pay`), and templated class fields (`b.value.pay()`
with `Box<Wallet>`) resolve through the field type. Plain generic type
parameters (`T`) must not guess.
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


class CPPTemplateReceiverTests(unittest.TestCase):
    def test_template_param_receiver(self):
        edges = _build({
            "cpp/a.cpp": (
                "template<typename T>\n"
                "struct Box { T value; void pay() {} };\n"
                "void go(Box<int> b) { b.pay(); }\n"
            ),
        })
        self.assertIn(("go", "Box.pay"), edges)

    def test_template_local_receiver(self):
        edges = _build({
            "cpp/a.cpp": (
                "template<typename T>\n"
                "struct Box { T value; void pay() {} };\n"
                "void go2() { Box<int> b; b.pay(); }\n"
            ),
        })
        self.assertIn(("go2", "Box.pay"), edges)

    def test_template_field_type_chain(self):
        edges = _build({
            "cpp/a.cpp": (
                "struct Wallet { void pay() {} };\n"
                "template<typename T>\n"
                "struct Box { T value; };\n"
                "void go3(Box<Wallet> b) { b.value.pay(); }\n"
            ),
        })
        self.assertIn(("go3", "Wallet.pay"), edges)

    def test_unbound_generic_param_does_not_guess(self):
        edges = _build({
            "cpp/a.cpp": (
                "struct Wallet { void pay() {} };\n"
                "template<typename T>\n"
                "void go4(T w) { w.pay(); }\n"
            ),
        })
        self.assertNotIn(("go4", "Wallet.pay"), edges)
        self.assertNotIn(("go4", "Box.pay"), edges)


if __name__ == "__main__":
    unittest.main()
