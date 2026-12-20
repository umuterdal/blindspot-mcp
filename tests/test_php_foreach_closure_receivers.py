"""Regression tests for PHP foreach / closure receiver typing.

Covers variadic parameter foreach binding, ``foreach (... as $k => $v)``
pair binding, arrow/anonymous function typed parameters, typed closures
inside built-in calls, consistent ``[new Wallet()]`` array literal
element typing, and no-guess behavior for unknown/mixed arrays and
untyped closure parameters.
"""

import os
import sqlite3
import tempfile
import unittest


def _pending(file_info):
    return {(c.split("::")[-1], t) for c, t in (file_info.pending_calls or [])}


class PHPForeachClosureReceiverTests(unittest.TestCase):
    def _parse(self, content, path="app/App.php"):
        from blindspot.indexing.strategies.php_strategy import PHPParsingStrategy

        return PHPParsingStrategy().parse_file(path, content)

    def _pending_of(self, content):
        _, file_info = self._parse(content)
        return _pending(file_info)

    # ── foreach ────────────────────────────────────────────────────────
    def test_variadic_foreach_value_binding(self):
        pending = self._pending_of(
            "<?php\n"
            "function go(Wallet ...$ws) {\n"
            "    foreach ($ws as $w) { $w->pay(); }\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_foreach_pair_binding(self):
        pending = self._pending_of(
            "<?php\n"
            "function go(Wallet ...$ws) {\n"
            "    foreach ($ws as $k => $w) { $w->pay(); }\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_array_literal_foreach(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() {\n"
            "    $xs = [new Wallet()];\n"
            "    foreach ($xs as $w) { $w->pay(); }\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_unknown_and_mixed_array_elements_do_not_guess(self):
        pending = self._pending_of(
            "<?php\n"
            "function go(array $xs) {\n"
            "    $ys = [new Wallet(), new Ledger()];\n"
            "    $zs = [];\n"
            "    foreach ($xs as $w) { $w->pay(); }\n"
            "    foreach ($ys as $m) { $m->pay(); }\n"
            "    foreach ($zs as $e) { $e->pay(); }\n"
            "}\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "Ledger.pay"), pending)
        self.assertIn(("go", "pay"), pending)

    def test_keyed_or_mixed_literal_does_not_guess(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() {\n"
            "    $a = ['k' => new Wallet()];\n"
            "    $b = [new Wallet(), 'x'];\n"
            "    foreach ($a as $w) { $w->pay(); }\n"
            "    foreach ($b as $v) { $v->pay(); }\n"
            "}\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertIn(("go", "pay"), pending)

    # ── closures ───────────────────────────────────────────────────────
    def test_arrow_function_typed_param(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() { $h = fn(Wallet $x) => $x->pay(); }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_anonymous_function_typed_param(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() { $g = function (Wallet $x) { $x->pay(); }; }\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_typed_closure_inside_array_map(self):
        pending = self._pending_of(
            "<?php\n"
            "function go(array $xs) {\n"
            "    array_map(fn(Wallet $x) => $x->pay(), $xs);\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)
        self.assertIn(("go", "array_map"), pending)
        self.assertNotIn(("go", "pay"), pending)

    def test_untyped_closure_param_does_not_guess(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() { $g = function ($x) { $x->pay(); }; }\n"
        )
        self.assertNotIn(("go", "Wallet.pay"), pending)
        self.assertIn(("go", "pay"), pending)

    def test_closure_param_binding_does_not_leak(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() {\n"
            "    $g = function (Wallet $x) { $x->inside(); };\n"
            "    $x->outside();\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.inside"), pending)
        self.assertNotIn(("go", "Wallet.outside"), pending)
        self.assertIn(("go", "outside"), pending)

    def test_arrow_param_binding_does_not_leak(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() {\n"
            "    $h = fn(Wallet $x) => $x->inside();\n"
            "    $x->outside();\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.inside"), pending)
        self.assertNotIn(("go", "Wallet.outside"), pending)
        self.assertIn(("go", "outside"), pending)

    def test_closure_inherits_outer_local_types(self):
        pending = self._pending_of(
            "<?php\n"
            "function go() {\n"
            "    $w = new Wallet();\n"
            "    $g = function () use ($w) { $w->pay(); };\n"
            "}\n"
        )
        self.assertIn(("go", "Wallet.pay"), pending)


class PHPForeachClosureCrossFileTests(unittest.TestCase):
    def _build(self, files):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        tmp = tempfile.mkdtemp(prefix="blindspot_php_receivers_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: php\n")
        for rel, content in files.items():
            full = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp)
        mgr.build_index(force_rebuild=True)
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT s_caller.short_name, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                """
            ).fetchall()
        return {(r[0], r[1]) for r in rows}

    def test_cross_file_foreach_and_closure_receivers(self):
        refs = self._build({
            "php/Wallet.php": (
                "<?php\nclass Wallet {\n"
                "    public function pay() {}\n"
                "    public function inside() {}\n"
                "}\n"
            ),
            "php/App.php": (
                "<?php\nclass App {\n"
                "    public function go(Wallet ...$ws) {\n"
                "        foreach ($ws as $k => $w) { $w->pay(); }\n"
                "        $g = fn(Wallet $x) => $x->inside();\n"
                "        array_map(fn(Wallet $x) => $x->pay(), $ws);\n"
                "    }\n"
                "}\n"
            ),
        })
        self.assertIn(("App.go", "Wallet.pay"), refs)
        self.assertIn(("App.go", "Wallet.inside"), refs)


if __name__ == "__main__":
    unittest.main()
