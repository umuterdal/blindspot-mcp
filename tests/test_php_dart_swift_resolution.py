"""Regression tests for PHP ``insteadof`` trait disambiguation, Dart
one-line container members and Swift plain-variable receiver typing.

- ``use A, B { A::charge insteadof B; }`` makes ``$this->charge()`` resolve to
  ``A.charge``; without ``insteadof`` multiple traits stay ambiguous.
- ``mixin Logging { void log() {} }`` / ``class Money { int charge() => x; }``
  produce ``Logging.log`` / ``Money.charge`` symbols so receiver calls resolve.
- Swift ``let z = p; z.price()`` inherits the type of ``p``.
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


class PHPTraitInsteadofTests(unittest.TestCase):
    def test_insteadof_selects_winning_trait(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\nnamespace App;\n\ntrait A { public function charge($x) { return $x; } }\n"
            ),
            "php/B.php": (
                "<?php\nnamespace App;\n\ntrait B { public function charge($x) { return $x * 2; } }\n"
            ),
            "php/C.php": (
                "<?php\nnamespace App;\n\nclass C {\n"
                "    use A, B { A::charge insteadof B; }\n"
                "    public function run() { return $this->charge(1); }\n}\n"
            ),
        })
        self.assertIn(("php/C.php", "C.run", "php/A.php", "A.charge"), edges)
        self.assertNotIn(("php/C.php", "C.run", "php/B.php", "B.charge"), edges)

    def test_multiple_traits_without_insteadof_stay_ambiguous(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\nnamespace App;\n\ntrait A { public function charge($x) { return $x; } }\n"
            ),
            "php/B.php": (
                "<?php\nnamespace App;\n\ntrait B { public function charge($x) { return $x * 2; } }\n"
            ),
            "php/D.php": (
                "<?php\nnamespace App;\n\nclass D {\n"
                "    use A, B;\n"
                "    public function run() { return $this->charge(1); }\n}\n"
            ),
        })
        self.assertNotIn(("php/D.php", "D.run", "php/A.php", "A.charge"), edges)
        self.assertNotIn(("php/D.php", "D.run", "php/B.php", "B.charge"), edges)


class DartInlineMemberTests(unittest.TestCase):
    def test_inline_mixin_and_class_methods_indexed_and_resolved(self):
        edges = _build_edges({
            "dart/mixin.dart": (
                "mixin Logging { void log() {} }\n"
                "class Money with Logging { void charge() {} }\n"
            ),
            "dart/use.dart": (
                "import 'mixin.dart';\n"
                "void run() {\n"
                "  final m = Money();\n"
                "  m.log();\n"
                "  m.charge();\n"
                "}\n"
            ),
        })
        self.assertIn(("dart/use.dart", "run", "dart/mixin.dart", "Logging.log"), edges)
        self.assertIn(("dart/use.dart", "run", "dart/mixin.dart", "Money.charge"), edges)


class SwiftPlainAliasTypingTests(unittest.TestCase):
    def test_plain_variable_alias_inherits_type(self):
        edges = _build_edges({
            "swift/A.swift": (
                "protocol Pricer {\n    func price() -> Int\n}\n"
                "class Money: Pricer {\n    func price() -> Int { return 1 }\n}\n"
            ),
            "swift/B.swift": (
                "func run(p: Pricer) -> Int {\n"
                "    let z = p\n"
                "    return z.price()\n"
                "}\n"
            ),
        })
        self.assertIn(("swift/B.swift", "run", "swift/A.swift", "Pricer.price"), edges)


class PHPReceiverChainTests(unittest.TestCase):
    def test_property_copy_and_static_return_chain(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\n"
                "class Wallet {\n"
                "    public function pay() {}\n"
                "    public static function make(): Wallet { return new Wallet(); }\n"
                "}\n"
                "class App {\n"
                "    private Wallet $wallet;\n"
                "    public function go() { $w = $this->wallet; $w->pay(); }\n"
                "    public function go2() { $w = Wallet::make(); $w->pay(); }\n"
                "    public function go3() { Wallet::make()->pay(); }\n"
                "    public function go4() { (new Wallet())->pay(); }\n"
                "}\n"
            ),
        })
        for caller in ("App.go", "App.go2", "App.go3", "App.go4"):
            self.assertIn(("php/A.php", caller, "php/A.php", "Wallet.pay"), edges)

    def test_instance_method_return_chain(self):
        edges = _build_edges({
            "php/A.php": (
                "<?php\n"
                "class Wallet { public function pay() {} }\n"
                "class Holder {\n"
                "    private Holder $inner;\n"
                "    public function get(): Wallet { return new Wallet(); }\n"
                "    public function go() { $h = $this->get(); $h->pay(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("php/A.php", "Holder.go", "php/A.php", "Wallet.pay"), edges)

    def test_missing_return_type_does_not_guess(self):
        from blindspot.indexing.strategies.php_strategy import PHPParsingStrategy

        _, file_info = PHPParsingStrategy().parse_file(
            "php/A.php",
            "<?php\n"
            "class Wallet { public function settle() {} }\n"
            "class App {\n"
            "    public function get() { return new Wallet(); }\n"
            "    public function go() { $w = $this->get(); $w->settle(); }\n"
            "    public function go2() { (new Wallet())->settle(); }\n"
            "}\n",
        )
        pending = {
            (caller.split("::")[-1], called)
            for caller, called in (file_info.pending_calls or [])
        }
        self.assertIn(("App.go", "settle"), pending)
        self.assertNotIn(("App.go", "Wallet.settle"), pending)
        self.assertIn(("App.go2", "Wallet.settle"), pending)


if __name__ == "__main__":
    unittest.main()
