"""Regression tests for Ruby mixin and superclass bare-call resolution.

A bare call inside a class method resolves to the enclosing class's own
method first, then to a single included/prepended mixin or declared
superclass — even when that target lives in another file and another
class defines a method with the same name.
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
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


class RubyMixinResolutionTests(unittest.TestCase):
    def test_included_mixin_method_resolves_cross_file(self):
        edges = _build_edges({
            "lib/helpers.rb": "module Helpers\n  def charge(x)\n    x\n  end\nend\n",
            "lib/other.rb": "class Other\n  def charge(x)\n    x * 2\n  end\nend\n",
            "lib/pricing.rb": (
                "class Pricing\n"
                "  include Helpers\n"
                "  def run(x)\n"
                "    charge(x)\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/pricing.rb", "Pricing.run", "lib/helpers.rb", "Helpers.charge"), edges)
        self.assertNotIn(("lib/pricing.rb", "Pricing.run", "lib/other.rb", "Other.charge"), edges)

    def test_own_method_wins_over_included_mixin(self):
        edges = _build_edges({
            "lib/helpers.rb": "module Helpers\n  def charge(x)\n    x\n  end\nend\n",
            "lib/pricing.rb": (
                "class Pricing\n"
                "  include Helpers\n"
                "  def charge(x)\n"
                "    x * 3\n"
                "  end\n"
                "  def run(x)\n"
                "    charge(x)\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/pricing.rb", "Pricing.run", "lib/pricing.rb", "Pricing.charge"), edges)
        self.assertNotIn(("lib/pricing.rb", "Pricing.run", "lib/helpers.rb", "Helpers.charge"), edges)

    def test_superclass_method_resolves_cross_file(self):
        edges = _build_edges({
            "lib/base.rb": "class Base\n  def charge(x)\n    x\n  end\nend\n",
            "lib/other.rb": "class Other\n  def charge(x)\n    x * 2\n  end\nend\n",
            "lib/sub.rb": (
                "class Sub < Base\n"
                "  def run(x)\n"
                "    charge(x)\n"
                "  end\n"
                "end\n"
            ),
        })
        self.assertIn(("lib/sub.rb", "Sub.run", "lib/base.rb", "Base.charge"), edges)
        self.assertNotIn(("lib/sub.rb", "Sub.run", "lib/other.rb", "Other.charge"), edges)

    def test_two_mixins_with_same_method_do_not_guess(self):
        edges = _build_edges({
            "lib/a.rb": "module A\n  def share(x)\n    x\n  end\nend\n",
            "lib/b.rb": "module B\n  def share(x)\n    x * 2\n  end\nend\n",
            "lib/pricing.rb": (
                "class Pricing\n"
                "  include A\n"
                "  include B\n"
                "  def run(x)\n"
                "    share(x)\n"
                "  end\n"
                "end\n"
            ),
        })
        targets = {e[2] for e in edges if e[1] == "Pricing.run"}
        self.assertNotIn("lib/a.rb", targets)
        self.assertNotIn("lib/b.rb", targets)


if __name__ == "__main__":
    unittest.main()
