"""Regression tests for Swift cross-file return-type call chains.

``make().pay()`` and ``let w = make(); w.pay()`` where ``make`` is declared in
another Swift file resolve through the builder's stored-signature return-type
chain (``__chain__:make|pay``) to ``Wallet.pay``. Unknown callees must not
produce an edge.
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


class SwiftCrossFileChainTests(unittest.TestCase):
    def test_cross_file_call_and_local_chain(self):
        edges = _build_edges({
            "swift/Wallet.swift": "class Wallet { func pay() {} }\n",
            "swift/Factory.swift": "func make() -> Wallet { return Wallet() }\n",
            "swift/App.swift": (
                "class App {\n"
                "  func go() { make().pay(); let w = make(); w.pay() }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("swift/App.swift", "App.go", "swift/Wallet.swift", "Wallet.pay"),
            edges,
        )

    def test_unknown_cross_file_callee_does_not_guess(self):
        edges = _build_edges({
            "swift/App.swift": (
                "class App {\n"
                "  func go() { missing().pay(); let w = missing(); w.pay() }\n"
                "}\n"
            ),
        })
        self.assertNotIn(
            ("swift/App.swift", "App.go", "swift/App.swift", "Wallet.pay"),
            edges,
        )
        self.assertNotIn(
            ("swift/App.swift", "App.go", "swift/App.swift", "pay"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
