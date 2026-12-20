"""Regression tests for object-literal JavaScript prototype method indexing.

- ``Object.assign(Money.prototype, { charge: fn, refund(x) {} })`` registers
  ``Money.charge`` / ``Money.refund`` as method symbols.
- ``Money.prototype = { charge(x) {}, pay: fn }`` registers method symbols.
- Non-prototype targets (``Object.assign(Other, {...})``, non-literal RHS)
  must not produce method symbols; non-function properties are skipped.
- Calls on instances resolve to the generated ``Class.method`` symbols.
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
            edges = {
                (r[0], r[1], r[2], r[3])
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
            symbols = set(
                conn.execute(
                    """
                    SELECT f.path, s.short_name, s.type
                    FROM symbols s JOIN files f ON f.id = s.file_id
                    """
                ).fetchall()
            )
        return edges, symbols
    finally:
        tmp.cleanup()


class JSPrototypeAssignTests(unittest.TestCase):
    def test_object_assign_registers_function_and_shorthand_methods(self):
        edges, symbols = _build({
            "js/money.js": """
                function Money(v) { this.v = v; }
                Object.assign(Money.prototype, {
                  charge: function (x) { return x; },
                  refund(x) { return x; },
                  rate: 0.5,
                  constructor: function () {},
                });
                var m = new Money(1);
                m.charge(2);
            """,
        })
        self.assertIn(("js/money.js", "Money.charge", "method"), symbols)
        self.assertIn(("js/money.js", "Money.refund", "method"), symbols)
        self.assertNotIn(("js/money.js", "Money.rate", "method"), symbols)
        self.assertNotIn(("js/money.js", "Money.constructor", "method"), symbols)
        self.assertIn(
            ("js/money.js", "__file_scope__", "js/money.js", "Money.charge"),
            edges,
        )

    def test_prototype_literal_assignment_registers_methods(self):
        edges, symbols = _build({
            "js/legacy.js": """
                function Money(v) { this.v = v; }
                Money.prototype = {
                  charge(x) { return x; },
                  pay: function () { return 1; },
                  rate: 0.5,
                };
                var m = new Money(1);
                m.pay();
            """,
        })
        self.assertIn(("js/legacy.js", "Money.charge", "method"), symbols)
        self.assertIn(("js/legacy.js", "Money.pay", "method"), symbols)
        self.assertNotIn(("js/legacy.js", "Money.rate", "method"), symbols)
        self.assertIn(
            ("js/legacy.js", "__file_scope__", "js/legacy.js", "Money.pay"),
            edges,
        )

    def test_object_assign_non_prototype_target_registers_nothing(self):
        _, symbols = _build({
            "js/util.js": """
                Object.assign(Other, {
                  charge: function (x) { return x; },
                  refund(x) { return x; },
                });
                const proto = { charge() {} };
                Object.assign(Foo.prototype, proto);
            """,
        })
        names = {name for path, name, _ in symbols if path == "js/util.js"}
        self.assertNotIn("Other.charge", names)
        self.assertNotIn("Other.refund", names)
        self.assertNotIn("Foo.charge", names)

    def test_instance_call_resolves_to_object_assign_method(self):
        edges, symbols = _build({
            "js/lib.js": """
                function Money(v) { this.v = v; }
                Object.assign(Money.prototype, {
                  charge: function (x) { return x; },
                });
            """,
            "js/use.js": """
                const m = new Money(1);
                m.charge(2);
            """,
        })
        self.assertIn(("js/lib.js", "Money.charge", "method"), symbols)
        self.assertIn(
            ("js/use.js", "__file_scope__", "js/lib.js", "Money.charge"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
