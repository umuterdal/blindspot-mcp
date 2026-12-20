"""Regression tests for C# LINQ/collection accessor receiver typing.

``items.First().Pay()`` / ``var w = items.First(); w.Pay()`` on a
``List<Wallet>`` receiver must bind to ``Wallet.Pay``; stdlib accessors
(``First``, ``FirstOrDefault``, ``Single``, ``Last``, ``ElementAt``,
``Dictionary.GetValueOrDefault``) must not emit bogus pending refs such as
``List.First`` or ``__chain__:List.First|Pay``. Raw containers and
user-defined ``First()`` methods must not be guessed away.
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
                for r in conn.execute("SELECT caller, called FROM pending_calls")
            }
        return edges, pending
    finally:
        tmp.cleanup()


WALLETS = """using System.Collections.Generic;

class Wallet { public void Pay() {} }
class Other { public void Pay() {} }
"""


class CSharpLinqReceiverTests(unittest.TestCase):
    def test_chained_linq_accessors_resolve_to_element_type(self):
        edges, pending = _build({
            "Program.cs": WALLETS + """
                using System.Linq;
                class App {
                    void Run(List<Wallet> items) {
                        items.First().Pay();
                        items.FirstOrDefault().Pay();
                        items.Single().Pay();
                        items.Last().Pay();
                        items.ElementAt(0).Pay();
                    }
                }
            """,
        })
        self.assertIn(("Program.cs", "App.Run", "Program.cs", "Wallet.Pay"), edges)
        self.assertNotIn(("Program.cs", "App.Run", "Program.cs", "Other.Pay"), edges)
        caller = "Program.cs::App.Run"
        for bogus in (
            "List.First",
            "List.FirstOrDefault",
            "List.Single",
            "List.Last",
            "List.ElementAt",
            "__chain__:List.First|Pay",
        ):
            self.assertNotIn((caller, bogus), pending)

    def test_var_from_first_infers_element_type(self):
        edges, pending = _build({
            "Program.cs": WALLETS + """
                using System.Linq;
                class App {
                    void Run(List<Wallet> items) {
                        var w = items.First();
                        w.Pay();
                    }
                }
            """,
        })
        self.assertIn(("Program.cs", "App.Run", "Program.cs", "Wallet.Pay"), edges)
        caller = "Program.cs::App.Run"
        self.assertNotIn((caller, "List.First"), pending)
        self.assertIn((caller, "Wallet.Pay"), pending)

    def test_var_from_last_and_single_or_default(self):
        edges, pending = _build({
            "Program.cs": WALLETS + """
                using System.Linq;
                class App {
                    void Run(List<Wallet> items) {
                        var a = items.Last();
                        a.Pay();
                        var b = items.SingleOrDefault();
                        b.Pay();
                    }
                }
            """,
        })
        self.assertIn(("Program.cs", "App.Run", "Program.cs", "Wallet.Pay"), edges)
        self.assertNotIn(("Program.cs", "App.Run", "Program.cs", "Other.Pay"), edges)
        caller = "Program.cs::App.Run"
        self.assertNotIn((caller, "List.Last"), pending)
        self.assertNotIn((caller, "List.SingleOrDefault"), pending)

    def test_dictionary_get_value_or_default_resolves_value_type(self):
        edges, pending = _build({
            "Program.cs": WALLETS + """
                using System.Collections.Generic;
                class App {
                    void Run(Dictionary<string, Wallet> map) {
                        map.GetValueOrDefault("k").Pay();
                        var w = map.GetValueOrDefault("k");
                        w.Pay();
                    }
                }
            """,
        })
        self.assertIn(("Program.cs", "App.Run", "Program.cs", "Wallet.Pay"), edges)
        self.assertNotIn(("Program.cs", "App.Run", "Program.cs", "Other.Pay"), edges)
        caller = "Program.cs::App.Run"
        self.assertNotIn((caller, "Dictionary.GetValueOrDefault"), pending)

    def test_raw_list_without_generic_argument_does_not_guess(self):
        edges, pending = _build({
            "Program.cs": WALLETS + """
                using System.Collections.Generic;
                using System.Linq;
                class App {
                    void Run() {
                        List items = new List();
                        items.First().Pay();
                        var w = items.First();
                        w.Pay();
                    }
                }
            """,
        })
        self.assertNotIn(("Program.cs", "App.Run", "Program.cs", "Wallet.Pay"), edges)
        self.assertNotIn(("Program.cs", "App.Run", "Program.cs", "Other.Pay"), edges)
        caller = "Program.cs::App.Run"
        self.assertNotIn((caller, "List.First"), pending)
        self.assertNotIn((caller, "__chain__:List.First|Pay"), pending)
        self.assertNotIn((caller, "Wallet.Pay"), pending)

    def test_user_defined_first_still_resolves(self):
        edges, pending = _build({
            "Program.cs": WALLETS + """
                class Holder {
                    public Wallet First() { return new Wallet(); }
                }
                class App {
                    void Run(Holder h) {
                        h.First().Pay();
                        var w = h.First();
                        w.Pay();
                    }
                }
            """,
        })
        self.assertIn(("Program.cs", "App.Run", "Program.cs", "Holder.First"), edges)
        self.assertIn(("Program.cs", "App.Run", "Program.cs", "Wallet.Pay"), edges)
        caller = "Program.cs::App.Run"
        self.assertIn((caller, "Holder.First"), pending)

    def test_cross_file_wallet_via_first(self):
        edges, pending = _build({
            "Wallet.cs": """
                public class Wallet { public void Pay() {} }
            """,
            "Program.cs": """
                using System.Collections.Generic;
                using System.Linq;
                class App {
                    void Run(List<Wallet> items) {
                        items.First().Pay();
                    }
                }
            """,
        })
        self.assertIn(("Program.cs", "App.Run", "Wallet.cs", "Wallet.Pay"), edges)
        caller = "Program.cs::App.Run"
        self.assertNotIn((caller, "List.First"), pending)


if __name__ == "__main__":
    unittest.main()
