"""Regression tests for C++ smart-pointer factory return chains.

A function returning ``std::unique_ptr<Wallet>`` / ``std::shared_ptr<Wallet>``
(with the declaration possibly in another file) lets
``auto w = make(); w->pay();`` resolve to ``Wallet.pay``.
Unknown return types must not guess.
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


class CPPSmartPointerReturnChainTests(unittest.TestCase):
    def test_cross_file_unique_ptr_return(self):
        edges = _build_edges({
            "cpp/factory.cpp": (
                "std::unique_ptr<Wallet> make() {"
                " return std::make_unique<Wallet>(); }\n"
            ),
            "cpp/app.cpp": (
                "struct Wallet { void pay() {} };\n"
                "void go() { auto w = make(); w->pay(); }\n"
            ),
        })
        self.assertIn(("cpp/app.cpp", "go", "cpp/app.cpp", "Wallet.pay"), edges)

    def test_cross_file_shared_ptr_return(self):
        edges = _build_edges({
            "cpp/factory.cpp": (
                "std::shared_ptr<Wallet> make() {"
                " return std::make_shared<Wallet>(); }\n"
            ),
            "cpp/app.cpp": (
                "struct Wallet { void pay() {} };\n"
                "void go() { auto w = make(); w->pay(); }\n"
            ),
        })
        self.assertIn(("cpp/app.cpp", "go", "cpp/app.cpp", "Wallet.pay"), edges)

    def test_unknown_factory_return_does_not_guess(self):
        edges = _build_edges({
            "cpp/app.cpp": "void go() { auto w = unknown(); w->pay(); }\n",
        })
        self.assertNotIn(("cpp/app.cpp", "go", "cpp/app.cpp", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
