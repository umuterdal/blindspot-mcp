"""Regression tests for Zig receiver typing.

- ``self.wallet.pay()`` resolves the container field type (``wallet: Wallet``).
- ``const w = make(); w.pay()`` uses the declared function return type.
- ``const list = [_]Wallet{...}; list[0].pay()`` infers the array element type.
- Unknown receivers do not emit a bare member name.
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


ZIG = """const Wallet = struct {
    pub fn pay(self: Wallet) void {}
};
const Other = struct {
    pub fn pay(self: Other) void {}
};
const App = struct {
    wallet: Wallet,
    pub fn go(self: *App) void { self.wallet.pay(); }
};
fn make() Wallet { return Wallet{}; }
fn run() void {
    const w = make();
    w.pay();
    const list = [_]Wallet{Wallet{}};
    list[0].pay();
}
fn bad() void {
    const x = unknown();
    x.pay();
}
"""


class ZigReceiverTypingTests(unittest.TestCase):
    def test_field_chain_receiver(self):
        edges = _build_edges({"zig/A.zig": ZIG})
        self.assertIn(("zig/A.zig", "App.go", "zig/A.zig", "Wallet.pay"), edges)

    def test_return_type_and_array_element_receivers(self):
        edges = _build_edges({"zig/A.zig": ZIG})
        self.assertIn(("zig/A.zig", "run", "zig/A.zig", "Wallet.pay"), edges)
        self.assertIn(("zig/A.zig", "run", "zig/A.zig", "make"), edges)

    def test_unknown_receiver_not_guessed(self):
        edges = _build_edges({"zig/A.zig": ZIG})
        self.assertNotIn(("zig/A.zig", "bad", "zig/A.zig", "Wallet.pay"), edges)
        self.assertNotIn(("zig/A.zig", "bad", "zig/A.zig", "Other.pay"), edges)

    def test_unrelated_container_not_targeted(self):
        edges = _build_edges({"zig/A.zig": ZIG})
        self.assertNotIn(("zig/A.zig", "App.go", "zig/A.zig", "Other.pay"), edges)
        self.assertNotIn(("zig/A.zig", "run", "zig/A.zig", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
