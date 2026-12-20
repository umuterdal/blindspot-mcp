"""Regression tests for fallback-language top-level and typed calls.

- Shell scripts source a lib and invoke functions at top level; the call
  must be attributed to a synthetic ``__file_scope__`` caller so cross-file
  refs appear.
- Lua ``function M:charge()`` normalizes to ``M.charge`` and ``m:charge()``
  on a typed local (``local m = Money.new()``) resolves to ``Money.charge``.
- Swift free calls inside function bodies and at top level produce edges.
- A same-name symbol in an unrelated language must not shadow a valid
  same-language suffix match.
"""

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


class FallbackToplevelCallTests(unittest.TestCase):
    def test_shell_toplevel_call_resolves_cross_file(self):
        edges, symbols = _build_edges({
            "sh/lib.sh": "charge() {\n  echo \"$1\"\n}\n",
            "sh/main.sh": "#!/bin/sh\n. ./lib.sh\ncharge 5\n",
        })
        self.assertIn(("sh/main.sh", "__file_scope__", "sh/lib.sh", "charge"), edges)
        # The synthetic caller is not a real function symbol.
        self.assertNotIn("__file_scope__", {s[1] for s in symbols if s[0] == "sh/lib.sh"})

    def test_shell_function_body_call_still_attributed_to_function(self):
        edges, _ = _build_edges({
            "sh/lib.sh": "charge() {\n  echo \"$1\"\n}\n",
            "sh/app.sh": "#!/bin/sh\nrun() {\n  charge 1\n}\n",
        })
        self.assertIn(("sh/app.sh", "run", "sh/lib.sh", "charge"), edges)
        self.assertNotIn(("sh/app.sh", "__file_scope__", "sh/lib.sh", "charge"), edges)

    def test_lua_colon_method_normalized_and_typed_receiver(self):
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

    def test_swift_body_and_toplevel_helper_calls(self):
        edges, _ = _build_edges({
            "swift/A.swift": (
                "func helper() -> Int { return 1 }\n"
                "func total() -> Int {\n    return helper()\n}\n"
                "let x = helper()\n"
            ),
        })
        self.assertIn(("swift/A.swift", "total", "swift/A.swift", "helper"), edges)
        self.assertIn(("swift/A.swift", "__file_scope__", "swift/A.swift", "helper"), edges)

    def test_unrelated_language_does_not_shadow_valid_suffix_match(self):
        edges, _ = _build_edges({
            "scala/Billing.scala": (
                "package app\n\nobject Billing {\n  def charge(x: Int): Int = x\n}\n"
            ),
            "scala/Main.scala": (
                "package app\n\nobject Main {\n  def run(): Int = {\n"
                "    Billing.charge(1)\n  }\n}\n"
            ),
            "sh/lib.sh": "charge() {\n  echo \"$1\"\n}\n",
        })
        self.assertIn(
            ("scala/Main.scala", "Main.run", "scala/Billing.scala", "Billing.charge"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
