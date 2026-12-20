import os
import sqlite3
import tempfile
import unittest


def _names(symbols):
    return {k.split("::")[-1]: v for k, v in symbols.items()}


def _pending(file_info):
    return {(c.split("::")[-1], t) for c, t in (file_info.pending_calls or [])}


class PHPParsingStrategyAuditTests(unittest.TestCase):
    """Regression coverage for PHP strategy audit fixes."""

    def _parse(self, content, path="app/Test.php"):
        from blindspot.indexing.strategies.php_strategy import PHPParsingStrategy

        return PHPParsingStrategy().parse_file(path, content)

    # 1. Untyped/optional/union receiver types + typed method params
    def test_optional_union_property_and_param_receiver_types(self):
        content = (
            "<?php\n"
            "namespace App\\Http;\n"
            "class Controller {\n"
            "    private ?Alpha $a;\n"
            "    private Alpha|Beta $u;\n"
            "    public function store(Alpha $pa, ?Beta $pb, Alpha|Beta $pc): void {\n"
            "        $this->a->charge();\n"
            "        $this->u->run();\n"
            "        $pa->charge();\n"
            "        $pb?->ping();\n"
            "        $pc->go();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("Controller.store", "Alpha.charge"), pending)
        self.assertIn(("Controller.store", "Alpha.run"), pending)
        self.assertIn(("Controller.store", "Beta.ping"), pending)
        self.assertIn(("Controller.store", "Alpha.go"), pending)

    def test_constructor_body_di_with_optional_and_union_params(self):
        content = (
            "<?php\n"
            "class Controller {\n"
            "    private ?Alpha $a;\n"
            "    private Alpha|Beta $u;\n"
            "    public function __construct(?Alpha $a, Alpha|Beta $u) {\n"
            "        $this->a = $a;\n"
            "        $this->u = $u;\n"
            "    }\n"
            "    public function go(): void {\n"
            "        $this->a->charge();\n"
            "        $this->u->run();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("Controller.go", "Alpha.charge"), pending)
        self.assertIn(("Controller.go", "Alpha.run"), pending)

    def test_constructor_body_di_with_union_only_params(self):
        content = (
            "<?php\n"
            "class Legacy {\n"
            "    private $b;\n"
            "    public function __construct(Alpha|Beta $b) {\n"
            "        $this->b = $b;\n"
            "    }\n"
            "    public function go(): void {\n"
            "        $this->b->run();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("Legacy.go", "Alpha.run"), pending)

    # 2. use ... as Alias + group use
    def test_use_alias_resolves_type_and_scope(self):
        content = (
            "<?php\n"
            "use App\\Services\\Billing as BillingService;\n"
            "class Controller {\n"
            "    private BillingService $billing;\n"
            "    public function pay(): void {\n"
            "        $this->billing->charge();\n"
            "        BillingService::make();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("Controller.pay", "Billing.charge"), pending)
        self.assertIn(("Controller.pay", "Billing.make"), pending)
        self.assertIn("App\\Services\\Billing", file_info.imports)

    def test_group_use_with_alias(self):
        content = (
            "<?php\n"
            "use App\\Services\\{Billing as BillingService, Audit};\n"
            "class Controller {\n"
            "    public function pay(): void {\n"
            "        BillingService::charge();\n"
            "        Audit::record();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("Controller.pay", "Billing.charge"), pending)
        self.assertIn(("Controller.pay", "Audit.record"), pending)
        self.assertIn("App\\Services\\Billing", file_info.imports)
        self.assertIn("App\\Services\\Audit", file_info.imports)

    # 3. $this->helper() / self::helper() same-class qualification
    def test_this_and_self_calls_are_class_qualified(self):
        content = (
            "<?php\n"
            "class B {\n"
            "    public function h() {}\n"
            "}\n"
            "class A {\n"
            "    public function h() {}\n"
            "    public function run(): void {\n"
            "        $this->h();\n"
            "        self::h();\n"
            "        static::h();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("A.run", "A.h"), pending)
        self.assertNotIn(("A.run", "h"), pending)

    # 4. Nullsafe ?->
    def test_nullsafe_member_call_edges(self):
        content = (
            "<?php\n"
            "class Controller {\n"
            "    private ?Alpha $a;\n"
            "    public function run(?Beta $b): void {\n"
            "        $this->a?->charge();\n"
            "        $b?->ping();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("Controller.run", "Alpha.charge"), pending)
        self.assertIn(("Controller.run", "Beta.ping"), pending)

    # 5. Foo::class references and new self/new static
    def test_class_constant_reference_edges(self):
        content = (
            "<?php\n"
            "use Illuminate\\Support\\Facades\\Route;\n"
            "Route::get('/x', [HomeController::class, 'index']);\n"
            "app(Foo::class)->bar();\n"
        )
        _, file_info = self._parse(content, path="routes/web.php")
        pending = _pending(file_info)
        self.assertIn(("__file_scope__", "HomeController"), pending)
        self.assertIn(("__file_scope__", "Foo"), pending)

    def test_new_self_and_static_do_not_emit_bare_self(self):
        content = (
            "<?php\n"
            "class A {\n"
            "    public function make(): self {\n"
            "        $x = new self();\n"
            "        $y = new static();\n"
            "        return $x;\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("A.make", "A"), pending)
        self.assertNotIn(("A.make", "self"), pending)
        self.assertNotIn(("A.make", "static"), pending)

    # 6. Attributes and signature/line/docstring
    def test_attribute_method_signature_line_docstring(self):
        content = (
            "<?php\n"
            "class Controller {\n"
            "    /** Show item. */\n"
            "    #[Route('/show')]\n"
            "    public function show(int $id): void {}\n"
            "}\n"
        )
        symbols, _ = self._parse(content)
        show = _names(symbols)["Controller.show"]
        self.assertEqual(show.line, 5)
        self.assertEqual(show.signature, "public function show(int $id): void")
        self.assertEqual(show.docstring, "Show item.")

    def test_attributes_both_sides_of_docblock_and_class_line(self):
        content = (
            "<?php\n"
            "/** Class doc. */\n"
            "#[Route('/c')]\n"
            "class Controller {\n"
            "    #[Route('/other')]\n"
            "    /** Method doc. */\n"
            "    public function other(): void {}\n"
            "}\n"
        )
        symbols, _ = self._parse(content)
        by_name = _names(symbols)
        self.assertEqual(by_name["Controller"].line, 4)
        self.assertEqual(by_name["Controller"].docstring, "Class doc.")
        self.assertEqual(by_name["Controller.other"].line, 7)
        self.assertEqual(by_name["Controller.other"].docstring, "Method doc.")

    # 7. Dedup & top-level typed local
    def test_pending_calls_are_deduplicated(self):
        content = (
            "<?php\n"
            "class A {\n"
            "    public function run(): void {\n"
            "        $this->h();\n"
            "        $this->h();\n"
            "    }\n"
            "    public function h() {}\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        calls = list(file_info.pending_calls)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(calls.count(("app/Test.php::A.run", "A.h")), 1)

    def test_top_level_typed_local_member_call(self):
        content = (
            "<?php\n"
            "use App\\Services\\SessionService;\n"
            "$session = SessionService::getInstance();\n"
            "$session->refresh(42);\n"
        )
        _, file_info = self._parse(content, path="bootstrap.php")
        pending = _pending(file_info)
        self.assertIn(("__file_scope__", "SessionService.refresh"), pending)

    # 8. new Foo object creation
    def test_new_object_creation_emits_class_pending_call(self):
        content = (
            "<?php\n"
            "class A {\n"
            "    public function run(): void {\n"
            "        $x = new Foo();\n"
            "        $x->bar();\n"
            "    }\n"
            "}\n"
        )
        _, file_info = self._parse(content)
        pending = _pending(file_info)
        self.assertIn(("A.run", "Foo"), pending)
        self.assertIn(("A.run", "Foo.bar"), pending)


class PHPStrategyCrossFileRefsTests(unittest.TestCase):
    """Cross-file refs via SQLiteIndexManager for the audited patterns."""

    def _build(self, files):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        tmp = tempfile.mkdtemp(prefix="blindspot_php_audit_")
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

    def test_typed_param_union_nullable_alias_nullsafe_and_this_calls(self):
        files = {
            "app/Services/Alpha.php": (
                "<?php\nnamespace App\\Services;\nclass Alpha {\n"
                "    public function charge() {}\n    public function run() {}\n}\n"
            ),
            "app/Services/Beta.php": (
                "<?php\nnamespace App\\Services;\nclass Beta {\n"
                "    public function ping() {}\n}\n"
            ),
            "app/Services/Billing.php": (
                "<?php\nnamespace App\\Services;\nclass Billing {\n"
                "    public function pay() {}\n}\n"
            ),
            "app/Http/Controller.php": (
                "<?php\n"
                "namespace App\\Http;\n"
                "use App\\Services\\Alpha;\n"
                "use App\\Services\\Beta;\n"
                "use App\\Services\\Billing as BillingService;\n"
                "class Controller {\n"
                "    private ?Alpha $alpha;\n"
                "    private ?BillingService $billing;\n"
                "    public function store(Alpha|Beta $u, ?Beta $b): void {\n"
                "        $u->run();\n"
                "        $b?->ping();\n"
                "        $this->alpha?->charge();\n"
                "        $this->billing->pay();\n"
                "        $this->helper();\n"
                "    }\n"
                "    public function helper() {}\n"
                "}\n"
            ),
        }
        refs = self._build(files)
        self.assertIn(("Controller.store", "Alpha.run"), refs)
        self.assertIn(("Controller.store", "Beta.ping"), refs)
        self.assertIn(("Controller.store", "Alpha.charge"), refs)
        self.assertIn(("Controller.store", "Billing.pay"), refs)
        self.assertIn(("Controller.store", "Controller.helper"), refs)


if __name__ == "__main__":
    unittest.main()
