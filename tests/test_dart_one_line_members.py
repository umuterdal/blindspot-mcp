"""One-line Dart class/member declarations must not leak sibling members.

``class Wallet { void pay() {} Wallet make() => Wallet(); }`` declares two
members on the same line. Previously the call scan for ``pay`` covered the
whole line (``make``'s declaration and body) and vice versa, emitting bogus
cross-member edges and self edges like ``App.go -> App.go``.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(content, path="dart/a.dart"):
    from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

    _, file_info = DartParsingStrategy().parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


def _build(files):
    """Build a project index and return ``(symbols, refs, pending)``."""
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
            symbols = {
                row[1]: (row[0], row[2])
                for row in conn.execute(
                    "SELECT path, short_name, line FROM symbols s "
                    "JOIN files f ON f.id = s.file_id"
                ).fetchall()
            }
            refs = {
                (
                    caller.split("::")[-1],
                    called.split("::")[-1],
                    caller_path,
                    called_path,
                )
                for caller, called, caller_path, called_path in conn.execute(
                    """
                    SELECT r.caller_symbol_id, r.called_symbol_id,
                           sc.path, sl.path
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    JOIN files sc ON sc.id = s_caller.file_id
                    JOIN files sl ON sl.id = s_called.file_id
                    """
                ).fetchall()
            }
            pending = set(
                conn.execute("SELECT caller, called FROM pending_calls").fetchall()
            )
        return symbols, refs, pending
    finally:
        tmp.cleanup()


class DartOneLineMembersTests(unittest.TestCase):
    def test_one_line_class_two_methods_no_cross_member_edges(self):
        pending = _pending(
            "class Wallet { void pay() {} Wallet make() => Wallet(); }\n"
        )
        self.assertNotIn(("Wallet.pay", "Wallet.make"), pending)
        self.assertNotIn(("Wallet.pay", "Wallet"), pending)
        self.assertNotIn(("Wallet.make", "Wallet.make"), pending)
        self.assertIn(("Wallet.make", "Wallet"), pending)

    def test_one_line_class_field_receiver_resolves_to_member(self):
        pending = _pending(
            "class Wallet { void pay() {} Wallet make() => Wallet(); }\n"
            "class App { Wallet wallet = Wallet(); void go() { wallet.pay(); } }\n"
        )
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "App.go"), pending)
        self.assertNotIn(("App.go", "pay"), pending)
        self.assertNotIn(("App.go", "void go"), pending)
        self.assertNotIn(("Wallet.pay", "Wallet.make"), pending)

    def test_one_line_arrow_method_body_only_own_expression(self):
        pending = _pending(
            "class Factory { Wallet make() => Wallet(); Wallet other() => Wallet(); }\n"
        )
        # The arrow bodies only call the Wallet constructor; neither method
        # may be attributed to the sibling's declaration or body.
        self.assertNotIn(("Factory.make", "Factory.other"), pending)
        self.assertNotIn(("Factory.other", "Factory.make"), pending)
        self.assertIn(("Factory.make", "Wallet"), pending)
        self.assertIn(("Factory.other", "Wallet"), pending)

    def test_one_line_class_used_across_lines(self):
        symbols, refs, pending = _build({
            "dart/a.dart": (
                "class Wallet { void pay() {} }\n"
                "class App {\n"
                "  Wallet wallet = Wallet();\n"
                "  void go() {\n"
                "    wallet.pay();\n"
                "  }\n"
                "}\n"
            ),
        })
        self.assertIn(
            ("App.go", "Wallet.pay", "dart/a.dart", "dart/a.dart"), refs
        )
        self.assertIn(("dart/a.dart::App.go", "Wallet.pay"), pending)
        self.assertNotIn(
            ("App.go", "App.go", "dart/a.dart", "dart/a.dart"), refs
        )
        self.assertEqual(symbols["Wallet.pay"][1], 1)
        self.assertEqual(symbols["App.go"][1], 4)

    def test_unknown_receiver_does_not_guess_on_one_line_class(self):
        pending = _pending(
            "class Wallet { void pay() {} }\n"
            "class App { final Wallet wallet = Wallet(); void go(dynamic w) { w.pay(); } }\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        self.assertIn(("App.go", "pay"), pending)
        self.assertNotIn(("App.go", "App.go"), pending)


if __name__ == "__main__":
    unittest.main()
