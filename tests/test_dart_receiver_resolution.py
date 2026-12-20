"""Regression tests for Dart receiver typing and intra-class call attribution.

- ``this.pay()`` and bare ``pay()`` inside ``class Wallet`` qualify as
  ``Wallet.pay`` even when another class defines the same method name.
- Receiver-typed calls (parameter, local, nullable, ``?.``/``!``, field,
  constructor chain, static ``Money.charge()``) resolve to ``Type.member``.
- ``mixin``/``extends`` methods are qualified so ``charge()`` inside
  ``class Money with Chargeable`` lands on ``Chargeable.charge``.
- Same-named methods in different files resolve to the receiver's class file.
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


def _pending(content, path="lib/probe.dart"):
    from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

    _, file_info = DartParsingStrategy().parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class DartIntraClassCallTests(unittest.TestCase):
    def test_this_and_bare_calls_qualify_to_owning_class(self):
        edges = _build_edges({
            "lib/wallet.dart": """
                class Wallet {
                  void pay() {}
                  void go() { this.pay(); pay(); }
                }
                class Other {
                  void pay() {}
                }
                void run(Wallet w) { w.pay(); }
            """,
        })
        self.assertIn(("lib/wallet.dart", "Wallet.go", "lib/wallet.dart", "Wallet.pay"), edges)
        self.assertIn(("lib/wallet.dart", "run", "lib/wallet.dart", "Wallet.pay"), edges)
        self.assertNotIn(("lib/wallet.dart", "Wallet.go", "lib/wallet.dart", "Other.pay"), edges)

    def test_bare_call_to_non_member_stays_bare(self):
        pending = _pending(
            "void helper() {}\n"
            "class Cart {\n"
            "  void oneLine() { helper(); print(1); }\n"
            "}\n"
        )
        self.assertIn(("Cart.oneLine", "helper"), pending)
        self.assertNotIn(("Cart.oneLine", "print"), pending)
        self.assertNotIn(("Cart.oneLine", "Cart.helper"), pending)


class DartReceiverTypingTests(unittest.TestCase):
    def test_typed_parameter_receiver(self):
        edges = _build_edges({
            "lib/wallet.dart": """
                class Wallet {
                  void pay() {}
                }
            """,
            "lib/run.dart": """
                void run(Wallet w) { w.pay(); }
            """,
        })
        self.assertIn(("lib/run.dart", "run", "lib/wallet.dart", "Wallet.pay"), edges)

    def test_local_nullable_and_null_aware_receivers(self):
        pending = _pending(
            "class Wallet {\n"
            "  void pay() {}\n"
            "}\n"
            "void a() {\n"
            "  Wallet w = Wallet();\n"
            "  w.pay();\n"
            "}\n"
            "void b() {\n"
            "  var w = Wallet();\n"
            "  w.pay();\n"
            "}\n"
            "void c() {\n"
            "  final w = Wallet();\n"
            "  w.pay();\n"
            "}\n"
            "void d(Wallet? w) {\n"
            "  w?.pay();\n"
            "  w!.pay();\n"
            "}\n"
        )
        for caller in ("a", "b", "c", "d"):
            self.assertIn((caller, "Wallet.pay"), pending)

    def test_field_and_this_field_receivers(self):
        pending = _pending(
            "class Wallet {\n"
            "  final Wallet _w;\n"
            "  late Wallet _other;\n"
            "  Wallet _ctor = Wallet();\n"
            "  void go() {\n"
            "    _w.pay();\n"
            "    this._other.pay();\n"
            "    _ctor.pay();\n"
            "  }\n"
            "  void pay() {}\n"
            "}\n"
        )
        self.assertIn(("Wallet.go", "Wallet.pay"), pending)

    def test_constructor_chain_and_static_calls(self):
        pending = _pending(
            "class Money {\n"
            "  void charge() {}\n"
            "}\n"
            "void run() {\n"
            "  Money().charge();\n"
            "  Money.charge();\n"
            "}\n"
        )
        self.assertIn(("run", "Money.charge"), pending)
        self.assertNotIn(("run", "charge"), pending)


class DartInheritanceCallTests(unittest.TestCase):
    def test_mixin_method_call_qualifies_to_mixin(self):
        edges = _build_edges({
            "lib/money.dart": """
                mixin Chargeable {
                  void charge() {}
                }
                class Money with Chargeable {
                  void go() { charge(); }
                }
                class Other {
                  void charge() {}
                }
            """,
        })
        self.assertIn(("lib/money.dart", "Money.go", "lib/money.dart", "Chargeable.charge"), edges)
        self.assertNotIn(("lib/money.dart", "Money.go", "lib/money.dart", "Other.charge"), edges)

    def test_extends_method_call_and_super(self):
        pending = _pending(
            "class Base {\n"
            "  void parentCall() {}\n"
            "  void pay() {}\n"
            "}\n"
            "class Child extends Base {\n"
            "  void go() {\n"
            "    parentCall();\n"
            "    super.pay();\n"
            "  }\n"
            "}\n"
        )
        self.assertIn(("Child.go", "Base.parentCall"), pending)
        self.assertIn(("Child.go", "Base.pay"), pending)


class DartCrossFileDisambiguationTests(unittest.TestCase):
    def test_receiver_typed_call_targets_correct_class_file(self):
        edges = _build_edges({
            "lib/a.dart": """
                class A {
                  void pay() {}
                }
            """,
            "lib/b.dart": """
                class B {
                  void pay() {}
                }
            """,
            "lib/use.dart": """
                import 'a.dart';
                void run(A a) { a.pay(); }
            """,
        })
        self.assertIn(("lib/use.dart", "run", "lib/a.dart", "A.pay"), edges)
        self.assertNotIn(("lib/use.dart", "run", "lib/b.dart", "B.pay"), edges)


if __name__ == "__main__":
    unittest.main()
