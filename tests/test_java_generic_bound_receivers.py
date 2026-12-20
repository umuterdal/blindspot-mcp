"""Regression tests for Java generic type-parameter bound receivers.

`class Repo<T extends Wallet> { void go(T w) { w.pay(); } }` and
`<T extends Wallet> void go(T w)` resolve the receiver to the declared
bound (`Wallet.pay`). Unbounded parameters and non-class bounds
(interfaces, generic/intersection/unknown bounds) never guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _build(files):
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
                    SELECT sc.path, s_caller.short_name, cl.path, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    JOIN files sc ON sc.id = s_caller.file_id
                    JOIN files cl ON cl.id = s_called.file_id
                    """
                ).fetchall()
            }
            pending = {
                (r[0], r[1])
                for r in conn.execute("SELECT caller, called FROM pending_calls")
            }
        return edges, pending
    finally:
        tmp.cleanup()


_BASE = """class Wallet { void pay() {} }
class Other { void pay() {} }
interface Payer { void pay(); }
"""


class JavaGenericBoundReceiverTests(unittest.TestCase):
    def test_class_type_parameter_bound(self):
        edges, pending = _build({
            "java/A.java": _BASE + """
class Repo<T extends Wallet> {
    void go(T w) { w.pay(); }
}
""",
        })
        self.assertIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)
        self.assertIn(("java/A.java::Repo.go", "Wallet.pay"), pending)
        self.assertNotIn(("java/A.java::Repo.go", "T.pay"), pending)

    def test_method_type_parameter_bound(self):
        edges, _ = _build({
            "java/A.java": _BASE + """
class Repo {
    <T extends Wallet> void go(T w) { w.pay(); }
}
""",
        })
        self.assertIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)

    def test_multiple_bounds_resolve_independently(self):
        edges, _ = _build({
            "java/A.java": _BASE + """
class Repo<A extends Wallet, B extends Other> {
    void go(A a, B b) { a.pay(); b.pay(); }
}
""",
        })
        self.assertIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)

    def test_unbounded_and_unknown_bounds_do_not_guess(self):
        edges, _ = _build({
            "java/A.java": _BASE + """
class Repo<T> {
    void go(T w) { w.pay(); }
}
class Repo2<T extends Missing> {
    void go(T w) { w.pay(); }
}
""",
        })
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo2.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo2.go", "java/A.java", "Other.pay"), edges)

    def test_interface_bound_does_not_guess(self):
        edges, _ = _build({
            "java/A.java": _BASE + """
class Repo<T extends Payer> {
    void go(T w) { w.pay(); }
}
""",
        })
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Payer.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)

    def test_generic_and_intersection_bounds_do_not_guess(self):
        edges, _ = _build({
            "java/A.java": _BASE + """
class Repo<T extends Comparable<T>> {
    void go(T w) { w.pay(); }
}
class Repo2<T extends Wallet & Payer> {
    void go(T w) { w.pay(); }
}
""",
        })
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo2.go", "java/A.java", "Wallet.pay"), edges)

    def test_method_bound_shadows_outer_class_bound(self):
        edges, _ = _build({
            "java/A.java": _BASE + """
class Repo<T extends Wallet> {
    <T> void go(T w) { w.pay(); }
}
""",
        })
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Wallet.pay"), edges)
        self.assertNotIn(("java/A.java", "Repo.go", "java/A.java", "Other.pay"), edges)


if __name__ == "__main__":
    unittest.main()
