"""Regression tests for Java generic collection receiver typing.

`List<Wallet> list; var w = list.get(0); w.pay()` and
`for (var x : list) { x.pay(); }` resolve to `Wallet.pay`; maps expose their
value type; raw / wildcard / Object-typed containers never guess.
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


PAYABLE = """import java.util.*;

public class Wallet { public void pay() {} }
class Other { public void pay() {} }
"""


class JavaCollectionReceiverTests(unittest.TestCase):
    def test_list_field_var_get_resolves_element_type(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    private List<Wallet> list = new ArrayList<>();
                    public void go() {
                        var w = list.get(0);
                        w.pay();
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)
        self.assertNotIn(("src/App.java", "App.go", "src/Wallet.java", "Other.pay"), edges)

    def test_enhanced_for_var_iterates_element_type(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    private ArrayList<Wallet> list = new ArrayList<Wallet>();
                    public void go() {
                        for (var x : list) { x.pay(); }
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)
        self.assertNotIn(("src/App.java", "App.go", "src/Wallet.java", "Other.pay"), edges)

    def test_parameter_list_with_typed_enhanced_for(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    public void go(List<Wallet> items) {
                        for (Wallet x : items) { x.pay(); }
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)
        self.assertNotIn(("src/App.java", "App.go", "src/Wallet.java", "Other.pay"), edges)

    def test_parameter_collection_var_for_loop(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    public void go(Collection<Wallet> items) {
                        for (var x : items) { x.pay(); }
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)

    def test_map_value_type_get(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    private Map<String, Wallet> map = new HashMap<>();
                    public void go() {
                        var w = map.get("k");
                        w.pay();
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)
        self.assertNotIn(("src/App.java", "App.go", "src/Wallet.java", "Other.pay"), edges)

    def test_map_parameter_value_with_get_or_default(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    public void go(Map<String, Wallet> map) {
                        var w = map.getOrDefault("k", null);
                        w.pay();
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)

    def test_raw_wildcard_and_object_containers_do_not_guess(self):
        for decl in ("List list", "List<?> list", "List<Object> list"):
            with self.subTest(decl=decl):
                edges, _ = _build({
                    "src/Wallet.java": PAYABLE,
                    "src/App.java": f"""
                        import java.util.*;
                        public class App {{
                            public void go() {{
                                {decl} = new ArrayList<>();
                                var w = list.get(0);
                                w.pay();
                                for (var x : list) {{ x.pay(); }}
                            }}
                        }}
                    """,
                })
                self.assertNotIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)
                self.assertNotIn(("src/App.java", "App.go", "src/Wallet.java", "Other.pay"), edges)

    def test_iterable_field_and_direct_chain(self):
        edges, _ = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    private Iterable<Wallet> items = new ArrayList<>();
                    public void go() {
                        for (var x : items) { x.pay(); }
                        other().get(0).pay();
                    }
                    private List<Wallet> other() { return new ArrayList<>(); }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.go", "src/Wallet.java", "Wallet.pay"), edges)
        # The chain's inner `get` must not invent a Wallet receiver on the
        # inner call's own pending target; the outer member resolves properly.

    def test_chained_list_get_does_not_emit_pending_inner_call(self):
        edges, pending = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    public void run(List<Wallet> items) {
                        items.get(0).pay();
                        items.getFirst().pay();
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.run", "src/Wallet.java", "Wallet.pay"), edges)
        caller = "src/App.java::App.run"
        self.assertIn((caller, "Wallet.pay"), pending)
        self.assertNotIn((caller, "List.get"), pending)
        self.assertNotIn((caller, "List.getFirst"), pending)
        self.assertNotIn((caller, "get"), pending)
        self.assertNotIn((caller, "getFirst"), pending)

    def test_chained_map_get_does_not_emit_pending_inner_call(self):
        edges, pending = _build({
            "src/Wallet.java": PAYABLE,
            "src/App.java": """
                import java.util.*;
                public class App {
                    public void run(Map<String, Wallet> map, String k) {
                        map.get(k).pay();
                        map.getOrDefault(k, null).pay();
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.run", "src/Wallet.java", "Wallet.pay"), edges)
        caller = "src/App.java::App.run"
        self.assertIn((caller, "Wallet.pay"), pending)
        self.assertNotIn((caller, "Map.get"), pending)
        self.assertNotIn((caller, "Map.getOrDefault"), pending)
        self.assertNotIn((caller, "get"), pending)
        self.assertNotIn((caller, "getOrDefault"), pending)

    def test_user_defined_get_still_emits_pending_edge(self):
        edges, pending = _build({
            "src/Holder.java": """
                public class Holder {
                    public int get(int i) { return i; }
                }
            """,
            "src/App.java": """
                public class App {
                    public void run(Holder h) {
                        h.get(0);
                    }
                }
            """,
        })
        self.assertIn(("src/App.java", "App.run", "src/Holder.java", "Holder.get"), edges)
        caller = "src/App.java::App.run"
        self.assertIn((caller, "Holder.get"), pending)

    def test_cross_file_wallet(self):
        edges, pending = _build({
            "src/model/Wallet.java": """
                package model;
                public class Wallet { public void pay() {} }
            """,
            "src/app/Main.java": """
                package app;
                import java.util.*;
                import model.Wallet;
                public class Main {
                    private List<Wallet> wallets = new ArrayList<>();
                    public void run() {
                        var w = wallets.get(0);
                        w.pay();
                    }
                }
            """,
        })
        self.assertIn(("src/app/Main.java", "Main.run", "src/model/Wallet.java", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
