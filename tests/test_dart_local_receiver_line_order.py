"""Regression tests for Dart typed locals appearing on the same line as a
receiver call (``var f = Factory(); f.make()``).

Previously a dict comprehension overwrote ``line_locals`` with a mapping,
then a loop unpacked it as tuples and raised ``ValueError: not enough values
to unpack`` for any file with a local variable declaration before a member
call on the same line.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(files):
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
            return set(
                conn.execute(
                    "SELECT caller, called FROM pending_calls"
                ).fetchall()
            )
    finally:
        tmp.cleanup()


class DartLocalReceiverSameLineTests(unittest.TestCase):
    def test_local_declaration_then_call_on_same_line(self):
        pending = _pending({
            "dart/A.dart": (
                "class Wallet { void pay() {} }\n"
                "void run() { var w = Wallet(); w.pay(); }\n"
            ),
        })
        self.assertIn(("dart/A.dart::run", "Wallet.pay"), pending)

    def test_local_declaration_only_line_does_not_crash(self):
        pending = _pending({
            "dart/A.dart": (
                "class Wallet { void pay() {} }\n"
                "void run() { final w = Wallet(); w.pay(); }\n"
            ),
        })
        self.assertIn(("dart/A.dart::run", "Wallet.pay"), pending)

    def test_multiple_locals_before_member_call(self):
        pending = _pending({
            "dart/A.dart": (
                "class Wallet { void pay() {} }\n"
                "class Other { void pay() {} }\n"
                "void run() { var a = Wallet(); var b = Other(); b.pay(); a.pay(); }\n"
            ),
        })
        self.assertIn(("dart/A.dart::run", "Other.pay"), pending)
        self.assertIn(("dart/A.dart::run", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
