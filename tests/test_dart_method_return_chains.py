"""Regression tests for Dart chained calls through same-file method returns.

``f.make().pay()`` and ``var w = f.make(); w.pay()`` resolve to
``Wallet.pay`` using ``Wallet make()`` declared in the same file; unknown or
conflicting return types do not guess.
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


def _pending(content, path="lib/probe.dart"):
    from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

    _, file_info = DartParsingStrategy().parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class DartMethodReturnChainTests(unittest.TestCase):
    def test_direct_chain_qualifies_member(self):
        pending = _pending(
            "class Wallet { void pay() {} }\n"
            "class Factory { Wallet make() => Wallet(); }\n"
            "void run() { var f = Factory(); f.make().pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "pay"), pending)

    def test_local_var_from_method_call_qualifies_member(self):
        pending = _pending(
            "class Wallet { void pay() {} }\n"
            "class Factory { Wallet make() => Wallet(); }\n"
            "void run() { var f = Factory(); var w = f.make(); w.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_explicit_typed_local_call_regression(self):
        pending = _pending(
            "class Wallet { void pay() {} }\n"
            "class Factory { Wallet make() => Wallet(); }\n"
            "void run() { var f = Factory(); Wallet w = f.make(); w.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_block_body_method_return(self):
        pending = _pending(
            "class Wallet {\n  void pay() {}\n}\n"
            "class Factory {\n  Wallet make() {\n    return Wallet();\n  }\n}\n"
            "void run() {\n  var f = Factory();\n  var w = f.make();\n  w.pay();\n}\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)

    def test_cross_file_return_type_does_not_guess_from_other_file(self):
        pending = _pending(
            "import 'types.dart';\n"
            "void run(Factory f) { var w = f.make(); w.pay(); }\n",
            path="lib/use.dart",
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_conflicting_same_named_methods_do_not_mix(self):
        pending = _pending(
            "class Wallet { void pay() {} }\n"
            "class Receipt { void pay() {} }\n"
            "class Factory { Wallet make() => Wallet(); }\n"
            "class Other { Receipt make() => Receipt(); }\n"
            "void run() { var f = Factory(); var w = f.make(); w.pay(); }\n"
        )
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertNotIn(("run", "Receipt.pay"), pending)

    def test_unknown_return_type_keeps_no_typed_edge(self):
        pending = _pending(
            "class Wallet { void pay() {} }\n"
            "class Factory { dynamic make() => 1; }\n"
            "void run() { var f = Factory(); var w = f.make(); w.pay(); }\n"
        )
        self.assertNotIn(("run", "Wallet.pay"), pending)

    def test_chain_resolves_to_refs(self):
        edges = _build_edges({
            "lib/probe.dart": (
                "class Wallet { void pay() {} }\n"
                "class Factory { Wallet make() => Wallet(); }\n"
                "void run() { var f = Factory(); f.make().pay(); var w = f.make(); w.pay(); }\n"
            ),
        })
        self.assertIn(("lib/probe.dart", "run", "lib/probe.dart", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
