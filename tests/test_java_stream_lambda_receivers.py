"""Regression tests for Java stream/lambda receiver chains.

`hs.stream().map(h -> h.wallet()).forEach(w -> w.pay())` binds `h` from the
stream element type, then propagates the lambda body's return type
(`Holder.wallet` -> `Wallet`) to the mapped stream so `w` types as `Wallet`.
JDK stream/collection method names never leak into pending calls, and
unknown/ambiguous element types do not guess.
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
                (r[0].split("::")[-1], r[1])
                for r in conn.execute("SELECT caller, called FROM pending_calls")
            }
        return edges, pending
    finally:
        tmp.cleanup()


_HOLDERS = """import java.util.*;

class Wallet { void pay() {} }
class Other { void pay() {} }
class Holder { Wallet wallet() { return new Wallet(); } }
"""


class JavaStreamLambdaReceiverTests(unittest.TestCase):
    def test_stream_map_lambda_return_type_flows_to_for_each(self):
        edges, pending = _build({
            "java/A.java": _HOLDERS + """
class App {
    void go(List<Holder> hs) {
        hs.stream().map(h -> h.wallet()).forEach(w -> w.pay());
    }
}
""",
        })
        self.assertIn(
            ("java/A.java", "App.go", "java/A.java", "Wallet.pay"), edges
        )
        self.assertIn(
            ("java/A.java", "App.go", "java/A.java", "Holder.wallet"), edges
        )
        self.assertNotIn(
            ("java/A.java", "App.go", "java/A.java", "Other.pay"), edges
        )

    def test_jdk_stream_methods_are_not_pending(self):
        _edges, pending = _build({
            "java/A.java": _HOLDERS + """
class App {
    void go(List<Holder> hs) {
        hs.stream().map(h -> h.wallet()).forEach(w -> w.pay());
    }
}
""",
        })
        for jdk in ("List.stream", "Stream.map", "Stream.forEach"):
            self.assertNotIn(("App.go", jdk), pending)

    def test_filter_keeps_element_type(self):
        edges, _ = _build({
            "java/A.java": _HOLDERS + """
class App {
    void go(List<Wallet> ws) {
        ws.stream().filter(w -> w != null).forEach(w -> w.pay());
    }
}
""",
        })
        self.assertIn(
            ("java/A.java", "App.go", "java/A.java", "Wallet.pay"), edges
        )

    def test_find_first_if_present_chain(self):
        edges, _ = _build({
            "java/A.java": _HOLDERS + """
class App {
    void go(List<Holder> hs) {
        hs.stream().map(h -> h.wallet()).findFirst().ifPresent(w -> w.pay());
    }
}
""",
        })
        self.assertIn(
            ("java/A.java", "App.go", "java/A.java", "Wallet.pay"), edges
        )

    def test_unknown_element_type_does_not_guess(self):
        _edges, pending = _build({
            "java/A.java": """import java.util.*;

class Wallet { void pay() {} }
class Other { void pay() {} }
class App {
    void go(List<?> xs) {
        xs.stream().map(x -> x).forEach(w -> w.pay());
    }
}
""",
        })
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "Other.pay"), pending)


if __name__ == "__main__":
    unittest.main()
