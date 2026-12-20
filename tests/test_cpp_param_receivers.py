"""Regression tests for C++ parameter receiver typing.

A reference/pointer/value parameter (``Wallet& w``, ``Wallet* w``, ``Wallet w``)
types the variable so ``w.pay()`` / ``w->pay()`` resolves to ``Wallet.pay``
across files instead of emitting a bare method name.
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


class CppParamReceiverTests(unittest.TestCase):
    def test_reference_and_pointer_parameters_resolve_cross_file(self):
        edges = _build_edges({
            "cpp/a.hpp": "struct Wallet { void pay(); };\n",
            "cpp/a.cpp": "#include \"a.hpp\"\nvoid Wallet::pay() {}\n",
            "cpp/b.cpp": (
                "#include \"a.hpp\"\n"
                "void run(Wallet& w) { w.pay(); }\n"
                "void run2(Wallet* w) { w->pay(); }\n"
            ),
        })
        self.assertIn(("cpp/b.cpp", "run", "cpp/a.cpp", "Wallet.pay"), edges)
        self.assertIn(("cpp/b.cpp", "run2", "cpp/a.cpp", "Wallet.pay"), edges)

    def test_value_parameter_and_qualified_type(self):
        edges = _build_edges({
            "cpp/a.hpp": "namespace app { struct Wallet { void pay(); }; }\n",
            "cpp/a.cpp": "namespace app { void Wallet::pay() {} }\n",
            "cpp/b.cpp": (
                "namespace app {\n"
                "void run(Wallet w) { w.pay(); }\n"
                "void run2(app::Wallet& w) { w.pay(); }\n"
                "}\n"
            ),
        })
        # Unqualified parameter inside a namespace resolves by suffix to
        # the header declaration; qualified parameters hit the source def.
        self.assertIn(("cpp/b.cpp", "app.run", "cpp/a.hpp", "Wallet.pay"), edges)
        self.assertIn(("cpp/b.cpp", "app.run2", "cpp/a.cpp", "app.Wallet.pay"), edges)

    def test_unknown_receiver_still_bare_name(self):
        edges = _build_edges({
            "cpp/a.cpp": "struct Wallet { void pay(); };\nvoid Wallet::pay() {}\n",
            "cpp/b.cpp": "void run() { x.pay(); }\n",
        })
        self.assertIn(("cpp/b.cpp", "run", "cpp/a.cpp", "Wallet.pay"), edges)

    def test_method_body_param_is_not_treated_as_unrelated(self):
        edges = _build_edges({
            "cpp/a.cpp": (
                "struct Wallet { void pay(); };\n"
                "void Wallet::pay() {}\n"
                "struct Other { void pay(); };\n"
                "void Other::pay() {}\n"
            ),
            "cpp/b.cpp": (
                "struct Wallet { void pay(); };\n"
                "void run(Wallet& w) { w.pay(); }\n"
            ),
        })
        self.assertNotIn(("cpp/b.cpp", "run", "cpp/a.cpp", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
