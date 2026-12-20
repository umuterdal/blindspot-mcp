"""Regression tests for Lua chained colon calls and method return types.

- ``b:get():pay()`` walks ``Box.get``'s declared return type (``Wallet``)
  so ``pay`` resolves to ``Wallet.pay``; same for field receivers
  (``self.box:get():pay()`` / ``app.box:get():pay()``) and local
  assignments (``local w = b:get(); w:pay()``).
- Unknown receivers/chains do not guess.
"""

import os
import sqlite3
import tempfile
import unittest

from blindspot.indexing.strategies.fallback_strategy import FallbackParsingStrategy


def _pending(content):
    _symbols, file_info = FallbackParsingStrategy("lua").parse_file(
        "lua/sample.lua", content
    )
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


def _build_edges(content):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        path = os.path.join(tmp.name, "lua/a.lua")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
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


_HEADER = (
    "local Wallet = {}\n"
    "function Wallet.new() return setmetatable({}, {__index = Wallet}) end\n"
    "function Wallet:pay() end\n"
    "local Other = {}\n"
    "function Other.new() return setmetatable({}, {__index = Other}) end\n"
    "function Other:pay() end\n"
    "local Box = {}\n"
    "function Box.new() return setmetatable({}, {__index = Box}) end\n"
    "function Box:get() return Wallet.new() end\n"
    "local App = {}\n"
    "function App.new() return setmetatable({box = Box.new()}, {__index = App}) end\n"
)


class LuaChainedColonCallTests(unittest.TestCase):
    def test_toplevel_chain(self):
        pending = _pending(_HEADER + "local b = Box.new()\nb:get():pay()\n")
        self.assertIn(("__file_scope__", "Box.get"), pending)
        self.assertIn(("__file_scope__", "Wallet.pay"), pending)

    def test_self_field_chain(self):
        pending = _pending(
            _HEADER + "function App:go()\n  self.box:get():pay()\nend\n"
        )
        self.assertIn(("App.go", "Box.get"), pending)
        self.assertIn(("App.go", "Wallet.pay"), pending)

    def test_local_ctor_field_chain_sqlite_edge(self):
        edges = _build_edges(
            _HEADER
            + "function App:go()\n"
              "  local app = App.new()\n"
              "  app.box:get():pay()\n"
              "end\n"
        )
        self.assertIn(("lua/a.lua", "App.go", "lua/a.lua", "Wallet.pay"), edges)
        self.assertIn(("lua/a.lua", "App.go", "lua/a.lua", "Box.get"), edges)

    def test_local_assignment_from_call(self):
        pending = _pending(
            _HEADER + "local b = Box.new()\nlocal w = b:get()\nw:pay()\n"
        )
        self.assertIn(("__file_scope__", "Wallet.pay"), pending)

    def test_unknown_chain_does_not_guess(self):
        pending = _pending(
            _HEADER + "function App:go(x)\n  x:get():pay()\nend\n"
        )
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
