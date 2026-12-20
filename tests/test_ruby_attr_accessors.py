"""Regression tests for Ruby ``attr_accessor``/``attr_reader``/``attr_writer``.

Ruby's attribute macros synthesize accessor methods; indexing them makes
receiver calls (``user.name``, ``user.name = x``) resolve to the declaring
class instead of vanishing.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build(files):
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
            symbols = conn.execute(
                """
                SELECT s.short_name, s.symbol_id, s.type, f.path
                FROM symbols s JOIN files f ON f.id = s.file_id
                WHERE f.path LIKE '%user.rb'
                """
            ).fetchall()
            edges = conn.execute(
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
        return {tuple(r[:3]) for r in symbols}, {tuple(e) for e in edges}
    finally:
        tmp.cleanup()


class RubyAttrAccessorTests(unittest.TestCase):
    def test_accessor_macros_create_method_symbols(self):
        symbols, _ = _build({
            "lib/user.rb": (
                "class User\n"
                "  attr_accessor :name, :age\n"
                "  attr_reader :email\n"
                "  attr_writer :token\n"
                "end\n"
            ),
        })
        names = {short for short, _q, _t in symbols}
        self.assertIn("User.name", names)
        self.assertIn("User.name=", names)
        self.assertIn("User.age", names)
        self.assertIn("User.age=", names)
        self.assertIn("User.email", names)
        self.assertIn("User.token=", names)
        # attr_reader creates no writer; attr_writer creates no reader.
        self.assertNotIn("User.email=", names)
        self.assertNotIn("User.token", names)

    def test_receiver_calls_resolve_to_accessors(self):
        _, edges = _build({
            "lib/user.rb": (
                "class User\n"
                "  attr_accessor :name\n"
                "  attr_reader :email\n"
                "  attr_writer :token\n"
                "end\n"
            ),
            "lib/run.rb": (
                "require_relative 'user'\n"
                "u = User.new\n"
                "u.name = 'Ada'\n"
                "u.token = 1\n"
                "puts u.name\n"
                "puts u.email\n"
            ),
        })
        self.assertIn(("lib/run.rb", "__file_scope__", "lib/user.rb", "User.name="), edges)
        self.assertIn(("lib/run.rb", "__file_scope__", "lib/user.rb", "User.token="), edges)
        self.assertIn(("lib/run.rb", "__file_scope__", "lib/user.rb", "User.name"), edges)
        self.assertIn(("lib/run.rb", "__file_scope__", "lib/user.rb", "User.email"), edges)

    def test_self_accessor_call_inside_method(self):
        _, edges = _build({
            "lib/user.rb": (
                "class User\n"
                "  attr_accessor :name\n"
                "  def label\n"
                "    self.name = 'x'\n"
                "    name\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/user.rb", "User.label", "lib/user.rb", "User.name="), edges)
        self.assertIn(("lib/user.rb", "User.label", "lib/user.rb", "User.name"), edges)

    def test_explicit_attr_method_declaration_not_duplicated(self):
        symbols, _ = _build({
            "lib/user.rb": (
                "class User\n"
                "  attr_accessor :name\n"
                "  def name\n"
                "    @name\n"
                "  end\n"
                "end\n"
            ),
        })
        matches = [s for s in symbols if s[0] == "User.name"]
        self.assertEqual(len(matches), 1)


if __name__ == "__main__":
    unittest.main()
