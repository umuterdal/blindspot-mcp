"""Cross-file call-resolution regression tests for Go/Ruby/Rust/Kotlin/
Java/C#/Zig parsing strategies.

Each test builds a tiny temp repo through SQLiteIndexManager and inspects
the `refs` table, asserting expected edges and guarding against wrong-class
attribution / bare-name false positives.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
    """Build an index for ``files`` ({rel_path: content}) and return
    (symbols, edges) where edges is a set of
    (caller_file, caller_short, called_file, called_short)."""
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
            symbols = conn.execute(
                "SELECT short_name, type FROM symbols"
            ).fetchall()
        return set(symbols), {
            (r[0], r[1], r[2], r[3]) for r in rows
        }
    finally:
        tmp.cleanup()


class GoStrategyResolutionTests(unittest.TestCase):
    def test_typed_receiver_and_package_calls_resolve(self):
        _syms, edges = _build_edges({
            "svc/service.go": """
                package svc
                type Service struct{}
                func (s *Service) Charge() {}
                func (s *Service) helper() {}
                func (s *Service) Run(p *Price) {
                    s.Charge()
                    s.helper()
                    p.pay()
                    y := &Service{}
                    y.Charge()
                }
                type Price struct{}
                func (p *Price) pay() {}
            """,
            "util/util.go": """
                package util
                func helper() {}
                func Charge() {}
            """,
            "api/handler.go": """
                package api
                import "example.com/x/svc"
                func Handle(s *svc.Service) {
                    s.Charge()
                }
            """,
        })
        # `s.helper()` is the receiver's method, not util.helper.
        self.assertIn(("svc/service.go", "Service.Run", "svc/service.go", "Service.helper"), edges)
        self.assertNotIn(("svc/service.go", "Service.Run", "util/util.go", "helper"), edges)
        self.assertIn(("svc/service.go", "Service.Run", "svc/service.go", "Service.Charge"), edges)
        self.assertIn(("svc/service.go", "Service.Run", "svc/service.go", "Price.pay"), edges)
        # Package-typed parameter resolves cross-file method.
        self.assertIn(("api/handler.go", "Handle", "svc/service.go", "Service.Charge"), edges)
        # util.Charge must not receive edges meant for Service.Charge.
        self.assertNotIn(("svc/service.go", "Service.Run", "util/util.go", "Charge"), edges)

    def test_unknown_receiver_does_not_fall_back_to_bare_name(self):
        _syms, edges = _build_edges({
            "a.go": """
                package a
                type A struct{}
                func (a *A) Run(x *B) { x.helper() }
            """,
            "b.go": """
                package b
                type C struct{}
                func (c *C) helper() {}
            """,
        })
        self.assertEqual(edges, set())


class RubyStrategyResolutionTests(unittest.TestCase):
    def test_self_super_and_namespaced_receivers(self):
        _syms, edges = _build_edges({
            "base.rb": """
                class Base
                  def save; end
                end
            """,
            "user.rb": """
                class User < Base
                  def save
                    self.validate
                    super
                  end
                  def validate; end
                end
            """,
            "order.rb": """
                class Order
                  def validate; end
                end
            """,
            "svc.rb": """
                module Billing
                  class Charger
                    def charge; end
                  end
                end
            """,
            "ctrl.rb": """
                class Ctrl
                  def run
                    c = Billing::Charger.new
                    c.charge
                  end
                end
            """,
        })
        # self.validate must hit User.validate, not Order.validate.
        self.assertIn(("user.rb", "User.save", "user.rb", "User.validate"), edges)
        self.assertNotIn(("user.rb", "User.save", "order.rb", "Order.validate"), edges)
        # super resolves to the parent class method cross-file.
        self.assertIn(("user.rb", "User.save", "base.rb", "Base.save"), edges)
        # Namespaced constant receiver resolves to Billing.Charger.charge.
        self.assertIn(("ctrl.rb", "Ctrl.run", "svc.rb", "Billing.Charger.charge"), edges)

    def test_unknown_receiver_does_not_fall_back_to_bare_name(self):
        _syms, edges = _build_edges({
            "a.rb": """
                class A
                  def run(x)
                    x.helper
                  end
                end
            """,
            "b.rb": """
                class B
                  def helper; end
                end
            """,
        })
        self.assertEqual(edges, set())


class RustStrategyResolutionTests(unittest.TestCase):
    def test_self_field_param_self_associated_and_alias_calls(self):
        _syms, edges = _build_edges({
            "src/svc.rs": """
                pub struct Repo;
                impl Repo {
                    pub fn save(&self) {}
                }
                pub struct PricingService { pub repo: Repo }
                impl PricingService {
                    pub fn new() -> Self { PricingService { repo: Repo } }
                    pub fn charge(&self) {}
                    pub fn helper(&self) {}
                    pub fn run(&self) {
                        self.helper();
                        self.repo.save();
                        Self::charge(self);
                    }
                }
                pub fn make() -> PricingService { PricingService::new() }
            """,
            "src/other.rs": """
                pub struct Other;
                impl Other {
                    pub fn helper(&self) {}
                    pub fn charge(&self) {}
                }
                pub fn entry(p: &PricingService) {
                    p.charge();
                    let q = make();
                    q.charge();
                    let s = PricingService { repo: Repo };
                    s.charge();
                }
            """,
            "src/alias.rs": """
                use crate::svc::PricingService as PS;
                pub fn via_alias() {
                    let x = PS::new();
                    x.charge();
                }
            """,
        })
        self.assertIn(("src/svc.rs", "PricingService.run", "src/svc.rs", "PricingService.helper"), edges)
        self.assertIn(("src/svc.rs", "PricingService.run", "src/svc.rs", "Repo.save"), edges)
        self.assertIn(("src/svc.rs", "PricingService.run", "src/svc.rs", "PricingService.charge"), edges)
        self.assertIn(("src/other.rs", "entry", "src/svc.rs", "PricingService.charge"), edges)
        self.assertIn(("src/alias.rs", "via_alias", "src/svc.rs", "PricingService.charge"), edges)
        # self.helper must not attach to Other.helper (same file or other file).
        self.assertNotIn(("src/svc.rs", "PricingService.run", "src/other.rs", "Other.helper"), edges)

    def test_unknown_receiver_does_not_fall_back_to_bare_name(self):
        _syms, edges = _build_edges({
            "src/a.rs": """
                pub struct A;
                impl A {
                    pub fn run(&self, x: &X) { x.helper(); }
                }
            """,
            "src/b.rs": """
                pub struct B;
                impl B {
                    pub fn helper(&self) {}
                }
            """,
        })
        self.assertEqual(edges, set())


class KotlinStrategyResolutionTests(unittest.TestCase):
    def test_typed_receivers_this_super_and_import_alias(self):
        _syms, edges = _build_edges({
            "src/Base.kt": """
                package p
                open class Base {
                    open fun save() {}
                }
            """,
            "src/Service.kt": """
                package p
                class Service {
                    fun charge() {}
                }
                class Other {
                    fun charge() {}
                }
            """,
            "src/Handler.kt": """
                package p
                class Handler(private val svc: Service) : Base() {
                    private val other: Other = Other()
                    fun run(param: Service) {
                        svc.charge()
                        other.charge()
                        param.charge()
                        this.save()
                        super.save()
                        val local = Service()
                        local.charge()
                    }
                    override fun save() {}
                }
            """,
            "src/AliasHandler.kt": """
                package q
                import p.Service as SvcAlias
                class AliasHandler {
                    fun run(a: SvcAlias) { a.charge() }
                }
            """,
        })
        self.assertIn(("src/Handler.kt", "Handler.run", "src/Service.kt", "Service.charge"), edges)
        self.assertIn(("src/Handler.kt", "Handler.run", "src/Service.kt", "Other.charge"), edges)
        self.assertIn(("src/Handler.kt", "Handler.run", "src/Handler.kt", "Handler.save"), edges)
        self.assertIn(("src/Handler.kt", "Handler.run", "src/Base.kt", "Base.save"), edges)
        self.assertIn(("src/AliasHandler.kt", "AliasHandler.run", "src/Service.kt", "Service.charge"), edges)

    def test_same_file_unqualified_call_resolves_to_owning_class(self):
        _syms, edges = _build_edges({
            "src/AB.kt": """
                package p

                class A {
                    fun helper() {}
                    fun run() { helper() }
                }

                class B {
                    fun helper() {}
                    fun other() {}
                }
            """,
        })
        self.assertIn(("src/AB.kt", "A.run", "src/AB.kt", "A.helper"), edges)
        self.assertNotIn(("src/AB.kt", "A.run", "src/AB.kt", "B.helper"), edges)
        self.assertNotIn(("src/AB.kt", "A.run", "src/AB.kt", "B.other"), edges)

    def test_unknown_receiver_does_not_fall_back_to_bare_name(self):
        _syms, edges = _build_edges({
            "src/A.kt": """
                package p
                class A {
                    fun run(x: Any) { x.helper() }
                }
            """,
            "src/B.kt": """
                package p
                class B {
                    fun helper() {}
                }
            """,
        })
        self.assertEqual(edges, set())


class JavaStrategyResolutionTests(unittest.TestCase):
    def test_typed_receivers_this_super_and_unqualified_isolation(self):
        _syms, edges = _build_edges({
            "Base.java": """
                package p;
                public class Base { public void save() {} }
            """,
            "PricingService.java": """
                package p;
                public class PricingService { public void rateFor() {} }
            """,
            "TaxService.java": """
                package p;
                public class TaxService { public void rateFor() {} }
            """,
            "Child.java": """
                package p;
                public class Child extends Base {
                    private final PricingService pricing;
                    public Child(PricingService p) { this.pricing = p; }
                    public void run(PricingService param) {
                        pricing.rateFor();
                        param.rateFor();
                        this.save();
                        super.save();
                        new PricingService().rateFor();
                    }
                    public void save() {}
                }
            """,
            "Unknown.java": """
                package p;
                public class Unknown {
                    public void run() { save(); }
                }
            """,
        })
        self.assertIn(("Child.java", "Child.run", "PricingService.java", "PricingService.rateFor"), edges)
        self.assertNotIn(("Child.java", "Child.run", "TaxService.java", "TaxService.rateFor"), edges)
        self.assertIn(("Child.java", "Child.run", "Child.java", "Child.save"), edges)
        self.assertIn(("Child.java", "Child.run", "Base.java", "Base.save"), edges)
        # Unqualified `save()` with no own/inherited declaration must not
        # suffix-match Base.save or Child.save from another class.
        for caller_file, caller_name, called_file, called_name in edges:
            if caller_file == "Unknown.java" and caller_name == "Unknown.run":
                self.fail(
                    f"Unexpected unqualified call edge: "
                    f"{(caller_file, caller_name, called_file, called_name)}"
                )

    def test_this_call_in_same_file_does_not_hit_other_class(self):
        _syms, edges = _build_edges({
            "AB.java": """
                package p;
                public class A {
                    public void run() { this.save(); }
                    public void other() {}
                    public void save() {}
                }
                class B { public void save() {} }
            """,
        })
        self.assertIn(("AB.java", "A.run", "AB.java", "A.save"), edges)
        self.assertNotIn(("AB.java", "A.run", "AB.java", "B.save"), edges)


class CSharpStrategyResolutionTests(unittest.TestCase):
    def test_typed_receivers_this_base_and_unqualified_isolation(self):
        _syms, edges = _build_edges({
            "Base.cs": """
                namespace N;
                public class Base { public void Save() {} }
            """,
            "PricingService.cs": """
                namespace N;
                public class PricingService {
                    public PricingService() {}
                    public void RateFor() {}
                    public static PricingService Create() { return new PricingService(); }
                }
            """,
            "TaxService.cs": """
                namespace N;
                public class TaxService { public void RateFor() {} }
            """,
            "C.cs": """
                namespace N;
                public class C : Base {
                    private readonly PricingService _p;
                    public C(PricingService p) { _p = p; }
                    public void Run(PricingService q) {
                        _p.RateFor();
                        q.RateFor();
                        this.Helper();
                        base.Save();
                        PricingService.Create();
                    }
                    private void Helper() {}
                }
            """,
            "Unknown.cs": """
                namespace N;
                public class Unknown {
                    public void Run() { Helper(); }
                }
            """,
        })
        self.assertIn(("C.cs", "N.C.Run", "PricingService.cs", "N.PricingService.RateFor"), edges)
        self.assertNotIn(("C.cs", "N.C.Run", "TaxService.cs", "N.TaxService.RateFor"), edges)
        self.assertIn(("C.cs", "N.C.Run", "C.cs", "N.C.Helper"), edges)
        self.assertIn(("C.cs", "N.C.Run", "Base.cs", "N.Base.Save"), edges)
        self.assertIn(("C.cs", "N.C.Run", "PricingService.cs", "N.PricingService.Create"), edges)
        for caller_file, caller_name, called_file, called_name in edges:
            if caller_file == "Unknown.cs" and caller_name == "N.Unknown.Run":
                self.fail(
                    f"Unexpected unqualified call edge: "
                    f"{(caller_file, caller_name, called_file, called_name)}"
                )

    def test_using_alias_resolves_receiver_and_static_calls(self):
        _syms, edges = _build_edges({
            "P.cs": """
                namespace N.Services;
                public class PricingService { public void RateFor() {} }
            """,
            "C.cs": """
                using PS = N.Services.PricingService;
                namespace N.App;
                public class C {
                    public void Run(PS p) { p.RateFor(); }
                }
            """,
        })
        self.assertIn(
            ("C.cs", "N.App.C.Run", "P.cs", "N.Services.PricingService.RateFor"),
            edges,
        )


class ZigStrategyResolutionTests(unittest.TestCase):
    def test_typed_receivers_disambiguate_container_methods(self):
        _syms, edges = _build_edges({
            "src/svc.zig": """
                pub const OdemeService = struct {
                    pub fn pay(self: *OdemeService, amount: u32) u32 { _ = self; return amount; }
                    pub fn run(self: *OdemeService) u32 { return self.pay(1); }
                };
                pub const FaturaService = struct {
                    pub fn pay(self: *FaturaService, amount: u32) u32 { _ = self; return amount; }
                };
                pub fn process_order(amount: u32) u32 {
                    var svc: OdemeService = undefined;
                    const y = OdemeService{};
                    return svc.pay(amount) + y.pay(amount);
                }
            """,
        })
        self.assertIn(("src/svc.zig", "OdemeService.run", "src/svc.zig", "OdemeService.pay"), edges)
        self.assertIn(("src/svc.zig", "process_order", "src/svc.zig", "OdemeService.pay"), edges)
        # self.pay on OdemeService must not fan out to FaturaService.pay.
        self.assertNotIn(
            ("src/svc.zig", "OdemeService.run", "src/svc.zig", "FaturaService.pay"),
            edges,
        )
        self.assertNotIn(
            ("src/svc.zig", "process_order", "src/svc.zig", "FaturaService.pay"),
            edges,
        )

    def test_unknown_receiver_and_self_do_not_fan_out(self):
        _syms, edges = _build_edges({
            "src/a.zig": """
                pub const A = struct {
                    pub fn save(self: *A) void { _ = self; }
                    pub fn run(self: *A, x: anytype) void {
                        _ = self;
                        _ = x;
                        self.save();
                        x.save();
                    }
                };
                pub const B = struct {
                    pub fn save(self: *B) void { _ = self; }
                };
            """,
        })
        self.assertIn(("src/a.zig", "A.run", "src/a.zig", "A.save"), edges)
        self.assertNotIn(("src/a.zig", "A.run", "src/a.zig", "B.save"), edges)

    def test_qualified_struct_initializer_resolves_cross_file(self):
        _syms, edges = _build_edges({
            "src/dep.zig": """
                pub const Money = struct {
                    pub fn charge(self: Money, x: i32) i32 { _ = self; return x; }
                };
            """,
            "src/main.zig": """
                const dep = @import("dep.zig");
                pub fn run() void {
                    var m = dep.Money{};
                    _ = m.charge(1);
                }
            """,
        })
        self.assertIn(("src/main.zig", "run", "src/dep.zig", "Money.charge"), edges)


if __name__ == "__main__":
    unittest.main()
