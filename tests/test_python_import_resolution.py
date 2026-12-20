"""Python import-resolution tests: qualified call edges and package re-exports.

Covers same-named symbol collisions across modules (import-qualified calls),
aliased and relative imports, package ``__init__.py`` re-export chains, and
preservation of local-definition precedence.
"""

import os
import sqlite3
import tempfile
import unittest


class _Ctx:
    class _L:
        def __init__(self, base):
            self.base_path = base
            self.settings = None
            self.file_count = 0
            self.index_manager = None

    class _R:
        def __init__(self, base):
            self.lifespan_context = _Ctx._L(base)

    class _C:
        def __init__(self, base):
            self.request_context = _Ctx._R(base)


class PythonImportResolutionTests(unittest.TestCase):
    def _build(self, files):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.indexing import get_index_manager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        mgr = get_index_manager()
        with sqlite3.connect(mgr.index_path) as conn:
            refs = set(conn.execute(
                "SELECT caller_symbol_id, called_symbol_id FROM refs"
            ))
        return tmp.name, ctx, refs

    def _impact_callers(self, ctx, target, symbol):
        from blindspot.services.context_engine_service import ContextEngineService

        result = ContextEngineService(ctx).get_context(
            target=target, intent="impact", symbol=symbol, include_source=False,
        )
        return {item["file"] for item in result.get("direct_callers", [])}

    def test_from_import_binds_only_imported_symbol(self):
        _repo, ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/b.py": "def charge(x):\n    return x * 2\n",
            "app/main.py": "from app.a import charge\ncharge(2)\n",
        })
        self.assertEqual(
            refs,
            {("app/main.py::__file_scope__", "app/a.py::charge")},
        )
        self.assertEqual(self._impact_callers(ctx, "app/a.py", "charge"), {"app/main.py"})
        self.assertEqual(self._impact_callers(ctx, "app/b.py", "charge"), set())

    def test_aliased_from_import_binds_to_original_target(self):
        _repo, ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/b.py": "def charge(x):\n    return x * 2\n",
            "app/main.py": "from app.a import charge as pay\npay(2)\n",
        })
        self.assertEqual(
            refs,
            {("app/main.py::__file_scope__", "app/a.py::charge")},
        )
        self.assertEqual(self._impact_callers(ctx, "app/a.py", "charge"), {"app/main.py"})
        self.assertEqual(self._impact_callers(ctx, "app/b.py", "charge"), set())

    def test_relative_import_resolves_from_caller_directory(self):
        _repo, ctx, refs = self._build({
            "app/__init__.py": "",
            "app/billing/__init__.py": "",
            "app/billing/service.py": "def charge(x):\n    return x\n",
            "app/billing/views.py": "from .service import charge\ncharge(1)\n",
        })
        self.assertEqual(
            refs,
            {("app/billing/views.py::__file_scope__", "app/billing/service.py::charge")},
        )
        self.assertEqual(
            self._impact_callers(ctx, "app/billing/service.py", "charge"),
            {"app/billing/views.py"},
        )

    def test_package_init_reexport_chain_resolves_to_definition(self):
        _repo, ctx, refs = self._build({
            "app/__init__.py": "",
            "app/billing/__init__.py": "from .service import charge\n",
            "app/billing/service.py": "def charge(x):\n    return x\n",
            "app/main.py": "from app.billing import charge\ncharge(2)\n",
        })
        self.assertEqual(
            refs,
            {("app/main.py::__file_scope__", "app/billing/service.py::charge")},
        )
        self.assertIn(
            "app/main.py",
            self._impact_callers(ctx, "app/billing/service.py", "charge"),
        )

    def test_ambiguous_bare_name_does_not_link_unimported_candidate(self):
        _repo, ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/b.py": "def charge(x):\n    return x * 2\n",
            "app/main.py": "from app.a import charge\ncharge(2)\n",
        })
        called_files = {called.split("::", 1)[0] for _caller, called in refs}
        self.assertEqual(called_files, {"app/a.py"})
        self.assertEqual(self._impact_callers(ctx, "app/b.py", "charge"), set())
        self.assertEqual(self._impact_callers(ctx, "app/a.py", "charge"), {"app/main.py"})

    def test_local_definition_wins_over_imported_name(self):
        from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

        repo, ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/main.py": (
                "from app.a import charge\n"
                "def charge(x):\n"
                "    return x\n"
                "charge(2)\n"
            ),
        })
        symbols, info = PythonParsingStrategy().parse_file(
            "app/main.py",
            "from app.a import charge\ndef charge(x):\n    return x\ncharge(2)\n",
        )
        self.assertIn(("__file_scope__", "charge"), {
            (c.split("::")[-1], t) for c, t in info.pending_calls
        })
        self.assertEqual(symbols["app/main.py::charge"].called_by, ["app/main.py::__file_scope__"])
        # The local call binds to the definition in the same file.
        self.assertIn(("app/main.py::__file_scope__", "app/main.py::charge"), refs)

    def test_class_method_call_behavior_unchanged(self):
        _repo, ctx, refs = self._build({
            "src/pricing.py": (
                "class Pricing:\n"
                "    def rate(self, x):\n"
                "        return x * 2\n"
                "    def total(self, x):\n"
                "        return self.rate(x)\n"
            ),
            "src/checkout.py": (
                "from src.pricing import Pricing\n"
                "def run():\n"
                "    return Pricing().rate(3)\n"
            ),
        })
        self.assertIn(("src/pricing.py::Pricing.total", "src/pricing.py::Pricing.rate"), refs)
        self.assertIn(("src/checkout.py::run", "src/pricing.py::Pricing.rate"), refs)

    def test_star_import_attributes_call_to_single_module(self):
        _repo, _ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/b.py": "def charge(x):\n    return x * 2\n",
            "app/main.py": "from app.a import *\ncharge(1)\n",
        })
        self.assertIn(("app/main.py::__file_scope__", "app/a.py::charge"), refs)
        self.assertNotIn(("app/main.py::__file_scope__", "app/b.py::charge"), refs)

    def test_star_import_ambiguous_two_modules_does_not_fan_out(self):
        _repo, _ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/b.py": "def charge(x):\n    return x * 2\n",
            "app/main.py": "from app.a import *\nfrom app.b import *\ncharge(1)\n",
        })
        self.assertFalse(
            [r for r in refs if r[1].startswith(("app/a.py::charge", "app/b.py::charge"))],
            f"Ambiguous star imports must not create edges: {refs}",
        )

    def test_star_import_local_definition_shadows(self):
        _repo, _ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def charge(x):\n    return x\n",
            "app/main.py": (
                "from app.a import *\n"
                "def charge(x):\n"
                "    return x * 3\n"
                "charge(1)\n"
            ),
        })
        self.assertIn(("app/main.py::__file_scope__", "app/main.py::charge"), refs)
        self.assertFalse(
            [r for r in refs if r[1].startswith("app/a.py::charge")],
            f"Local definition must shadow star import: {refs}",
        )

    def test_star_import_respects_module_all(self):
        _repo, _ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": (
                '__all__ = ["charge"]\n'
                "def charge(x):\n    return x\n"
                "def internal(x):\n    return x\n"
            ),
            "app/main.py": (
                "from app.a import *\n"
                "charge(1)\n"
                "internal(2)\n"
            ),
        })
        self.assertIn(("app/main.py::__file_scope__", "app/a.py::charge"), refs)
        self.assertFalse(
            [r for r in refs if r[1].startswith("app/a.py::internal")],
            f"Name excluded from __all__ must not resolve via star import: {refs}",
        )

    def test_star_import_all_exclusion_does_not_fall_through(self):
        _repo, _ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": (
                '__all__ = ["charge"]\n'
                "def charge(x):\n    return x\n"
                "def internal(x):\n    return x\n"
            ),
            "app/b.py": "def internal(x):\n    return x * 2\n",
            "app/main.py": (
                "from app.a import *\n"
                "internal(2)\n"
            ),
        })
        self.assertFalse(
            [r for r in refs if r[1].startswith(("app/a.py::internal", "app/b.py::internal"))],
            f"Hidden star-import name must not fall through to other modules: {refs}",
        )

    def test_star_import_without_all_keeps_existing_behavior(self):
        _repo, _ctx, refs = self._build({
            "app/__init__.py": "",
            "app/a.py": "def internal(x):\n    return x\n",
            "app/main.py": (
                "from app.a import *\n"
                "internal(2)\n"
            ),
        })
        self.assertIn(("app/main.py::__file_scope__", "app/a.py::internal"), refs)


if __name__ == "__main__":
    unittest.main()
