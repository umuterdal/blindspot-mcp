"""Regression tests for Zig struct-field receivers and field aliases.

- ``self.wallet.pay()`` resolves the container field type (``wallet: Wallet``)
  from the enclosing struct's field list (comma or indentation separated).
- ``const w = self.wallet; w.pay()`` aliases the field's type and resolves.
- Unknown fields do not guess: ``self.missing.pay()`` emits no edge.
- A resolved call still appears in the raw ``pending_calls`` call log once
  (deduplicated), alongside its ``refs`` edge.
"""

import os
import sqlite3
import tempfile
import unittest


def _build_index(files):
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
                tuple(r)
                for r in conn.execute(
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
            }
            pending = [
                tuple(r)
                for r in conn.execute(
                    "SELECT caller, called FROM pending_calls"
                ).fetchall()
            ]
        return edges, pending
    finally:
        tmp.cleanup()


WALLET = "const Wallet = struct { pub fn pay(self: *Wallet) void {} };\n"


class ZigSelfFieldReceiverTests(unittest.TestCase):
    def test_self_field_call_resolves(self):
        edges, _ = _build_index({
            "zig/b.zig": WALLET + (
                "const Holder = struct {\n"
                "    wallet: Wallet,\n"
                "    pub fn go(self: *Holder) void {\n"
                "        self.wallet.pay();\n"
                "    }\n"
                "};\n"
            ),
        })
        self.assertIn(("zig/b.zig", "Holder.go", "zig/b.zig", "Wallet.pay"), edges)

    def test_indentation_separated_field_resolves(self):
        edges, _ = _build_index({
            "zig/b.zig": WALLET + (
                "const Holder = struct {\n"
                "    wallet: Wallet\n"
                "    pub fn go(self: *Holder) void {\n"
                "        self.wallet.pay();\n"
                "    }\n"
                "};\n"
            ),
        })
        self.assertIn(("zig/b.zig", "Holder.go", "zig/b.zig", "Wallet.pay"), edges)

    def test_field_alias_local_resolves(self):
        edges, _ = _build_index({
            "zig/b.zig": WALLET + (
                "const Holder = struct {\n"
                "    wallet: Wallet,\n"
                "    pub fn go(self: *Holder) void {\n"
                "        const w = self.wallet;\n"
                "        w.pay();\n"
                "    }\n"
                "};\n"
            ),
        })
        self.assertIn(("zig/b.zig", "Holder.go", "zig/b.zig", "Wallet.pay"), edges)

    def test_unknown_field_does_not_guess(self):
        edges, _ = _build_index({
            "zig/b.zig": WALLET + (
                "const Holder = struct {\n"
                "    wallet: Wallet,\n"
                "    pub fn go(self: *Holder) void {\n"
                "        self.missing.pay();\n"
                "        const m = self.missing;\n"
                "        m.pay();\n"
                "    }\n"
                "};\n"
            ),
        })
        self.assertNotIn(("zig/b.zig", "Holder.go", "zig/b.zig", "Wallet.pay"), edges)

    def test_resolved_call_not_duplicated_in_pending(self):
        _, pending = _build_index({
            "zig/b.zig": WALLET + (
                "const Holder = struct {\n"
                "    wallet: Wallet,\n"
                "    pub fn go(self: *Holder) void {\n"
                "        self.wallet.pay();\n"
                "        const w = self.wallet;\n"
                "        w.pay();\n"
                "    }\n"
                "};\n"
            ),
        })
        self.assertEqual(
            pending.count(("zig/b.zig::Holder.go", "Wallet.pay")), 1
        )


if __name__ == "__main__":
    unittest.main()
