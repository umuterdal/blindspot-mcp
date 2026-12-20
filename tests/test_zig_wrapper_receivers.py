"""Regression tests for Zig wrapper receivers (optional, slices, ArrayList).

Covers receiver typing across:
- optional wrappers: ``if (w) |x|``, ``if (w) |*x|``, ``while``, ``w.?``,
  ``orelse`` unwrap, and optional-typed locals/params;
- slices / arrays / many-pointers: ``[]const *Wallet``, ``[*]*Wallet``,
  ``[3]*Wallet``, ``[]Wallet``, indexed and ``for`` loop (and sub-slice)
  receivers;
- ``std.ArrayList(*Wallet)`` / ``ArrayListUnmanaged(*Wallet)`` fields,
  params, locals via ``.init``;
- negatives: unknown optional element, ``anytype``, ``[]const u8`` and
  unknown ArrayList element must not resolve to a concrete container.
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
            pending = {
                tuple(r)
                for r in conn.execute(
                    "SELECT caller, called FROM pending_calls"
                ).fetchall()
            }
        return edges, pending
    finally:
        tmp.cleanup()


def _pending(src):
    from blindspot.indexing.strategies.zig_strategy import ZigParsingStrategy

    strategy = ZigParsingStrategy()
    _symbols, file_info = strategy.parse_file("src/app.zig", src)
    return set(getattr(file_info, "pending_calls", []) or [])


WALLET = "const Wallet = struct { pub fn pay(self: *Wallet) void {} };\n"
OTHER = "const Other = struct { pub fn pay(self: *Other) void {} };\n"


class ZigOptionalReceiverTests(unittest.TestCase):
    def test_optional_pointer_param_capture_and_unwrap(self):
        src = WALLET + (
            "pub fn go(w: ?*Wallet) void {\n"
            "    if (w) |x| { x.pay(); }\n"
            "    w.?.pay();\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_optional_by_value_param_and_pointer_capture(self):
        src = WALLET + (
            "pub fn go(w: ?Wallet) void {\n"
            "    if (w) |x| { x.pay(); }\n"
            "    if (w) |*x| { x.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_optional_local_while_capture(self):
        src = WALLET + (
            "pub fn go(w: ?*Wallet) void {\n"
            "    while (w) |x| { x.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_orelse_unwrap_resolves_call_and_make(self):
        src = WALLET + (
            "fn make() ?*Wallet { return null; }\n"
            "pub fn go() void {\n"
            "    const w = make() orelse return;\n"
            "    w.pay();\n"
            "}\n"
        )
        pending = _pending(src)
        self.assertIn(("src/app.zig::go", "Wallet.pay"), pending)
        self.assertIn(("src/app.zig::go", "make"), pending)

    def test_optional_field_receiver_resolves(self):
        src = WALLET + (
            "const App = struct {\n"
            "    wallet: ?*Wallet,\n"
            "    pub fn go(self: *App) void {\n"
            "        self.wallet.?.pay();\n"
            "        if (self.wallet) |w| { w.pay(); }\n"
            "    }\n"
            "};\n"
        )
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertIn(("zig/a.zig", "App.go", "zig/a.zig", "Wallet.pay"), edges)

    def test_unknown_optional_does_not_resolve_concrete_container(self):
        src = WALLET + OTHER + (
            "pub fn go(w: ?*Unknown) void {\n"
            "    if (w) |x| { x.pay(); }\n"
            "    w.?.pay();\n"
            "}\n"
        )
        pending = _pending(src)
        self.assertNotIn(("src/app.zig::go", "Wallet.pay"), pending)
        self.assertNotIn(("src/app.zig::go", "Other.pay"), pending)
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertFalse(
            {e for e in edges if e[1] == "go" and e[3] in ("Wallet.pay", "Other.pay")}
        )


class ZigSliceArrayReceiverTests(unittest.TestCase):
    def test_slice_of_pointer_param_for_and_index(self):
        src = WALLET + (
            "pub fn go(xs: []const *Wallet) void {\n"
            "    for (xs) |w| { w.pay(); }\n"
            "    xs[0].pay();\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_many_pointer_and_fixed_array_and_by_value_slice(self):
        src = WALLET + (
            "pub fn go(xs: [*]*Wallet, ys: [3]*Wallet, zs: []Wallet) void {\n"
            "    for (xs) |w| { w.pay(); }\n"
            "    for (ys) |w| { w.pay(); }\n"
            "    for (zs) |w| { w.pay(); }\n"
            "    ys[0].pay();\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_for_with_index_and_pointer_capture(self):
        src = WALLET + (
            "pub fn go(xs: []const *Wallet, ys: []Wallet) void {\n"
            "    for (xs, 0..) |w, i| { _ = i; w.pay(); }\n"
            "    for (ys) |*w| { w.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_subslice_iteration_resolves(self):
        src = WALLET + (
            "pub fn go(xs: []const *Wallet) void {\n"
            "    for (xs[0..1]) |w| { w.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_slice_field_receiver_and_alias(self):
        src = WALLET + (
            "const App = struct {\n"
            "    wallets: []const *Wallet,\n"
            "    pub fn go(self: *App) void {\n"
            "        self.wallets[0].pay();\n"
            "        const w = self.wallets[0];\n"
            "        w.pay();\n"
            "    }\n"
            "};\n"
        )
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertIn(("zig/a.zig", "App.go", "zig/a.zig", "Wallet.pay"), edges)

    def test_negative_unknown_slice_and_anytype_do_not_guess(self):
        src = WALLET + OTHER + (
            "pub fn go(xs: []const u8, x: anytype, ys: []const *Unknown) void {\n"
            "    for (xs) |c| { c.pay(); }\n"
            "    xs[0].pay();\n"
            "    x.pay();\n"
            "    for (ys) |w| { w.pay(); }\n"
            "    ys[0].pay();\n"
            "}\n"
        )
        pending = _pending(src)
        for target in ("Wallet.pay", "Other.pay", "anytype.pay", "u8.pay"):
            self.assertNotIn(("src/app.zig::go", target), pending)
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertFalse(
            {e for e in edges if e[1] == "go" and e[3] in ("Wallet.pay", "Other.pay")}
        )


class ZigArrayListReceiverTests(unittest.TestCase):
    def test_arraylist_param_items_index_and_for(self):
        src = 'const std = @import("std");\n' + WALLET + (
            "pub fn go(list: std.ArrayList(*Wallet)) void {\n"
            "    list.items[0].pay();\n"
            "    for (list.items) |w| { w.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_arraylist_local_init_and_unmanaged(self):
        src = 'const std = @import("std");\n' + WALLET + (
            "pub fn go(alloc: Allocator) void {\n"
            "    const l = std.ArrayList(*Wallet).init(alloc);\n"
            "    l.items[0].pay();\n"
            "    for (l.items) |w| { w.pay(); }\n"
            "    const u = std.ArrayListUnmanaged(*Wallet){};\n"
            "    u.items[0].pay();\n"
            "    for (u.items) |w| { w.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_arraylist_typed_local_and_new_style_single_param(self):
        src = 'const std = @import("std");\n' + WALLET + (
            "pub fn go(alloc: Allocator) void {\n"
            "    var l: std.ArrayList(*Wallet) = undefined;\n"
            "    l.items[0].pay();\n"
            "    const n = ArrayList(*Wallet).init(alloc);\n"
            "    for (n.items) |w| { w.pay(); }\n"
            "}\n"
        )
        self.assertIn(("src/app.zig::go", "Wallet.pay"), _pending(src))

    def test_arraylist_field_receiver(self):
        src = 'const std = @import("std");\n' + WALLET + (
            "const App = struct {\n"
            "    list: std.ArrayList(*Wallet),\n"
            "    pub fn go(self: *App) void {\n"
            "        self.list.items[0].pay();\n"
            "        for (self.list.items) |w| { w.pay(); }\n"
            "    }\n"
            "};\n"
        )
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertIn(("zig/a.zig", "App.go", "zig/a.zig", "Wallet.pay"), edges)

    def test_negative_unknown_arraylist_element_does_not_guess(self):
        src = 'const std = @import("std");\n' + WALLET + OTHER + (
            "pub fn go(list: std.ArrayList(*Unknown), bytes: std.ArrayList(u8)) void {\n"
            "    list.items[0].pay();\n"
            "    for (list.items) |w| { w.pay(); }\n"
            "    bytes.items[0].pay();\n"
            "    for (bytes.items) |b| { b.pay(); }\n"
            "}\n"
        )
        pending = _pending(src)
        for target in ("Wallet.pay", "Other.pay", "u8.pay"):
            self.assertNotIn(("src/app.zig::go", target), pending)
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertFalse(
            {e for e in edges if e[1] == "go" and e[3] in ("Wallet.pay", "Other.pay")}
        )

    def test_arraylist_construction_not_emitted_as_call(self):
        src = 'const std = @import("std");\n' + WALLET + (
            "pub fn go(alloc: Allocator) void {\n"
            "    const l = std.ArrayList(*Wallet).init(alloc);\n"
            "    _ = l;\n"
            "}\n"
        )
        pending = _pending(src)
        self.assertNotIn(("src/app.zig::go", "ArrayList"), pending)
        self.assertNotIn(("src/app.zig::go", "std.ArrayList"), pending)


class ZigBaselineReceiverTests(unittest.TestCase):
    def test_plain_pointer_param_and_self_field_unchanged(self):
        src = WALLET + (
            "const App = struct {\n"
            "    wallet: Wallet,\n"
            "    pub fn go(self: *App) void { self.wallet.pay(); }\n"
            "};\n"
            "pub fn run(w: *Wallet) void { w.pay(); }\n"
        )
        edges, _ = _build_index({"zig/a.zig": src})
        self.assertIn(("zig/a.zig", "App.go", "zig/a.zig", "Wallet.pay"), edges)
        self.assertIn(("zig/a.zig", "run", "zig/a.zig", "Wallet.pay"), edges)

    def test_optional_capture_does_not_leak_past_scope(self):
        src = WALLET + OTHER + (
            "pub fn go(w: ?*Wallet, o: ?*Other) void {\n"
            "    if (w) |x| { x.pay(); }\n"
            "    x.pay();\n"
            "}\n"
        )
        pending = _pending(src)
        self.assertIn(("src/app.zig::go", "Wallet.pay"), pending)
        self.assertNotIn(("src/app.zig::go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
