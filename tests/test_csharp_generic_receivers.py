"""Regression tests for C# generic class fields and generic method returns.

``var b = new Box<Wallet>(); b.Value.Pay()`` must substitute ``T`` with
``Wallet`` and bind ``Wallet.Pay``. ``var x = Get<Wallet>(w); x.Pay()``
must infer ``Wallet`` from the explicit type argument (including member
calls and chains). Unknown/unbound type parameters must never guess.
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


WALLETS = """namespace App {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
  public class Box<T> { public T Value; }
  public class App {
"""


class CSharpGenericReceiverTests(unittest.TestCase):
    def test_new_generic_class_field_resolves(self):
        edges, _pending = _build({
            "cs/A.cs": WALLETS + """
    void Go() {
      var b = new Box<Wallet>();
      b.Value.Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)

    def test_generic_class_param_field_resolves(self):
        edges, _pending = _build({
            "cs/A.cs": WALLETS + """
    void Go(Box<Wallet> b) {
      b.Value.Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)

    def test_var_from_generic_field_infers_type(self):
        edges, _pending = _build({
            "cs/A.cs": WALLETS + """
    void Go() {
      var b = new Box<Wallet>();
      var w = b.Value;
      w.Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)

    def test_nested_generic_collection_field_resolves(self):
        edges, _pending = _build({
            "cs/A.cs": """using System.Collections.Generic;
namespace App {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
  public class Box<T> { public List<T> Items; }
  public class App {
    void Go() {
      var b = new Box<Wallet>();
      b.Items.First().Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)

    def test_unbound_generic_field_does_not_guess(self):
        edges, _pending = _build({
            "cs/A.cs": WALLETS + """
    void Go(Box b) {
      b.Value.Pay();
    }
    void FromThis(Box b) {
      b.Value.Pay();
    }
  }
  public class Holder<T> {
    public T Value;
    void PayIt() { Value.Pay(); }
  }
}
""",
        })
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.Holder.PayIt", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.Holder.PayIt", "cs/A.cs", "App.Other.Pay"), edges)

    def test_generic_method_explicit_type_arg_types_var(self):
        edges, pending = _build({
            "cs/A.cs": """namespace App {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
  public class App {
    T Get<T>(T x) => x;
    void Go(Wallet w) {
      var x = Get<Wallet>(w);
      x.Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)
        caller = "cs/A.cs::App.App.Go"
        self.assertIn((caller, "App.Wallet.Pay"), pending)

    def test_member_generic_method_explicit_type_arg(self):
        edges, pending = _build({
            "cs/A.cs": """namespace App {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
  public class Repo {
    public T Get<T>(T x) => x;
  }
  public class App {
    void Go(Repo r, Wallet w) {
      var x = r.Get<Wallet>(w);
      x.Pay();
      r.Get<Wallet>(w).Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)
        caller = "cs/A.cs::App.App.Go"
        self.assertNotIn((caller, "Repo.Get<Wallet>"), pending)
        self.assertIn((caller, "App.Repo.Get"), pending)

    def test_generic_method_without_explicit_type_arg_does_not_guess(self):
        edges, pending = _build({
            "cs/A.cs": """namespace App {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
  public class App {
    T Get<T>(T x) => x;
    void Go(Wallet w) {
      var x = Get(w);
      x.Pay();
    }
  }
}
""",
        })
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)
        caller = "cs/A.cs::App.App.Go"
        self.assertNotIn((caller, "T.Pay"), pending)
        self.assertNotIn((caller, "App.Wallet.Pay"), pending)

    def test_wrong_type_arg_count_does_not_guess(self):
        edges, _pending = _build({
            "cs/A.cs": """namespace App {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
  public class App {
    T Get<T, U>(T x, U y) => x;
    void Go(Wallet w) {
      var x = Get<Wallet>(w);
      x.Pay();
    }
  }
}
""",
        })
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Wallet.Pay"), edges)
        self.assertNotIn(("cs/A.cs", "App.App.Go", "cs/A.cs", "App.Other.Pay"), edges)

    def test_cross_file_generic_field_and_method(self):
        edges, pending = _build({
            "cs/Wallet.cs": """namespace App.Models {
  public class Wallet { public void Pay() {} }
  public class Other { public void Pay() {} }
}
""",
            "cs/App.cs": """using App.Models;
namespace App.Web {
  public class Box<T> { public T Value; }
  public class App {
    T Get<T>(T x) => x;
    void FieldGo() {
      var b = new Box<Wallet>();
      b.Value.Pay();
    }
    void MethodGo(Wallet w) {
      var x = Get<Wallet>(w);
      x.Pay();
    }
  }
}
""",
        })
        self.assertIn(("cs/App.cs", "App.Web.App.FieldGo", "cs/Wallet.cs", "App.Models.Wallet.Pay"), edges)
        self.assertIn(("cs/App.cs", "App.Web.App.MethodGo", "cs/Wallet.cs", "App.Models.Wallet.Pay"), edges)
        self.assertNotIn(("cs/App.cs", "App.Web.App.FieldGo", "cs/Wallet.cs", "App.Models.Other.Pay"), edges)
        self.assertNotIn(("cs/App.cs", "App.Web.App.MethodGo", "cs/Wallet.cs", "App.Models.Other.Pay"), edges)
        caller = "cs/App.cs::App.Web.App.MethodGo"
        self.assertIn((caller, "Wallet.Pay"), pending)


if __name__ == "__main__":
    unittest.main()
