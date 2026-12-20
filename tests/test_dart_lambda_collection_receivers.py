"""Regression tests for Dart collection/lambda/Future/extension/cascade receivers.

Covers receiver typing from ``List<T>`` / ``Iterable<T>`` / ``Set<T>`` /
``Map<K, V>`` elements in ``for-in`` loops, ``forEach`` / ``map`` / ``where``
/ ``firstWhere`` / ``lastWhere`` / ``fold`` closures, ``.first`` / ``.last``
and ``xs[0]`` / ``m['k']`` subscripts, ``await`` / ``Future.then``, factory
constructors, extension ``on T`` bodies and cascades. Unknown or generic
(rather than concrete) elements must not be guessed.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(content, path="lib/probe.dart"):
    from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

    _, file_info = DartParsingStrategy().parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


def _build_edges(files):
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


_WALLET = "class Wallet { void pay() {} }\n"


class DartCollectionElementTypingTests(unittest.TestCase):
    def test_for_in_list_element(self):
        pending = _pending(
            _WALLET
            + "void go(List<Wallet> xs) { for (final w in xs) { w.pay(); } }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_for_in_var_and_typed_var(self):
        pending = _pending(
            _WALLET
            + "void go(Iterable<Wallet> xs) { for (var w in xs) { w.pay(); } }\n"
            + "void go2(Set<Wallet> xs) { for (Wallet w in xs) { w.pay(); } }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertIn(("go2", "Wallet.pay"), pending)

    def test_for_each_block_and_arrow_closures(self):
        pending = _pending(
            _WALLET
            + "void a(List<Wallet> xs) { xs.forEach((w) { w.pay(); }); }\n"
            + "void b(List<Wallet> xs) { xs.forEach((w) => w.pay()); }\n"
        )
        self.assertIn(("a", "Wallet.pay"), pending)
        self.assertIn(("b", "Wallet.pay"), pending)

    def test_map_where_first_where_last_where_fold(self):
        pending = _pending(
            _WALLET
            + "void a(List<Wallet> xs) { xs.map((w) => w.pay()); }\n"
            + "void b(List<Wallet> xs) { xs.where((w) => w.pay()); }\n"
            + "void c(List<Wallet> xs) { xs.any((w) => w.pay()); }\n"
            + "void d(List<Wallet> xs) { xs.every((w) => w.pay()); }\n"
            + "void e(List<Wallet> xs) { xs.firstWhere((w) => w.pay()); }\n"
            + "void f(List<Wallet> xs) { xs.lastWhere((w) => w.pay()); }\n"
            + "int g(List<Wallet> xs) { return xs.fold(0, (acc, w) => w.pay()); }\n"
        )
        for caller in ("a", "b", "c", "d", "e", "f", "g"):
            self.assertIn((caller, "Wallet.pay"), pending)

    def test_first_last_and_subscript_receivers(self):
        pending = _pending(
            _WALLET
            + "void go(List<Wallet> xs) { xs.first.pay(); xs.last.pay(); xs[0].pay(); }\n"
            + "void go2(Map<String, Wallet> m) { m['k']!.pay(); m['k']?.pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertIn(("go2", "Wallet.pay"), pending)

    def test_map_values_for_in_and_for_each(self):
        pending = _pending(
            _WALLET
            + "void go(Map<String, Wallet> m) {\n"
            + "  for (final w in m.values) { w.pay(); }\n"
            + "  m.values.forEach((w) { w.pay(); });\n"
            + "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_known_collection_builtins_not_emitted_as_pending(self):
        pending = _pending(
            _WALLET
            + "void go(List<Wallet> xs) {\n"
            + "  xs.forEach((w) { w.pay(); });\n"
            + "  xs.map((w) => w.pay());\n"
            + "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "forEach"), pending)
        self.assertNotIn(("go", "map"), pending)

    def test_lambda_binding_does_not_leak(self):
        pending = _pending(
            _WALLET
            + "void go(List<Wallet> xs) { xs.forEach((w) { w.pay(); }); w.pay(); }\n"
            + "void go2(List<Wallet> xs) { xs.map((w) => w.pay()); w.pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        # The bare `w.pay()` after the closure has no Wallet type => bare name.
        self.assertIn(("go", "pay"), pending)
        self.assertIn(("go2", "pay"), pending)

    def test_generic_raw_and_dynamic_elements_do_not_guess(self):
        pending = _pending(
            _WALLET
            + "void a(List<T> xs) { for (final w in xs) { w.pay(); } }\n"
            + "void b(List xs) { for (final w in xs) { w.pay(); } xs.forEach((w) { w.pay(); }); }\n"
            + "void c(Map<String, dynamic> m) { m['k']!.pay(); m.values.forEach((w) { w.pay(); }); }\n"
            + "void d(List<T> xs) { xs.forEach((w) { w.pay(); }); }\n"
        )
        for caller in ("a", "b", "c", "d"):
            self.assertNotIn((caller, "Wallet.pay"), pending)

    def test_unknown_lambda_param_type_not_typed(self):
        pending = _pending(
            _WALLET
            + "void go(List<Wallet> xs) { xs.forEach((dynamic w) { w.pay(); }); }\n"
            + "void go2(List<Wallet> xs) { xs.forEach((Missing w) { w.pay(); }); }\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go2", "Wallet.pay"), pending)


class DartFutureAwaitTypingTests(unittest.TestCase):
    def test_await_and_then_closure(self):
        pending = _pending(
            _WALLET
            + "Future<Wallet> load() async { return Wallet(); }\n"
            + "Future<void> go() async {\n"
            + "  final w = await load();\n"
            + "  w.pay();\n"
            + "  load().then((w) { w.pay(); });\n"
            + "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_then_closure_does_not_leak(self):
        pending = _pending(
            _WALLET
            + "Future<Wallet> load() async { return Wallet(); }\n"
            + "Future<void> go() async {\n"
            + "  load().then((w) { w.pay(); });\n"
            + "  w.pay();\n"
            + "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertIn(("go", "pay"), pending)

    def test_unknown_future_inner_not_guessed(self):
        pending = _pending(
            _WALLET
            + "Future<dynamic> load() async { return Wallet(); }\n"
            + "Future<T> loadT<T>(T v) async { return v; }\n"
            + "Future<void> go() async {\n"
            + "  final w = await load();\n"
            + "  w.pay();\n"
            + "  final x = await loadT(Wallet());\n"
            + "  x.pay();\n"
            + "  load().then((w) { w.pay(); });\n"
            + "}\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)


class DartFactoryCtorAndExtensionTests(unittest.TestCase):
    def test_named_factory_constructors_resolve_receiver(self):
        pending = _pending(
            "class Wallet { Wallet._(); factory Wallet.make() => Wallet._(); void pay() {} }\n"
            "void go() { final w = Wallet.make(); w.pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_named_factory_chain(self):
        pending = _pending(
            "class Wallet {\n"
            "  Wallet._();\n"
            "  factory Wallet.make() => Wallet._();\n"
            "  void pay() {}\n"
            "}\n"
            "void go() { Wallet.make().pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)

    def test_unnamed_extension_on_same_file_type(self):
        pending = _pending(
            _WALLET
            + "extension on Wallet {\n"
            + "  void refund() { pay(); this.pay(); }\n"
            + "}\n"
        )
        self.assertIn(("refund", "Wallet.pay"), pending)

    def test_one_line_unnamed_extension(self):
        pending = _pending(
            _WALLET
            + "extension on Wallet { void refund() { pay(); } }\n"
        )
        self.assertIn(("refund", "Wallet.pay"), pending)

    def test_named_extension_on_same_file_type(self):
        pending = _pending(
            _WALLET
            + "extension WalletX on Wallet {\n"
            + "  void refund() { pay(); this.pay(); }\n"
            + "}\n"
        )
        self.assertIn(("WalletX.refund", "Wallet.pay"), pending)
        self.assertNotIn(("WalletX.refund", "WalletX.pay"), pending)

    def test_extension_on_unknown_type_does_not_guess(self):
        pending = _pending(
            "extension on Missing {\n"
            + "  void refund() { pay(); this.pay(); }\n"
            + "}\n"
        )
        self.assertNotIn(("refund", "Wallet.pay"), pending)
        self.assertNotIn(("refund", "Missing.pay"), pending)
        self.assertIn(("refund", "pay"), pending)


class DartCascadeReceiverTests(unittest.TestCase):
    def test_cascade_on_typed_receiver(self):
        pending = _pending(
            _WALLET
            + "void go(Wallet w) { w..pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_cascade_chain_and_unknown_receiver(self):
        pending = _pending(
            _WALLET
            + "void go(Wallet w) { w..pay()..pay(); }\n"
            + "void go2(dynamic w) { w..pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go2", "Wallet.pay"), pending)


class DartCollectionCrossFileResolutionTests(unittest.TestCase):
    def test_collection_lambda_and_future_resolve_cross_file(self):
        edges = _build_edges({
            "lib/wallet.dart": "class Wallet { void pay() {} }\n",
            "lib/use.dart": (
                "import 'wallet.dart';\n"
                "void go(List<Wallet> xs) {\n"
                "  xs.forEach((w) { w.pay(); });\n"
                "}\n"
            ),
        })
        self.assertIn(("lib/use.dart", "go", "lib/wallet.dart", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
