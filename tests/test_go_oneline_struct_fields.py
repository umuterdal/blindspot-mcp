"""Regression tests for one-line Go struct declarations with fields.

``type Box struct { W Wallet; H *Helper }`` must expose its field types so
``b.W.Charge()`` / ``b.H.Help()`` resolve to the owning struct's methods, and
an embedded one-line field ``type Wrap struct { Holder }`` keeps method
promotion (``w.Help()`` on the promoted method).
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


class GoOneLineStructTests(unittest.TestCase):
    def test_one_line_fields_and_pointer_field(self):
        pending = _pending({
            "go2/one.go": """
                package main

                type Box struct { W Wallet; H *Helper }
                type Wallet struct{}
                func (w Wallet) Charge() {}
                func (h *Helper) Help() {}
                func (b Box) Go() { b.W.Charge(); b.H.Help() }
            """,
        })
        self.assertIn(("go2/one.go::Box.Go", "Wallet.Charge"), pending)
        self.assertIn(("go2/one.go::Box.Go", "Helper.Help"), pending)

    def test_one_line_field_chain(self):
        pending = _pending({
            "go2/two.go": """
                package main

                type Holder struct { M Wallet }
                type Wrap struct { H Holder }
                func run() { var w Wrap; w.H.M.Charge() }
            """,
        })
        self.assertIn(("go2/two.go::run", "Wallet.Charge"), pending)

    def test_one_line_embedded_promotion(self):
        pending = _pending({
            "go3/a.go": """
                package main

                type Wallet struct{}
                func (w Wallet) Charge() {}
                type Box struct { Wallet }
                func (b Box) Go() { b.Charge() }
            """,
        })
        self.assertIn(("go3/a.go::Box.Go", "Wallet.Charge"), pending)


if __name__ == "__main__":
    unittest.main()
