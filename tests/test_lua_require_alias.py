"""Lua ``require`` module alias resolution tests."""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(textwrap.dedent(content).lstrip("\n"))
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
            symbols = conn.execute(
                """
                SELECT f.path, s.short_name, s.type
                FROM symbols s JOIN files f ON f.id = s.file_id
                """
            ).fetchall()
        return {(r[0], r[1], r[2], r[3]) for r in rows}, set(symbols)
    finally:
        tmp.cleanup()


MODULE_LUA = (
    "local M = {}\n"
    "function M.charge(x) return x end\n"
    "function M:refund(x) return x end\n"
    "return M\n"
)


class LuaRequireAliasTests(unittest.TestCase):
    def test_require_single_quote_alias_member_call(self):
        edges, symbols = _build_edges({
            "lua/a.lua": MODULE_LUA,
            "lua/b.lua": (
                "local a = require('a')\n"
                "a.charge(1)\n"
            ),
        })
        self.assertIn(("lua/a.lua", "M.charge", "method"), symbols)
        self.assertIn(("lua/a.lua", "M.refund", "method"), symbols)
        self.assertIn(
            ("lua/b.lua", "__file_scope__", "lua/a.lua", "M.charge"), edges
        )

    def test_require_alias_chain_colon_call(self):
        edges, _ = _build_edges({
            "lua/a.lua": MODULE_LUA,
            "lua/b.lua": (
                "local a = require('a')\n"
                "local m = a\n"
                "m:refund(2)\n"
            ),
        })
        self.assertIn(
            ("lua/b.lua", "__file_scope__", "lua/a.lua", "M.refund"), edges
        )

    def test_require_double_quote_and_no_parens(self):
        edges, _ = _build_edges({
            "lua/a.lua": MODULE_LUA,
            "lua/b.lua": (
                "local a = require \"a\"\n"
                "a.charge(1)\n"
            ),
        })
        self.assertIn(
            ("lua/b.lua", "__file_scope__", "lua/a.lua", "M.charge"), edges
        )

    def test_local_ctor_colon_call_still_resolves(self):
        edges, symbols = _build_edges({
            "lua/money.lua": (
                "local Money = {}\n"
                "function Money:charge(x)\n  return x\nend\n"
                "function Money.new()\n"
                "  return setmetatable({}, {__index = Money})\n"
                "end\n"
                "return Money\n"
            ),
            "lua/main.lua": (
                "local Money = require(\"money\")\n"
                "local m = Money.new()\n"
                "local x = m:charge(1)\n"
            ),
        })
        self.assertIn(("lua/money.lua", "Money.charge", "method"), symbols)
        self.assertIn(
            ("lua/main.lua", "__file_scope__", "lua/money.lua", "Money.charge"), edges
        )
        self.assertIn(
            ("lua/main.lua", "__file_scope__", "lua/money.lua", "Money.new"), edges
        )

    def test_unknown_require_alias_creates_no_edge(self):
        edges, _ = _build_edges({
            "lua/b.lua": (
                "local x = require('unknown')\n"
                "x.foo()\n"
            ),
        })
        self.assertEqual(set(), edges)


if __name__ == "__main__":
    unittest.main()
