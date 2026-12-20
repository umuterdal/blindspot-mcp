import importlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from blindspot.adapters.language_syntax import get_language_syntax
from blindspot.adapters.project_structure import get_project_structure
from blindspot.adapters.symbol_resolver import SymbolResolver
from blindspot.services.context_engine_service import ContextEngineService


class _FakeLifespan:
    def __init__(self, base_path: str):
        self.base_path = base_path
        self.settings = None
        self.file_count = 0


class _FakeReqCtx:
    def __init__(self, base_path: str):
        self.lifespan_context = _FakeLifespan(base_path)


class _FakeCtx:
    def __init__(self, base_path: str):
        self.request_context = _FakeReqCtx(base_path)


class ContextEngineServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctx = _FakeCtx(self.tmp.name)
        self._write_project()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_project(self) -> None:
        with open(os.path.join(self.tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")

        with open(os.path.join(self.tmp.name, "service.py"), "w", encoding="utf-8") as f:
            f.write(
                "class Greeter:\n"
                "    def greet(self, name: str) -> str:\n"
                "        return format_name(name)\n"
                "\n"
                "def format_name(name: str) -> str:\n"
                "    return f'hello {name}'\n"
            )

        with open(os.path.join(self.tmp.name, "main.py"), "w", encoding="utf-8") as f:
            f.write(
                "from service import Greeter\n"
                "\n"
                "def run() -> str:\n"
                "    greeter = Greeter()\n"
                "    return greeter.greet('world')\n"
            )

    def test_project_intent_returns_snapshot(self):
        with patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.get_project_snapshot",
            return_value={
                "status": "success",
                "metrics": {"total_files": 2, "by_category": {"services": 1}},
                "hotspots": [{"file": "service.py", "lines": 20, "symbols": 2}],
                "classes": [{"name": "Greeter", "file": "service.py", "methods": 1}],
                "import_graph": {"main.py": ["service.Greeter"]},
            },
        ):
            result = ContextEngineService(self.ctx).get_context(intent="project")

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["intent"], "project")
        self.assertEqual(result["project"]["language"], "python")
        self.assertGreaterEqual(result["project_snapshot"]["metrics"]["total_files"], 2)

    def test_before_edit_symbol_returns_related_files_and_symbol_context(self):
        with patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.get_context_for_edit",
            return_value={
                "status": "success",
                "category": "services",
                "file_summary": {
                    "classes": ["Greeter"],
                    "functions": ["format_name"],
                    "methods": ["Greeter.greet"],
                    "imports": [],
                    "line_count": 6,
                },
                "impact_summary": {
                    "total_affected": 1,
                    "risk_level": "low",
                    "top_symbols": [{"symbol": "greet", "files": ["main.py"]}],
                },
                "ripple_effect": {
                    "risk_level": "low",
                    "total_files": 1,
                    "categories": ["other"],
                    "top_files": ["main.py"],
                },
            },
        ), patch(
            "blindspot.services.context_engine_service.CodeIntelligenceService.analyze_file",
            return_value={"file_path": "service.py", "line_count": 6},
        ), patch(
            "blindspot.services.context_engine_service.CodeIntelligenceService.get_symbol_body",
            return_value={
                "status": "success",
                "type": "method",
                "line": 2,
                "end_line": 3,
                "signature": "def greet(self, name: str) -> str",
                "canonical_name": "Greeter.greet",
                "match_type": "qualified_suffix",
                "cross_file_callers": [{"file": "main.py", "line": 5, "text": "return greeter.greet('world')"}],
            },
        ), patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.find_references",
            return_value={
                "status": "success",
                "total": 1,
                "references": [{"file": "main.py", "category": "other", "count": 1}],
            },
        ), patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.get_symbol_change_context",
            return_value={
                "status": "success",
                "direct_callers": [
                    {
                        "file": "main.py",
                        "category": "other",
                        "count": 1,
                        "strongest_usage": "method_call",
                        "usage_types": ["method_call"],
                        "snippets": [{"line": 5, "type": "method_call", "snippet": "return greeter.greet('world')"}],
                    }
                ],
                "indirect_dependents": [
                    {
                        "file": "tests/test_main.py",
                        "category": "tests",
                        "via": ["main.py"],
                        "symbols": ["run"],
                        "count": 1,
                    }
                ],
                "blast_radius": {
                    "risk_level": "medium",
                    "risk_score": 8.5,
                    "direct_files": 1,
                    "direct_usages": 1,
                    "indirect_files": 1,
                    "total_files": 2,
                    "categories": ["other", "tests"],
                    "high_risk_files": [],
                },
                "risk_reasons": [
                    "Symbol is used directly in 1 files.",
                    "Second-order dependency chain detected through 1 indirect dependents.",
                ],
                "safe_edit_hints": [
                    "Inspect the top direct callers first: main.py.",
                    "Re-check files that depend on direct callers; they can break even if first-order callers compile.",
                ],
            },
        ):
            result = ContextEngineService(self.ctx).get_context(
                target="service.py",
                intent="before_edit",
                symbol="greet",
                include_source=False,
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["confidence"], "high")
        self.assertIn("confidence_details", result)
        self.assertEqual(result["confidence_details"]["level"], "high")
        self.assertTrue(result["symbol_context"]["found"])
        self.assertEqual(result["symbol_context"]["type"], "method")
        self.assertEqual(result["symbol_context"]["canonical_name"], "Greeter.greet")
        self.assertIn("main.py", result["related_files"])
        self.assertIn("tests/test_main.py", result["related_files"])
        self.assertGreaterEqual(len(result["related_file_reasons"]), 2)
        self.assertTrue(result["edit_plan"]["steps"])
        self.assertEqual(result["impact_context"]["symbol_impact"]["risk_level"], "low")
        self.assertEqual(result["blast_radius"]["risk_level"], "medium")
        self.assertEqual(result["direct_callers"][0]["file"], "main.py")
        self.assertEqual(result["indirect_dependents"][0]["file"], "tests/test_main.py")
        self.assertGreaterEqual(len(result["risk_reasons"]), 1)
        self.assertGreaterEqual(len(result["safe_edit_hints"]), 1)
        self.assertIn("relationship_buckets", result)
        self.assertIn("service.py", result["relationship_buckets"]["certain"])
        self.assertIn("tests/test_main.py", result["relationship_buckets"]["probable"])
        first_reason = result["related_file_reasons"][0]
        self.assertIn("certainty", first_reason)
        self.assertIn("evidence_type", first_reason)
        self.assertIn("evidence_strength", first_reason)

    def test_signature_change_context_builds_coordinated_edit_plan(self):
        with patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.get_context_for_edit",
            return_value={
                "status": "success",
                "category": "services",
                "file_summary": {"classes": [], "functions": ["format_name"], "methods": [], "imports": [], "line_count": 6},
                "impact_summary": {"total_affected": 1, "risk_level": "low", "top_symbols": [{"symbol": "format_name", "files": ["main.py"]}]},
                "ripple_effect": {"risk_level": "medium", "total_files": 1, "categories": ["other"], "top_files": ["main.py"]},
            },
        ), patch(
            "blindspot.services.context_engine_service.CodeIntelligenceService.analyze_file",
            return_value={"file_path": "service.py", "line_count": 6},
        ), patch(
            "blindspot.services.context_engine_service.CodeIntelligenceService.get_symbol_body",
            return_value={
                "status": "success",
                "type": "function",
                "line": 5,
                "end_line": 6,
                "signature": "def format_name(name: str) -> str",
                "canonical_name": "format_name",
                "match_type": "exact",
                "cross_file_callers": [{"file": "main.py", "line": 5, "text": "return format_name(name)"}],
            },
        ), patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.find_references",
            return_value={"status": "success", "total": 1, "references": [{"file": "main.py", "category": "other", "count": 1}]},
        ), patch(
            "blindspot.services.context_engine_service.GenericIntelligenceService.get_symbol_change_context",
            return_value={
                "status": "success",
                "canonical_symbol": "format_name",
                "direct_callers": [{"file": "main.py", "category": "other", "count": 1, "strongest_usage": "method_call", "usage_types": ["method_call"], "snippets": []}],
                "indirect_dependents": [{"file": "tests/test_main.py", "category": "tests", "via": ["main.py"], "symbols": ["run"], "count": 1}],
                "blast_radius": {"risk_level": "medium", "risk_score": 9.2, "direct_files": 1, "direct_usages": 1, "indirect_files": 1, "total_files": 2, "categories": ["other", "tests"], "high_risk_files": []},
                "risk_reasons": ["Second-order dependency chain detected through 1 indirect dependents."],
                "safe_edit_hints": ["Inspect the top direct callers first: main.py."],
            },
        ):
            result = ContextEngineService(self.ctx).get_context(
                target="service.py",
                intent="before_edit",
                symbol="format_name",
                include_source=False,
                change_type="signature_change",
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["change_type"], "signature_change")
        self.assertEqual(result["edit_plan"]["coordination_level"], "high")
        self.assertIn("Update all direct callers in the same patch", " ".join(result["edit_plan"]["steps"]))
        self.assertEqual(result["target"]["canonical_symbol"], "format_name")


class ServerToolSurfaceTests(unittest.TestCase):
    def test_server_exposes_only_core_context_tools(self):
        server = importlib.import_module("blindspot.server")
        server = importlib.reload(server)

        tools = {tool.name for tool in server.mcp._tool_manager.list_tools()}

        self.assertEqual(tools, set(server.CORE_CONTEXT_TOOL_NAMES))
        self.assertIn("get_context", tools)
        self.assertNotIn("safe_implement", tools)
        self.assertNotIn("get_context_for_edit", tools)


class _FakeIndexManager:
    def __init__(self, summaries):
        self._summaries = summaries

    def find_files(self, _pattern):
        return list(self._summaries.keys())

    def get_file_summary(self, rel_path):
        return self._summaries.get(rel_path)


class SymbolResolverDependencyTests(unittest.TestCase):
    def test_symbol_change_context_includes_test_dependents_outside_scan_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as handle:
                handle.write("language: python\nscan_dirs:\n  app: app\n")

            os.makedirs(os.path.join(tmp, "app"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "tests"), exist_ok=True)

            with open(os.path.join(tmp, "app", "orders.py"), "w", encoding="utf-8") as handle:
                handle.write(
                    "class OrderService:\n"
                    "    def total_for(self, subtotal: float, tier: str) -> float:\n"
                    "        return subtotal\n"
                )
            with open(os.path.join(tmp, "app", "api.py"), "w", encoding="utf-8") as handle:
                handle.write(
                    "from app.orders import OrderService\n\n"
                    "def quote_total(subtotal: float, tier: str) -> float:\n"
                    "    service = OrderService()\n"
                    "    return service.total_for(subtotal, tier)\n"
                )
            with open(os.path.join(tmp, "tests", "test_orders.py"), "w", encoding="utf-8") as handle:
                handle.write(
                    "from app.api import quote_total\n\n"
                    "def test_quote_total_for_vip():\n"
                    "    assert quote_total(100, 'vip') == 100\n"
                )

            structure = get_project_structure(tmp)
            resolver = SymbolResolver(
                tmp,
                structure,
                index_manager=_FakeIndexManager(
                    {
                        "app/orders.py": {
                            "functions": [
                                {"name": "total_for", "line": 2, "end_line": 3, "signature": "def total_for(self, subtotal, tier):"}
                            ],
                            "methods": [],
                            "classes": [{"name": "OrderService", "line": 1, "end_line": 3, "signature": "class OrderService:"}],
                            "imports": [],
                            "line_count": 3,
                        },
                        "app/api.py": {
                            "functions": [
                                {"name": "quote_total", "line": 3, "end_line": 5, "signature": "def quote_total(subtotal, tier):"}
                            ],
                            "methods": [],
                            "classes": [],
                            "imports": ["app.orders.OrderService"],
                            "line_count": 5,
                        },
                        "tests/test_orders.py": {
                            "functions": [{"name": "test_quote_total_for_vip", "line": 3, "end_line": 4, "signature": "def test_quote_total_for_vip():"}],
                            "methods": [],
                            "classes": [],
                            "imports": ["app.api.quote_total"],
                            "line_count": 4,
                        },
                    }
                ),
            )

            result = resolver.get_symbol_change_context("app/orders.py", "total_for")

            self.assertEqual(result["status"], "success")
            self.assertEqual(result["direct_callers"][0]["file"], "app/api.py")
            self.assertEqual(result["indirect_dependents"][0]["file"], "tests/test_orders.py")
            self.assertEqual(result["indirect_dependents"][0]["category"], "tests")
            self.assertIn(
                "Second-order dependency chain detected through 1 indirect dependents.",
                result["risk_reasons"],
            )


class MultiLanguageSupportTests(unittest.TestCase):
    def test_flutter_project_structure_detects_framework_and_scan_surface(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "lib", "services"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "lib", "screens"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "test"), exist_ok=True)
            with open(os.path.join(tmp, "pubspec.yaml"), "w", encoding="utf-8") as handle:
                handle.write(
                    "name: sample_app\n"
                    "dependencies:\n"
                    "  flutter:\n"
                    "    sdk: flutter\n"
                )

            structure = get_project_structure(tmp)

            self.assertEqual(structure.language, "dart")
            self.assertEqual(structure.framework, "flutter")
            self.assertIn(".dart", structure.source_extensions)
            self.assertEqual(structure.scan_dirs["services"], "lib/services")
            self.assertEqual(structure.scan_dirs["controllers"], "lib/screens")
            self.assertEqual(structure.scan_dirs["tests"], "test")

    def test_react_native_project_structure_detects_framework_and_navigation_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "screens"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "navigation"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "__tests__"), exist_ok=True)
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as handle:
                handle.write(
                    '{'
                    '"dependencies":{"react-native":"0.76.0","react":"19.0.0"}'
                    '}'
                )

            structure = get_project_structure(tmp)

            self.assertEqual(structure.language, "javascript")
            self.assertEqual(structure.framework, "reactnative")
            self.assertEqual(structure.scan_dirs["routes"], "src/navigation")
            self.assertEqual(structure.scan_dirs["controllers"], "src/screens")
            self.assertEqual(structure.scan_dirs["tests"], "__tests__")

    def test_symfony_project_structure_detects_framework(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "Entity"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "Controller"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "tests"), exist_ok=True)
            with open(os.path.join(tmp, "composer.json"), "w", encoding="utf-8") as handle:
                handle.write(
                    '{'
                    '"require":{"php":"^8.2","symfony/framework-bundle":"^7.0"}'
                    '}'
                )

            structure = get_project_structure(tmp)

            self.assertEqual(structure.language, "php")
            self.assertEqual(structure.framework, "symfony")
            self.assertEqual(structure.scan_dirs["models"], "src/Entity")
            self.assertEqual(structure.scan_dirs["controllers"], "src/Controller")
            self.assertEqual(structure.scan_dirs["tests"], "tests")

    def test_language_syntax_handles_js_arrow_functions_and_dart_symbols(self):
        js_syntax = get_language_syntax("javascript")
        js_functions = js_syntax.find_function_declarations(
            "export const createRate = async (tier) => tier === 'vip' ? 0.8 : 1.0;\n"
        )
        self.assertEqual(js_functions[0]["name"], "createRate")

        dart_syntax = get_language_syntax("dart")
        dart_content = (
            "import 'package:flutter/widgets.dart';\n"
            "class CheckoutScreen extends StatefulWidget {}\n"
            "double rateFor(String tier) => tier == 'vip' ? 0.8 : 1.0;\n"
        )
        dart_classes = dart_syntax.find_class_declarations(dart_content)
        dart_functions = dart_syntax.find_function_declarations(dart_content)

        self.assertEqual(dart_classes[0]["name"], "CheckoutScreen")
        self.assertEqual(dart_functions[0]["name"], "rateFor")


class _FakeSearchIndexManager:
    """Test-only fake index manager wired into the ctx lifespan context.

    Returns deterministic co-change and BM25 results so the signal-
    enrichment logic in ``ContextEngineService`` can be exercised without
    building a real SQLite index.
    """

    def __init__(self, cochanged=None, search_hits=None):
        self._cochanged = list(cochanged or [])
        self._search_hits = list(search_hits or [])

    def find_cochanged_files(self, _target, limit=8):
        return list(self._cochanged[:limit])

    def search_symbols(self, _query, limit=20):
        return list(self._search_hits[:limit])


def _build_ctx_with_fake_index(base_path, *, cochanged=None, search_hits=None):
    ctx = _FakeCtx(base_path)
    ctx.request_context.lifespan_context.index_manager = _FakeSearchIndexManager(
        cochanged=cochanged, search_hits=search_hits,
    )
    return ctx


class SignalEnrichmentTests(unittest.TestCase):
    """Covers semantic fallback, co-change, free-text query, ranking."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(self.tmp.name, "service.py"), "w", encoding="utf-8") as f:
            f.write("def greet(name):\n    return 'hello ' + name\n")

    def tearDown(self):
        self.tmp.cleanup()

    # ---- shared mock stubs -------------------------------------------------

    def _patch_structural(self, direct_callers, indirect_dependents, risk_reasons=None):
        """Patch the structural analysis path to return canned results.

        Leaves semantic/cochange untouched so tests can exercise those
        signals independently.
        """
        edit_ctx = {
            "status": "success",
            "category": "services",
            "file_summary": {"classes": [], "functions": ["greet"], "methods": [], "imports": [], "line_count": 2},
            "impact_summary": {"total_affected": 0, "risk_level": "low", "top_symbols": []},
            "ripple_effect": {"risk_level": "low", "total_files": 0, "categories": [], "top_files": []},
        }
        symbol_body = {
            "status": "success",
            "type": "function",
            "line": 1,
            "end_line": 2,
            "signature": "def greet(name)",
            "canonical_name": "greet",
            "match_type": "exact",
            "docstring": None,
        }
        find_refs = {"status": "success", "total": len(direct_callers), "references": []}
        change_ctx = {
            "status": "success",
            "canonical_symbol": "greet",
            "direct_callers": direct_callers,
            "indirect_dependents": indirect_dependents,
            "blast_radius": {"risk_level": "low", "risk_score": 1.0,
                             "direct_files": len(direct_callers),
                             "indirect_files": len(indirect_dependents),
                             "total_files": len(direct_callers) + len(indirect_dependents),
                             "categories": ["other"], "high_risk_files": []},
            "risk_reasons": list(risk_reasons or []),
            "safe_edit_hints": [],
        }
        return (
            patch("blindspot.services.context_engine_service.GenericIntelligenceService.get_context_for_edit",
                  return_value=edit_ctx),
            patch("blindspot.services.context_engine_service.CodeIntelligenceService.analyze_file",
                  return_value={"file_path": "service.py", "line_count": 2}),
            patch("blindspot.services.context_engine_service.CodeIntelligenceService.get_symbol_body",
                  return_value=symbol_body),
            patch("blindspot.services.context_engine_service.GenericIntelligenceService.find_references",
                  return_value=find_refs),
            patch("blindspot.services.context_engine_service.GenericIntelligenceService.get_symbol_change_context",
                  return_value=change_ctx),
        )

    def _run_get_context(self, ctx, **overrides):
        kwargs = {
            "target": "service.py",
            "intent": "before_edit",
            "symbol": "greet",
            "include_source": False,
            "max_related": 10,
        }
        kwargs.update(overrides)
        return ContextEngineService(ctx).get_context(**kwargs)

    # ---- 1. Semantic fallback ---------------------------------------------

    def test_semantic_fallback_appears_when_structural_lane_is_thin(self):
        """FN guard: when structural returns 0 callers, semantic top hits
        must still populate related_file_reasons so the agent is not
        stranded. Role must be ``semantic_related`` — never ``direct_caller``.
        """
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "sid-1", "file": "billing/refund.py",
                 "short_name": "issue_refund", "score": 11.0},
                {"symbol_id": "sid-2", "file": "billing/ledger.py",
                 "short_name": "record_entry", "score": 8.5},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        roles = {r.get("role") for r in result["related_file_reasons"]}
        self.assertIn("semantic_related", roles)
        semantic_files = {
            r["file"] for r in result["related_file_reasons"]
            if r.get("role") == "semantic_related"
        }
        self.assertIn("billing/refund.py", semantic_files)
        # FP guard: target file itself must never be labelled semantic_related
        self.assertNotIn("service.py", semantic_files)

    def test_semantic_fallback_suppressed_when_strong_structural_signal(self):
        """FP guard: 3+ structural hits must suppress the semantic lane so
        tangential BM25 matches do not dilute the direct-impact picture.
        """
        direct_callers = [
            {"file": f"app/caller_{i}.py", "category": "other", "count": 1,
             "strongest_usage": "method_call", "usage_types": ["method_call"], "snippets": []}
            for i in range(3)
        ]
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "noise", "file": "unrelated/module.py",
                 "short_name": "unrelated", "score": 9.0},
            ],
        )
        patches = self._patch_structural(direct_callers=direct_callers, indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        roles = [r.get("role") for r in result["related_file_reasons"]]
        self.assertNotIn("semantic_related", roles)

    # ---- 2. Co-change signal ---------------------------------------------

    def test_cochange_below_threshold_is_quiet_in_risk_reasons(self):
        """FP guard: a single co-changed sibling must not trigger a risk
        entry. Only sustained multi-peer patterns should escalate.
        """
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            cochanged=[{"peer": "tests/test_service.py", "count": 1, "last_seen": "2025-12-01"}],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        joined = " ".join(result.get("risk_reasons", []))
        self.assertNotIn("historically co-changes", joined)

    def test_cochange_above_threshold_adds_risk_and_related_file_entry(self):
        """FN guard: when 5+ peers each with count >= 4 exist, the signal
        must surface in BOTH risk_reasons (so agents plan coordinated
        edits) AND related_file_reasons with role=co_change.
        """
        cochanged = [
            {"peer": f"templates/view_{i}.html", "count": 4 + i, "last_seen": "2025-12-01"}
            for i in range(6)
        ]
        ctx = _build_ctx_with_fake_index(self.tmp.name, cochanged=cochanged)
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        joined = " ".join(result.get("risk_reasons", []))
        self.assertIn("historically co-changes", joined)
        roles = {r.get("role") for r in result["related_file_reasons"]}
        self.assertIn("co_change", roles)

    # ---- 3. Free-text intent resolution ----------------------------------

    def test_query_without_target_resolves_via_bm25_and_echoes_alternatives(self):
        """FN guard: agent supplies natural language only — engine must
        resolve target/symbol from BM25 top hit and expose alternatives
        so the caller can audit the inference.
        """
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "svc-greet", "file": "service.py",
                 "short_name": "greet", "score": 12.3},
                {"symbol_id": "alt", "file": "other.py",
                 "short_name": "something_else", "score": 6.1},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                query="greet user by name",
                intent="before_edit",
                include_source=False,
            )

        self.assertIn("query_resolution", result)
        self.assertEqual(result["query_resolution"]["target"], "service.py")
        self.assertEqual(result["query_resolution"]["symbol"], "greet")
        self.assertGreaterEqual(len(result["query_resolution"].get("alternatives", [])), 1)
        self.assertIn("selection_reason", result["query_resolution"])
        self.assertIn("rejected_reason", result["query_resolution"]["alternatives"][0])

    def test_query_prefers_source_hit_over_fixture_when_scores_are_close(self):
        """FP guard: eval/fixture hits often share many lexical tokens with
        implementation helpers. Query resolution must still prefer a real
        source file over a nearby fixture unless the query explicitly asks
        for fixture/eval content.
        """
        os.makedirs(os.path.join(self.tmp.name, "src"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "evals", "fixtures", "ts_case"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "src", "strategy.py"), "w", encoding="utf-8") as handle:
            handle.write("def _capture_constructor_body_assignments():\n    return None\n")
        with open(
            os.path.join(self.tmp.name, "evals", "fixtures", "ts_case", "controller_fixture.py"),
            "w",
            encoding="utf-8",
        ) as handle:
            handle.write("class FixtureController:\n    def __init__(self):\n        pass\n")
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "fixture-top", "file": "evals/fixtures/ts_case/controller_fixture.py",
                 "short_name": "FixtureController.constructor", "score": 9.6},
                {"symbol_id": "source-next", "file": "src/strategy.py",
                 "short_name": "_capture_constructor_body_assignments", "score": 9.1},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                query="typescript constructor body dependency injection call resolution",
                intent="before_edit",
                include_source=False,
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            result["query_resolution"]["target"],
            "src/strategy.py",
        )
        self.assertEqual(result["query_resolution"]["path_role"], "source")

    def test_query_with_no_match_returns_needs_target_and_candidates(self):
        """FP guard: when BM25 cannot confidently resolve anything, the
        engine must not fabricate a target. It must surface ``needs_target``
        with the raw candidate list so the agent can choose or refine.
        """
        ctx = _build_ctx_with_fake_index(self.tmp.name, search_hits=[])
        result = ContextEngineService(ctx).get_context(
            query="totally unindexed concept xyz",
            intent="before_edit",
        )
        self.assertEqual(result["status"], "needs_target")
        self.assertIn("query", result)
        self.assertIsInstance(result.get("query_candidates", []), list)

    def test_query_abstains_when_top_candidates_are_ambiguous(self):
        """FP guard: if the top two source candidates are too close, the
        engine must not invent a winner. ``needs_target`` is safer than a
        low-margin guess that sends the agent into the wrong file.
        """
        os.makedirs(os.path.join(self.tmp.name, "app"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "app", "auth_service.py"), "w", encoding="utf-8") as handle:
            handle.write("def authenticate(token):\n    return token\n")
        with open(os.path.join(self.tmp.name, "app", "provider_auth.py"), "w", encoding="utf-8") as handle:
            handle.write("def authenticate(token):\n    return token\n")
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "a", "file": "app/auth_service.py",
                 "short_name": "authenticate", "score": 8.0},
                {"symbol_id": "b", "file": "app/provider_auth.py",
                 "short_name": "authenticate", "score": 7.96},
            ],
        )
        result = ContextEngineService(ctx).get_context(
            query="authenticate",
            intent="before_edit",
            include_source=False,
        )
        self.assertEqual(result["status"], "needs_target")
        self.assertGreaterEqual(len(result.get("query_candidates", [])), 2)

    def test_query_prefers_language_matched_source_when_multiple_helpers_exist(self):
        """FN guard: when several source helpers implement the same idea in
        different languages, an explicit language token in the query must
        lift the matching implementation above unrelated languages.
        """
        os.makedirs(os.path.join(self.tmp.name, "blindspot", "indexing", "strategies"), exist_ok=True)
        for filename in ("php_strategy.py", "javascript_strategy.py", "typescript_strategy.py"):
            with open(
                os.path.join(self.tmp.name, "blindspot", "indexing", "strategies", filename),
                "w",
                encoding="utf-8",
            ) as handle:
                handle.write("def _capture_constructor_body_assignments():\n    return None\n")
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "php", "file": "blindspot/indexing/strategies/php_strategy.py",
                 "short_name": "PHPParsingStrategy._capture_constructor_body_assignments", "score": 17.5},
                {"symbol_id": "js", "file": "blindspot/indexing/strategies/javascript_strategy.py",
                 "short_name": "JavaScriptParsingStrategy._capture_constructor_body_assignments", "score": 17.0},
                {"symbol_id": "ts", "file": "blindspot/indexing/strategies/typescript_strategy.py",
                 "short_name": "TypeScriptParsingStrategy._capture_constructor_body_assignments", "score": 14.7},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                query="typescript constructor body dependency injection call resolution",
                intent="before_edit",
                include_source=False,
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            result["query_resolution"]["target"],
            "blindspot/indexing/strategies/typescript_strategy.py",
        )

    def test_query_language_token_matches_file_suffix_when_path_has_no_language(self):
        """A language token like "ruby" must lift src/pricing.rb even though
        neither path nor symbol name contains the word "ruby"."""
        os.makedirs(os.path.join(self.tmp.name, "src"), exist_ok=True)
        for name, body in (
            ("pricing.rb", "def rate\n  1\nend\n"),
            ("pricing.py", "def rate():\n    return 1\n"),
        ):
            with open(os.path.join(self.tmp.name, "src", name), "w", encoding="utf-8") as handle:
                handle.write(body)
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "py", "file": "src/pricing.py", "short_name": "rate", "score": 5.0},
                {"symbol_id": "rb", "file": "src/pricing.rb", "short_name": "rate", "score": 5.0},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                query="ruby rate", intent="before_edit", include_source=False,
            )

        self.assertIn(result["status"], ("success", "needs_target"))
        candidates = result.get("query_candidates") or []
        target = (result.get("query_resolution") or {}).get("target")
        if target:
            self.assertEqual(target, "src/pricing.rb")
        else:
            self.assertEqual(candidates[0]["file"], "src/pricing.rb")

    def test_query_prefers_source_candidate_over_test_candidate_when_query_is_not_test_related(self):
        """FP guard: exact token overlap inside a test symbol must not beat
        the best source implementation unless the query explicitly asks for
        test/spec content.
        """
        os.makedirs(os.path.join(self.tmp.name, "src", "main", "java", "com", "example", "controller"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "src", "test", "java", "com", "example", "controller"), exist_ok=True)
        with open(
            os.path.join(self.tmp.name, "src", "main", "java", "com", "example", "controller", "CheckoutController.java"),
            "w",
            encoding="utf-8",
        ) as handle:
            handle.write("class CheckoutController { double quoteTotal() { return 0; } }\n")
        with open(
            os.path.join(self.tmp.name, "src", "test", "java", "com", "example", "controller", "CheckoutControllerTest.java"),
            "w",
            encoding="utf-8",
        ) as handle:
            handle.write("class CheckoutControllerTest { void testQuoteTotal() {} }\n")
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "test", "file": "src/test/java/com/example/controller/CheckoutControllerTest.java",
                 "short_name": "CheckoutControllerTest.testQuoteTotal", "score": 5.65},
                {"symbol_id": "source", "file": "src/main/java/com/example/controller/CheckoutController.java",
                 "short_name": "CheckoutController.quoteTotal", "score": 5.55},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                query="pricing quote total",
                intent="before_edit",
                include_source=False,
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            result["query_resolution"]["target"],
            "src/main/java/com/example/controller/CheckoutController.java",
        )

    def test_query_prefers_framework_controller_method_for_route_like_laravel_query(self):
        """Free-text route/controller queries should resolve to the owning
        controller method instead of abstaining or drifting into support
        paths like routes/web.php.
        """
        with open(os.path.join(self.tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write(
                "language: php\n"
                "framework: laravel\n"
                "scan_dirs:\n"
                "  controllers: app/Http/Controllers\n"
                "  routes: routes\n"
            )
        os.makedirs(os.path.join(self.tmp.name, "app", "Http", "Controllers"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "routes"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "app", "Http", "Controllers", "HomeController.php"), "w", encoding="utf-8") as handle:
            handle.write("<?php class HomeController { public function index() {} }\n")
        with open(os.path.join(self.tmp.name, "routes", "web.php"), "w", encoding="utf-8") as handle:
            handle.write("<?php Route::get('/', [HomeController::class, 'index']);\n")
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "route", "file": "routes/web.php", "short_name": "web", "score": 6.25},
                {"symbol_id": "home-index", "file": "app/Http/Controllers/HomeController.php",
                 "short_name": "HomeController.index", "score": 5.82},
                {"symbol_id": "home-class", "file": "app/Http/Controllers/HomeController.php",
                 "short_name": "HomeController", "score": 5.61},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                query="laravel homepage route controller index method web php",
                intent="before_edit",
                include_source=False,
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            result["query_resolution"]["target"],
            "app/Http/Controllers/HomeController.php",
        )
        self.assertEqual(result["query_resolution"]["symbol"], "index")

    # ---- 4. Ranking stability --------------------------------------------

    def test_ranking_priority_order_direct_caller_over_all_auxiliary_signals(self):
        """FP guard against ranking drift. When direct_caller,
        indirect_dependent, co_change and semantic_related all coexist,
        their priorities must respect: direct > indirect > co_change >
        semantic. Agents trust the first entries; drift here would
        silently push noisy signals above structural truth.
        """
        direct_callers = [
            {"file": "app/api.py", "category": "other", "count": 1,
             "strongest_usage": "method_call", "usage_types": ["method_call"], "snippets": []},
        ]
        indirect_dependents = [
            {"file": "tests/test_api.py", "category": "tests",
             "via": ["app/api.py"], "symbols": ["run"], "count": 1},
        ]
        # Force semantic_related to qualify by keeping structural hits
        # below the fallback threshold (structural_count < 3: one direct
        # + one indirect = 2, triggers the semantic lane).
        cochanged = [
            {"peer": "docs/api.md", "count": 2, "last_seen": "2025-12-01"},
        ]
        search_hits = [
            {"symbol_id": "hit", "file": "unrelated/helper.py",
             "short_name": "helper", "score": 7.0},
        ]
        ctx = _build_ctx_with_fake_index(
            self.tmp.name, cochanged=cochanged, search_hits=search_hits,
        )
        patches = self._patch_structural(
            direct_callers=direct_callers,
            indirect_dependents=indirect_dependents,
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        rr = result["related_file_reasons"]
        # definition is always top (priority 100); find where each role first appears
        role_first_index = {}
        for idx, item in enumerate(rr):
            role = item.get("role")
            if role and role not in role_first_index:
                role_first_index[role] = idx

        self.assertIn("direct_caller", role_first_index)
        self.assertIn("indirect_dependent", role_first_index)
        # Semantic must never appear before structural signals
        if "semantic_related" in role_first_index:
            self.assertLess(role_first_index["direct_caller"],
                            role_first_index["semantic_related"])
            self.assertLess(role_first_index["indirect_dependent"],
                            role_first_index["semantic_related"])
        if "co_change" in role_first_index:
            self.assertLess(role_first_index["direct_caller"],
                            role_first_index["co_change"])
            self.assertLess(role_first_index["indirect_dependent"],
                            role_first_index["co_change"])
        if "co_change" in role_first_index and "semantic_related" in role_first_index:
            self.assertLess(role_first_index["co_change"],
                            role_first_index["semantic_related"])

    def test_semantic_fallback_filters_fixture_and_test_paths_for_source_targets(self):
        """FP guard: semantic fallback should help a source edit, not yank
        the agent into fixtures or tests that merely share tokens.
        """
        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            search_hits=[
                {"symbol_id": "fixture", "file": "evals/fixtures/demo_case.py",
                 "short_name": "greet_case", "score": 10.0},
                {"symbol_id": "test", "file": "tests/test_service.py",
                 "short_name": "test_greet", "score": 9.8},
                {"symbol_id": "source", "file": "app/greeter_helpers.py",
                 "short_name": "format_greeting", "score": 8.0},
            ],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        semantic_files = {
            r["file"] for r in result["related_file_reasons"]
            if r.get("role") == "semantic_related"
        }
        self.assertIn("app/greeter_helpers.py", semantic_files)
        self.assertNotIn("evals/fixtures/demo_case.py", semantic_files)
        self.assertNotIn("tests/test_service.py", semantic_files)

    def test_framework_wiring_surfaces_route_file_as_probable_relation(self):
        """Laravel/Symfony-style route wiring is not a direct call edge but
        still matters for edits around controllers and their services. It
        must surface separately as a probable framework wiring relation.
        """
        with open(os.path.join(self.tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write(
                "language: php\n"
                "framework: laravel\n"
                "scan_dirs:\n"
                "  services: app/Services\n"
                "  controllers: app/Http/Controllers\n"
                "  routes: routes\n"
                "  tests: tests\n"
            )
        os.makedirs(os.path.join(self.tmp.name, "app", "Services"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "app", "Http", "Controllers"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "routes"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "app", "Services", "PricingService.php"), "w", encoding="utf-8") as f:
            f.write("<?php class PricingService { public function rateFor($tier) {} }\n")
        with open(os.path.join(self.tmp.name, "app", "Http", "Controllers", "CheckoutController.php"), "w", encoding="utf-8") as f:
            f.write("<?php class CheckoutController { public function quote() {} }\n")
        with open(os.path.join(self.tmp.name, "routes", "web.php"), "w", encoding="utf-8") as f:
            f.write("<?php Route::post('/checkout', [CheckoutController::class, 'quote']);\n")

        ctx = _build_ctx_with_fake_index(self.tmp.name)
        direct_callers = [
            {"file": "app/Http/Controllers/CheckoutController.php", "category": "controllers", "count": 1,
             "strongest_usage": "method_call", "usage_types": ["method_call"], "snippets": []},
        ]
        patches = self._patch_structural(direct_callers=direct_callers, indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                target="app/Services/PricingService.php",
                intent="before_edit",
                symbol="rateFor",
                include_source=False,
            )

        route_reason = next(
            (item for item in result["related_file_reasons"] if item.get("file") == "routes/web.php"),
            None,
        )
        self.assertIsNotNone(route_reason, result["related_file_reasons"])
        self.assertEqual(route_reason["role"], "framework_entrypoint")
        self.assertEqual(route_reason["certainty"], "probable")
        self.assertEqual(route_reason["evidence_type"], "framework_wiring")
        self.assertIn("routes/web.php", result["relationship_buckets"]["probable"])

    def test_framework_wiring_surfaces_bootstrap_file_as_probable_relation(self):
        with open(os.path.join(self.tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write(
                "language: php\n"
                "framework: laravel\n"
                "scan_dirs:\n"
                "  services: app/Services\n"
                "  bootstrap: bootstrap\n"
            )
        os.makedirs(os.path.join(self.tmp.name, "app", "Services"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "bootstrap"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "app", "Services", "PricingService.php"), "w", encoding="utf-8") as f:
            f.write("<?php class PricingService { public function rateFor($tier) {} }\n")
        with open(os.path.join(self.tmp.name, "bootstrap", "app.php"), "w", encoding="utf-8") as f:
            f.write("<?php app()->singleton(PricingService::class);\n")

        ctx = _build_ctx_with_fake_index(self.tmp.name)
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                target="app/Services/PricingService.php",
                intent="before_edit",
                symbol="rateFor",
                include_source=False,
            )

        bootstrap_reason = next(
            (item for item in result["related_file_reasons"] if item.get("file") == "bootstrap/app.php"),
            None,
        )
        self.assertIsNotNone(bootstrap_reason, result["related_file_reasons"])
        self.assertEqual(bootstrap_reason["role"], "framework_entrypoint")
        self.assertEqual(bootstrap_reason["certainty"], "probable")
        self.assertEqual(bootstrap_reason["evidence_type"], "framework_wiring")
        self.assertIn("bootstrap/app.php", result["relationship_buckets"]["probable"])

    def test_framework_paths_from_cochange_are_upgraded_to_wiring_when_content_matches(self):
        with open(os.path.join(self.tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write(
                "language: php\n"
                "framework: laravel\n"
                "scan_dirs:\n"
                "  services: app/Services\n"
                "  routes: routes\n"
            )
        os.makedirs(os.path.join(self.tmp.name, "app", "Services"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "routes"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "app", "Services", "SitemapService.php"), "w", encoding="utf-8") as f:
            f.write("<?php class SitemapService { public function pages() {} }\n")
        with open(os.path.join(self.tmp.name, "routes", "sitemap.php"), "w", encoding="utf-8") as f:
            f.write("<?php Route::get('/sitemap', [SitemapController::class, 'pages']);\n")

        ctx = _build_ctx_with_fake_index(
            self.tmp.name,
            cochanged=[{"peer": "routes/sitemap.php", "count": 4, "last_seen": "2026-04-01"}],
        )
        patches = self._patch_structural(direct_callers=[], indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = ContextEngineService(ctx).get_context(
                target="app/Services/SitemapService.php",
                intent="before_edit",
                symbol="pages",
                include_source=False,
            )

        route_reason = next(
            item for item in result["related_file_reasons"]
            if item.get("file") == "routes/sitemap.php"
        )
        self.assertEqual(route_reason["role"], "framework_entrypoint")
        self.assertEqual(route_reason["certainty"], "probable")
        self.assertEqual(route_reason["evidence_type"], "framework_wiring")

    def test_scan_only_direct_caller_is_not_marked_certain(self):
        ctx = _build_ctx_with_fake_index(self.tmp.name)
        direct_callers = [
            {
                "file": "database/migrations/2024_01_01_create_users.php",
                "category": "migrations",
                "count": 1,
                "evidence_source": "scan",
                "strongest_usage": "method_call",
                "usage_types": ["method_call"],
                "snippets": [{"line": 4, "type": "method_call", "snippet": "$table->index(['email']);"}],
            }
        ]
        patches = self._patch_structural(direct_callers=direct_callers, indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        migration_reason = next(
            item for item in result["related_file_reasons"]
            if item.get("file") == "database/migrations/2024_01_01_create_users.php"
        )
        self.assertEqual(migration_reason["role"], "direct_caller")
        self.assertEqual(migration_reason["certainty"], "probable")
        self.assertEqual(migration_reason["evidence_strength"], "medium")
        self.assertIn("supporting evidence", migration_reason["reason"])

    def test_index_backed_migration_direct_caller_is_not_marked_certain(self):
        ctx = _build_ctx_with_fake_index(self.tmp.name)
        direct_callers = [
            {
                "file": "database/migrations/2024_01_01_create_users.php",
                "category": "migrations",
                "count": 1,
                "evidence_source": "index",
                "strongest_usage": "method_call",
                "usage_types": ["method_call"],
                "snippets": [{"line": 3, "type": "method_call", "snippet": "public function up(): void {"}],
            }
        ]
        patches = self._patch_structural(direct_callers=direct_callers, indirect_dependents=[])
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = self._run_get_context(ctx)

        migration_reason = next(
            item for item in result["related_file_reasons"]
            if item.get("file") == "database/migrations/2024_01_01_create_users.php"
        )
        self.assertEqual(migration_reason["certainty"], "probable")
        self.assertEqual(migration_reason["evidence_strength"], "medium")


class CrossFileRefsFixtureRegressionTests(unittest.TestCase):
    """Ensure PHP and Java cross-file ``pending_calls`` still populate the
    ``refs`` table after semantic/co-change changes.

    FN guard: a regression here would silently reintroduce intra-file-only
    resolution for the two languages where it matters most for large
    backends (Laravel, Spring).
    """

    _REPO_ROOT = Path(__file__).resolve().parent.parent

    def _build_fixture(self, fixture_rel: str):
        src = self._REPO_ROOT / fixture_rel
        self.assertTrue(src.is_dir(), f"Missing fixture: {src}")
        tmp = Path(tempfile.mkdtemp(prefix="blindspot_fixtest_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        dest = tmp / src.name
        shutil.copytree(src, dest)
        # Build the SQLite index in the copy so the source fixture stays clean.
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager
        mgr = SQLiteIndexManager()
        mgr.set_project_path(str(dest))
        mgr.build_index(force_rebuild=True)
        return mgr

    def _load_ref_edges(self, mgr):
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT sc.path AS caller_file, cl.path AS called_file,
                       s_caller.short_name AS caller_name,
                       s_called.short_name AS called_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                JOIN files sc ON sc.id = s_caller.file_id
                JOIN files cl ON cl.id = s_called.file_id
                """
            ).fetchall()
        return [dict(caller_file=r[0], called_file=r[1],
                     caller_name=r[2], called_name=r[3]) for r in rows]

    def test_php_laravel_fixture_populates_cross_file_refs(self):
        mgr = self._build_fixture("evals/fixtures/php_laravel_impact")
        edges = self._load_ref_edges(mgr)
        cross_file = [e for e in edges if e["caller_file"] != e["called_file"]]
        self.assertGreaterEqual(
            len(cross_file), 1,
            f"Expected \u22651 cross-file PHP ref, got {edges}",
        )
        # Controller should call into the Service (pricing / total / quote).
        controller_to_service = [
            e for e in cross_file
            if "Controller" in e["caller_file"] and "Service" in e["called_file"]
        ]
        self.assertTrue(
            controller_to_service,
            f"Laravel controller->service edge missing. Edges: {cross_file}",
        )

    def test_java_spring_fixture_populates_cross_file_refs(self):
        mgr = self._build_fixture("evals/fixtures/java_spring_impact")
        edges = self._load_ref_edges(mgr)
        cross_file = [e for e in edges if e["caller_file"] != e["called_file"]]
        self.assertGreaterEqual(
            len(cross_file), 1,
            f"Expected \u22651 cross-file Java ref, got {edges}",
        )
        pricing_called = [
            e for e in cross_file if e["called_name"] == "PricingService.rateFor"
            or (e["called_name"] == "rateFor" and "PricingService" in e["called_file"])
        ]
        self.assertTrue(
            pricing_called,
            f"Expected rateFor callee across files. Edges: {cross_file}",
        )

    def test_ts_nestjs_fixture_indexes_classes_and_di_edges(self):
        """FN guard: TS strategy previously missed ``type_identifier``
        class names and constructor-injection parameter types, which
        meant NestJS services never linked to their controllers. If that
        regresses, cross-file callers in modern JS/TS backends vanish.
        """
        mgr = self._build_fixture("evals/fixtures/ts_nestjs_impact")

        with sqlite3.connect(mgr.index_path) as conn:
            class_rows = conn.execute(
                "SELECT s.short_name, f.path "
                "FROM symbols s JOIN files f ON f.id=s.file_id "
                "WHERE s.type='class'"
            ).fetchall()
        class_names = {row[0] for row in class_rows}
        self.assertIn("UsersController", class_names)
        self.assertIn("UsersService", class_names)
        self.assertIn("PrismaService", class_names)

        edges = self._load_ref_edges(mgr)
        di_edge = [
            e for e in edges
            if e["caller_name"] == "UsersController.constructor"
            and e["called_name"] == "UsersService"
        ]
        self.assertTrue(
            di_edge,
            f"Missing DI edge UsersController -> UsersService. Edges: {edges}",
        )
        cross_file_di = [e for e in di_edge if e["caller_file"] != e["called_file"]]
        self.assertTrue(
            cross_file_di,
            f"DI edge must cross file boundaries. Edges: {di_edge}",
        )

    def test_ts_nestjs_intent_query_surfaces_service_method(self):
        """FP guard for BM25 owner-token flooding. With the NestJS
        fixture indexed, a capability-style query (``find user by id``)
        must resolve to ``UsersService.findById`` rather than any
        incidental helper/class whose file path happens to share
        tokens with the query. Catches regressions in the intent
        reranker (type factor, method-name-match bonus).
        """
        mgr = self._build_fixture("evals/fixtures/ts_nestjs_impact")
        hits = mgr.search_symbols("find user by id", limit=5)
        self.assertTrue(hits, "BM25 returned no hits for a trivial query")
        top = hits[0]
        self.assertEqual(
            top.get("short_name"), "UsersService.findById",
            f"Expected UsersService.findById as top-1. Got: "
            f"{[(h.get('short_name'), h.get('score')) for h in hits]}",
        )
        self.assertEqual(top.get("type"), "method")

    def test_ts_owner_only_match_loses_to_method_name_match(self):
        """FP guard: when two candidates tie on owner tokens, the one
        whose method name also matches the query must win. This is the
        concrete BetweenUs failure mode: methods of
        ``ProviderTokenVerifierService`` flooding top-K on any
        ``provider token`` query regardless of what the method does.
        """
        mgr = self._build_fixture("evals/fixtures/ts_nestjs_impact")
        # ``find`` only matches the method name of ``UsersService.findById``
        # — other symbols in the fixture share no tokens. Method-name
        # match bonus should keep it at the top.
        hits = mgr.search_symbols("find", limit=5)
        self.assertTrue(hits)
        top = hits[0]
        self.assertEqual(top.get("short_name"), "UsersService.findById")

    def test_php_procedural_fixture_captures_top_level_and_typed_calls(self):
        """FN guard for three PHP call patterns that historically lost
        cross-file attribution:

        1. Top-level script calls (``SessionService::getInstance()`` in
           ``bootstrap.php``) — captured via the synthetic
           ``__file_scope__`` caller.
        2. Local-variable member calls (``$session->refresh(42)``) —
           receiver type recovered from a preceding ``$session =
           SessionService::getInstance()`` assignment.
        3. Constructor-promoted DI (``$this->payments->charge(...)``)
           — receiver type recovered from the promoted parameter on
           ``__construct``.

        FP note: the synthetic ``__file_scope__`` caller is filtered
        from BM25 ingestion and from the ``related_file_reasons``
        generic-hook list, so it does not leak into user-visible
        results.
        """
        mgr = self._build_fixture("evals/fixtures/php_procedural_impact")
        edges = self._load_ref_edges(mgr)

        def edge_present(caller: str, called: str) -> bool:
            return any(
                e["caller_name"] == caller and e["called_name"] == called
                for e in edges
            )

        self.assertTrue(
            edge_present("__file_scope__", "SessionService.getInstance"),
            f"Missing top-level scoped-call edge. Edges: {edges}",
        )
        self.assertTrue(
            edge_present("__file_scope__", "SessionService.refresh"),
            f"Missing local-variable typed member-call edge. Edges: {edges}",
        )
        self.assertTrue(
            edge_present("CheckoutController.pay", "PaymentService.charge"),
            f"Missing constructor-promoted DI edge. Edges: {edges}",
        )
        # Sibling method caller must also be captured — fixture asserts
        # the mixed-case direct_callers ordering below.
        self.assertTrue(
            edge_present("SessionWorker.process", "SessionService.refresh"),
            f"Missing in-method caller edge. Edges: {edges}",
        )

        # __file_scope__ must not leak into BM25 search results.
        for query in ("session", "refresh", "payment"):
            for hit in mgr.search_symbols(query, limit=10):
                self.assertNotEqual(
                    hit.get("short_name"), "__file_scope__",
                    f"Synthetic file-scope symbol leaked into search "
                    f"for query={query!r}",
                )

    def test_php_file_scope_caller_ranks_below_method_caller(self):
        """FP guard for procedural PHP noise in ``direct_callers``.

        ``SessionService.refresh`` is called from both:
            * ``SessionWorker.process`` (real in-method method_call)
            * ``bootstrap.php``         (synthetic file-scope call)

        After normalization the in-method caller must rank first and
        the file-scope caller must surface with its dedicated
        ``module_script`` usage tag — never as a peer ``method_call``.
        This preserves the procedural-entry-point signal while
        eliminating the noise that previously buried real callers on
        Laravel/WordPress-style repos.
        """
        import shutil
        import tempfile

        from blindspot.adapters.project_structure import get_project_structure
        from blindspot.adapters.symbol_resolver import SymbolResolver
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        src = Path("evals/fixtures/php_procedural_impact").resolve()
        tmp = Path(tempfile.mkdtemp(prefix="blindspot_file_scope_"))
        try:
            dest = tmp / src.name
            shutil.copytree(src, dest)
            mgr = SQLiteIndexManager()
            mgr.set_project_path(str(dest))
            mgr.build_index(force_rebuild=True)
            structure = get_project_structure(str(dest))
            resolver = SymbolResolver(str(dest), structure, index_manager=mgr)

            result = resolver.get_symbol_change_context(
                rel_path="app/Services/SessionService.php",
                symbol="refresh",
                change_type="modify",
            )
            direct_callers = result.get("direct_callers") or []

            self.assertGreaterEqual(
                len(direct_callers), 2,
                f"Expected both method_call and module_script callers, "
                f"got {direct_callers}",
            )
            first = direct_callers[0]
            second = direct_callers[1]
            self.assertEqual(
                first.get("strongest_usage"), "method_call",
                f"Real in-method caller must rank first. Got {direct_callers}",
            )
            self.assertEqual(
                second.get("strongest_usage"), "module_script",
                f"File-scope caller must rank below method_call. Got {direct_callers}",
            )
            self.assertIn(
                "SessionWorker",
                str(first.get("file", "")),
                f"Top caller should be SessionWorker.process host file. Got {first}",
            )
            self.assertEqual(
                second.get("file"), "bootstrap.php",
                f"module_script caller should be bootstrap.php. Got {second}",
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_php_legacy_di_resolves_cross_file_service_calls(self):
        """FN guard for two non-promoted PHP DI patterns whose receiver
        types previously could not be recovered:

        1. Traditional constructor-body assignment
           (``public function __construct(Foo $x) { $this->x = $x; }``
           → ``$this->x->bar()``).
        2. Typed class property only
           (``private Foo $x;`` with no matching ctor assignment
           → ``$this->x->bar()``).

        Both must emit ``Service.method`` cross-file edges so Laravel
        and Symfony projects that predate PHP 8.0 constructor promotion
        still get accurate ``direct_callers`` resolution.

        FP guard: opaque RHS in the ctor body (factories, ternaries) is
        intentionally ignored; the unit tests in the PHP strategy cover
        that path.
        """
        mgr = self._build_fixture("evals/fixtures/php_legacy_di_impact")
        edges = self._load_ref_edges(mgr)

        def edge_present(caller: str, called: str) -> bool:
            return any(
                e["caller_name"] == caller and e["called_name"] == called
                for e in edges
            )

        self.assertTrue(
            edge_present("LegacyCtorController.pay", "PaymentService.charge"),
            f"Ctor-body DI did not resolve PaymentService.charge. "
            f"Edges: {edges}",
        )
        self.assertTrue(
            edge_present("TypedPropController.log", "AuditService.record"),
            f"Typed class property alone did not resolve AuditService.record. "
            f"Edges: {edges}",
        )

    def test_php_generic_migration_method_name_does_not_surface_as_direct_caller(self):
        """Generic schema DSL calls like ``$table->index(...)`` must not
        surface as controller action callers just because the action is
        also named ``index``.
        """
        import tempfile

        from blindspot.adapters.project_structure import get_project_structure
        from blindspot.adapters.symbol_resolver import SymbolResolver
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        tmp = Path(tempfile.mkdtemp(prefix="blindspot_php_generic_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "app" / "Http" / "Controllers").mkdir(parents=True, exist_ok=True)
        (tmp / "routes").mkdir(parents=True, exist_ok=True)
        (tmp / "database" / "migrations").mkdir(parents=True, exist_ok=True)
        (tmp / ".blindspot.yaml").write_text(
            "language: php\n"
            "framework: laravel\n"
            "scan_dirs:\n"
            "  controllers: app/Http/Controllers\n"
            "  routes: routes\n"
            "  migrations: database/migrations\n",
            encoding="utf-8",
        )
        (tmp / "composer.json").write_text("{\"name\": \"demo/demo\"}\n", encoding="utf-8")
        (tmp / "artisan").write_text("#!/usr/bin/env php\n", encoding="utf-8")
        (tmp / "app" / "Http" / "Controllers" / "HomeController.php").write_text(
            "<?php\n"
            "class HomeController {\n"
            "    public function index() {\n"
            "        return 'ok';\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        (tmp / "routes" / "web.php").write_text(
            "<?php\n"
            "Route::get('/', [HomeController::class, 'index']);\n",
            encoding="utf-8",
        )
        (tmp / "database" / "migrations" / "2024_01_01_000000_create_users.php").write_text(
            "<?php\n"
            "return new class {\n"
            "    public function up(): void {\n"
            "        Schema::table('users', function ($table) {\n"
            "            $table->index(['email']); // schema index, not HomeController@index\n"
            "        });\n"
            "    }\n"
            "};\n",
            encoding="utf-8",
        )

        mgr = SQLiteIndexManager()
        mgr.set_project_path(str(tmp))
        mgr.build_index(force_rebuild=True)
        structure = get_project_structure(str(tmp))
        resolver = SymbolResolver(str(tmp), structure, index_manager=mgr)

        refs = resolver.find_references(
            "index",
            scope="all",
            definition_file="app/Http/Controllers/HomeController.php",
        )
        ref_files = {item.get("file") for item in refs.get("references", [])}
        self.assertNotIn(
            "database/migrations/2024_01_01_000000_create_users.php",
            ref_files,
            f"Migration DSL method must not appear as controller direct caller. Got {refs}",
        )

        owner_refs = resolver.find_references(
            "index",
            scope="all",
            definition_file="app/Http/Controllers/HomeController.php",
            owner="HomeController",
        )
        owner_ref_files = {item.get("file") for item in owner_refs.get("references", [])}
        self.assertNotIn(
            "database/migrations/2024_01_01_000000_create_users.php",
            owner_ref_files,
            f"Owner-qualified lookup must also exclude migration DSL collisions. Got {owner_refs}",
        )

    def test_ts_variable_bound_calls_resolve_to_owning_class(self):
        """FN guard for four TS/NestJS receiver patterns that
        historically dropped their ``direct_caller`` attribution:

        1. Constructor-promoted DI
           (``constructor(private readonly payments: PaymentService)``
           → ``this.payments.charge(...)``).
        2. Explicit class field
           (``private notifications: NotificationService = new ...``
           → ``this.notifications.notify(...)``).
        3. Local ``new`` expression
           (``const extra = new PaymentService(); extra.charge(...)``).
        4. Explicit local type annotation
           (``const bonus: PaymentService = ...; bonus.charge(...)``).

        Each pattern must land a cross-file edge to the *owning class's*
        method in the refs table. Before this change, calls on the bare
        receiver name (``extra`` / ``bonus`` / ``this.payments``)
        resolved only to the unqualified method-name fallback and
        silently lost their file attribution when multiple classes
        shared a method name.
        """
        mgr = self._build_fixture("evals/fixtures/ts_variable_bound_calls")
        edges = self._load_ref_edges(mgr)

        def edge_present(caller: str, called: str) -> bool:
            return any(
                e["caller_name"] == caller and e["called_name"] == called
                for e in edges
            )

        # Patterns 1, 3, 4 all call ``PaymentService.charge`` — the
        # refs table dedupes per (caller, called) pair, so one edge
        # covers all three receivers.
        self.assertTrue(
            edge_present("OrdersController.placeOrder", "PaymentService.charge"),
            "Missing PaymentService.charge edge from constructor-promoted "
            f"DI / new-expr / annotated local. Edges: {edges}",
        )

        # Pattern 2: typed class field resolved through this.<prop>.
        self.assertTrue(
            edge_present(
                "OrdersController.placeOrder", "NotificationService.notify"
            ),
            "Missing NotificationService.notify edge from typed field "
            f"declaration. Edges: {edges}",
        )

    def test_ts_constructor_body_di_resolves_classic_and_mixed(self):
        """Legacy Angular / older Nest style DI where constructor params
        are NOT promoted. Three receiver shapes must all land
        class-qualified edges, and one opaque-RHS shape must stay
        unresolved so phantom property types never leak:

        1. Classic body assignment ``this.users = users`` where the
           RHS is a typed constructor parameter.
        2. Body instantiation ``this.audit = new AuditService()`` where
           the RHS is a ``new`` expression.
        3. Mixed style: one promoted param alongside one non-promoted
           param assigned in the body; both must resolve inside the same
           controller.
        4. FP guard: ``this.orphan = opaque`` where ``opaque: any`` has
           no user-defined type. A later ``this.orphan.get(...)`` must
           NOT produce an edge to any ``.get`` method.
        """
        mgr = self._build_fixture("evals/fixtures/ts_constructor_body_di")
        edges = self._load_ref_edges(mgr)

        def edge_present(caller: str, called: str) -> bool:
            return any(
                e["caller_name"] == caller and e["called_name"] == called
                for e in edges
            )

        # Classic: param-to-field body assignment resolves the owner.
        self.assertTrue(
            edge_present("ClassicUsersController.getOne", "UsersService.findById"),
            f"Missing UsersService.findById edge from classic param body "
            f"assignment. Edges: {edges}",
        )
        self.assertTrue(
            edge_present("ClassicUsersController.getOne", "Logger.info"),
            f"Missing Logger.info edge from classic param body assignment. "
            f"Edges: {edges}",
        )
        # Body instantiation with ``new`` resolves via _resolve_new_class_name.
        self.assertTrue(
            edge_present("ClassicUsersController.getOne", "AuditService.record"),
            f"Missing AuditService.record edge from ``this.audit = new ...`` "
            f"body assignment. Edges: {edges}",
        )

        # Mixed: promoted + body assignments must coexist on one ctor.
        self.assertTrue(
            edge_present("MixedUsersController.getOne", "UsersService.findById"),
            "Missing UsersService.findById edge from promoted param in "
            f"mixed controller. Edges: {edges}",
        )
        self.assertTrue(
            edge_present("MixedUsersController.getOne", "Logger.info"),
            "Missing Logger.info edge from non-promoted body assignment in "
            f"mixed controller. Edges: {edges}",
        )
        self.assertTrue(
            edge_present("MixedUsersController.getOne", "AuditService.record"),
            "Missing AuditService.record edge from ``new`` body assignment "
            f"in mixed controller. Edges: {edges}",
        )

        # FP guard: opaque RHS must not introduce a phantom property
        # type. ``this.orphan`` is never declared as a field and
        # ``this.orphan = opaque`` where ``opaque: any`` carries no
        # user-defined type, so the call site must stay unresolved.
        orphan_edges = [
            e for e in edges
            if e["caller_name"] == "ClassicUsersController.getOne"
            and e["called_name"].endswith(".get")
        ]
        self.assertEqual(
            orphan_edges, [],
            f"FP guard breach: opaque RHS produced a phantom ``.get`` edge. "
            f"Offending edges: {orphan_edges}",
        )

    def test_ts_non_ascii_symbols_preserved(self):
        """Doğruluk guard: tree-sitter indexes BYTES, so any TS source
        containing multi-byte characters (Turkish letters, em-dashes,
        smart quotes, bullets) previously corrupted every symbol
        declared after the first non-ASCII character. The strategy now
        slices the UTF-8 buffer directly via ``TraversalContext.text``,
        which must preserve exact symbol names and undamaged signatures.

        The fixture deliberately stacks heavy non-ASCII content in
        comments, class names, method names, parameter names and string
        literals. A regression here would manifest as mangled short_names
        like ``iparisController`` or truncated signatures like
        ``rocess(amount: number)`` which silently break every downstream
        consumer (refs lookup, direct_callers, get_symbol_body).
        """
        mgr = self._build_fixture("evals/fixtures/ts_non_ascii")

        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT s.short_name, s.type, s.signature
                FROM symbols s
                JOIN files f ON f.id = s.file_id
                """
            ).fetchall()

        symbols = {r[0]: {"type": r[1], "signature": r[2]} for r in rows}

        # Class names must be byte-exact. Turkish capital letters and
        # diacritics commonly occupy the first byte position in
        # identifiers, so any off-by-N slicing shows up immediately.
        for expected_class in ("ÖdemeService", "Günlükçü", "SiparişController"):
            self.assertIn(
                expected_class, symbols,
                f"Class {expected_class!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )
            self.assertEqual(symbols[expected_class]["type"], "class")

        # Method names must be byte-exact AND qualified with the
        # byte-exact class name.
        for expected_method in (
            "ÖdemeService.pay",
            "Günlükçü.info",
            "SiparişController.process",
            "SiparişController.constructor",
        ):
            self.assertIn(
                expected_method, symbols,
                f"Method {expected_method!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )

        # Signatures must survive intact — a mid-signature cut from
        # byte-drift would silently truncate method arity.
        self.assertEqual(
            symbols["SiparişController.process"]["signature"],
            "async process(amount: number): Promise<string> {",
        )
        self.assertEqual(
            symbols["ÖdemeService.pay"]["signature"],
            "pay(amount: number): Promise<string> {",
        )

        # Cross-file DI edges must land on the byte-exact owner class
        # names so refs resolution doesn't fall back to bare method
        # names (which would silently change blast_radius output).
        edges = self._load_ref_edges(mgr)

        def edge(caller: str, called: str) -> bool:
            return any(
                e["caller_name"] == caller and e["called_name"] == called
                for e in edges
            )

        self.assertTrue(
            edge("SiparişController.process", "ÖdemeService.pay"),
            f"Missing byte-exact cross-file edge from Turkish controller "
            f"to Turkish service. Edges: {edges}",
        )
        self.assertTrue(
            edge("SiparişController.process", "Günlükçü.info"),
            f"Missing byte-exact cross-file edge to ``Günlükçü.info``. "
            f"Edges: {edges}",
        )
    def test_java_non_ascii_symbols_preserved(self):
        """Doğruluk guard (Java): identical contract to the TS non-ASCII
        test. Java strategy now slices the UTF-8 buffer via
        ``TraversalContext.text``/``_slice`` instead of indexing the
        decoded ``str`` with tree-sitter byte offsets. The fixture
        stacks Turkish identifiers in class names, method names,
        parameters, comments and the package path so any residual
        str-slice drift surfaces as a mangled ``short_name``, a
        truncated signature, a corrupted import entry, or a cross-file
        edge landing on the wrong owner.
        """
        mgr = self._build_fixture("evals/fixtures/java_non_ascii")

        with sqlite3.connect(mgr.index_path) as conn:
            sym_rows = conn.execute(
                "SELECT short_name, type, signature FROM symbols"
            ).fetchall()
            import_rows = conn.execute(
                "SELECT path, imports FROM files"
            ).fetchall()

        symbols = {r[0]: {"type": r[1], "signature": r[2]} for r in sym_rows}

        for expected_class in ("ÖdemeService", "SiparişController"):
            self.assertIn(
                expected_class, symbols,
                f"Class {expected_class!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )
            self.assertEqual(symbols[expected_class]["type"], "class")

        for expected_method in (
            "ÖdemeService.ödemeAl",
            "SiparişController.işle",
        ):
            self.assertIn(
                expected_method, symbols,
                f"Method {expected_method!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )

        self.assertEqual(
            symbols["ÖdemeService.ödemeAl"]["signature"],
            "public String ödemeAl(int tutar) {",
        )
        self.assertEqual(
            symbols["SiparişController.işle"]["signature"],
            "public String işle(int tutar) {",
        )

        # Import paths must round-trip through byte slicing without
        # losing the non-ASCII package segment; otherwise cross-file
        # resolvers that key on import paths silently miss owners.
        controller_imports = next(
            json.loads(imports)
            for path, imports in import_rows
            if path.endswith("SiparişController.java")
        )
        self.assertIn("com.örnek.service.ÖdemeService", controller_imports)

        # Cross-file refs must land on the byte-exact Turkish owner.
        edges = self._load_ref_edges(mgr)
        cross_file = [
            e for e in edges
            if e["caller_name"] == "SiparişController.işle"
            and e["called_name"] == "ÖdemeService.ödemeAl"
            and e["caller_file"] != e["called_file"]
        ]
        self.assertTrue(
            cross_file,
            "Missing byte-exact cross-file Java edge "
            "SiparişController.işle -> ÖdemeService.ödemeAl. "
            f"Edges: {edges}",
        )


    def test_js_non_ascii_symbols_preserved(self):
        """Doğruluk guard (JavaScript): the JS strategy now routes every
        identifier/signature extraction through byte-sliced ``_get_node_text``
        and ``_get_js_function_signature`` instead of indexing the decoded
        ``str`` with tree-sitter byte offsets. The fixture stacks Turkish
        identifiers in class names, method names, parameters, constructor
        bodies and heavy non-ASCII comments (em-dash, smart quotes, bullets).
        A regression surfaces immediately as a mangled ``short_name`` or a
        truncated signature — either of which silently corrupts every
        downstream consumer that keys off symbol identity.
        """
        mgr = self._build_fixture("evals/fixtures/js_non_ascii")

        with sqlite3.connect(mgr.index_path) as conn:
            sym_rows = conn.execute(
                "SELECT short_name, type, signature FROM symbols"
            ).fetchall()

        symbols = {r[0]: {"type": r[1], "signature": r[2]} for r in sym_rows}

        for expected_class in ("ÖdemeService", "Günlükçü", "SiparişController"):
            self.assertIn(
                expected_class, symbols,
                f"Class {expected_class!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )
            self.assertEqual(symbols[expected_class]["type"], "class")

        for expected_method in (
            "ÖdemeService.ödemeAl",
            "Günlükçü.info",
            "SiparişController.işle",
            "SiparişController.constructor",
        ):
            self.assertIn(
                expected_method, symbols,
                f"Method {expected_method!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )

        self.assertEqual(
            symbols["ÖdemeService.ödemeAl"]["signature"],
            "ödemeAl(tutar) {",
        )
        self.assertEqual(
            symbols["Günlükçü.info"]["signature"],
            "info(mesaj) {",
        )
        self.assertEqual(
            symbols["SiparişController.işle"]["signature"],
            "işle(tutar) {",
        )

    def test_kotlin_non_ascii_symbols_preserved(self):
        """Doğruluk guard (Kotlin): two silent-corruption surfaces
        converge here. (1) ``_get_kotlin_function_signature`` /
        function-header fallback previously sliced ``context.content``
        (str) with tree-sitter byte offsets, so non-ASCII files before
        the target node dragged the window off by N bytes. (2)
        ``_clean_identifier`` and the package regex used ASCII-only
        character classes, truncating Unicode identifiers at the first
        non-ASCII byte (``Günlükçü`` → ``G``). The fixture exercises
        both: non-ASCII class/function names, non-ASCII package path,
        non-ASCII comments and a non-ASCII field type reference that
        must resolve to the byte-exact owner class.
        """
        mgr = self._build_fixture("evals/fixtures/kotlin_non_ascii")

        with sqlite3.connect(mgr.index_path) as conn:
            sym_rows = conn.execute(
                "SELECT short_name, type, signature FROM symbols"
            ).fetchall()
            file_rows = conn.execute(
                "SELECT path, package, imports FROM files"
            ).fetchall()

        symbols = {r[0]: {"type": r[1], "signature": r[2]} for r in sym_rows}

        for expected_class in ("ÖdemeService", "Günlükçü", "SiparişController"):
            self.assertIn(
                expected_class, symbols,
                f"Class {expected_class!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )
            self.assertEqual(symbols[expected_class]["type"], "class")

        for expected_method in (
            "ÖdemeService.ödemeAl",
            "Günlükçü.info",
            "SiparişController.işle",
        ):
            self.assertIn(
                expected_method, symbols,
                f"Method {expected_method!r} missing or mangled. "
                f"Indexed short_names: {sorted(symbols.keys())}",
            )

        self.assertEqual(
            symbols["ÖdemeService.ödemeAl"]["signature"],
            "fun ödemeAl(tutar: Int): String {",
        )
        self.assertEqual(
            symbols["SiparişController.işle"]["signature"],
            "fun işle(tutar: Int): String {",
        )

        # Package + imports must round-trip non-ASCII segments. The
        # package regex and the fallback import extractor both
        # previously whitelisted ASCII-only identifier chars.
        packages = {Path(r[0]).name: r[1] for r in file_rows}
        self.assertEqual(
            packages.get("SiparişController.kt"),
            "com.örnek.controller",
            f"Package mangled. Got: {packages}",
        )
        imports = next(
            json.loads(imp)
            for path, _pkg, imp in file_rows
            if path.endswith("SiparişController.kt")
        )
        self.assertIn("com.örnek.service.ÖdemeService", imports)
        self.assertIn("com.örnek.service.Günlükçü", imports)

        # Cross-file edges must land on the byte-exact Turkish owner.
        edges = self._load_ref_edges(mgr)
        self.assertTrue(
            any(
                e["caller_name"] == "SiparişController.işle"
                and e["called_name"] == "ÖdemeService.ödemeAl"
                and e["caller_file"] != e["called_file"]
                for e in edges
            ),
            f"Missing byte-exact cross-file Kotlin edge "
            f"SiparişController.işle -> ÖdemeService.ödemeAl. Edges: {edges}",
        )
        self.assertTrue(
            any(
                e["caller_name"] == "SiparişController.işle"
                and e["called_name"] == "Günlükçü.info"
                for e in edges
            ),
            f"Missing byte-exact Kotlin edge to Günlükçü.info. "
            f"Edges: {edges}",
        )

    def test_zig_non_ascii_symbols_and_line_numbers_preserved(self):
        """Doğruluk guard (Zig): Zig routes through
        ``base_strategy._extract_line_number`` and ``_safe_extract_text``,
        which previously indexed the decoded ``str`` with tree-sitter
        byte offsets. Any multi-byte content before a declaration
        shifted the newline count, so reported line numbers drifted past
        the real one — silently breaking ``get_symbol_body``, jump-to
        and every downstream consumer that keys off ``SymbolInfo.line``.
        This fixture packs heavy non-ASCII bytes (em-dash, smart quotes,
        bullets, Turkish letters) in the comment block before every
        declaration so any residual str-slice bug surfaces as an
        off-by-N line number or a mangled symbol name.
        """
        mgr = self._build_fixture("evals/fixtures/zig_non_ascii")

        with sqlite3.connect(mgr.index_path) as conn:
            sym_rows = conn.execute(
                "SELECT short_name, type, line, signature FROM symbols"
            ).fetchall()

        by_name = {r[0]: {"type": r[1], "line": r[2], "signature": r[3]} for r in sym_rows}
        # Methods inside a Zig container are owner-qualified
        # (`OdemeService.pay`), so match on the trailing segment.
        by_tail = {name.split(".")[-1]: item for name, item in by_name.items()}

        for expected in ("pay", "info", "process_order"):
            self.assertIn(
                expected, by_tail,
                f"Zig symbol {expected!r} missing or mangled. "
                f"Indexed short_names: {sorted(by_name.keys())}",
            )

        # Line numbers must match the source exactly. The fixture's
        # non-ASCII comment block sits between lines 1-5 and 23-25; if
        # ``_extract_line_number`` counted newlines in ``str[:byte_pos]``
        # the recorded line would overshoot by several lines.
        self.assertEqual(by_tail["pay"]["line"], 10)
        self.assertEqual(by_tail["info"]["line"], 18)
        self.assertEqual(by_tail["process_order"]["line"], 26)

        # Signatures start with the declaration keyword — byte drift
        # would produce signatures beginning mid-keyword like ``ub fn``.
        self.assertTrue(
            by_tail["pay"]["signature"].startswith("pub fn pay("),
            f"Zig signature mangled: {by_tail['pay']['signature']!r}",
        )
        self.assertTrue(
            by_name["process_order"]["signature"].startswith(
                "pub fn process_order("
            ),
            f"Zig signature mangled: {by_name['process_order']['signature']!r}",
        )

    def test_python_non_ascii_symbols_preserved(self):
        """Doğruluk guard (Python): locks in the audit finding that
        ``python_strategy.py`` is byte-safe by construction — it uses
        the stdlib ``ast`` module (not tree-sitter), so every symbol
        name comes from already-decoded ``node.name`` / ``arg.arg``
        attributes and every line number from CPython's native
        ``lineno`` / ``end_lineno``. There are no byte offsets, no
        content slicing, no ``get_source_segment`` calls. This test
        exists to catch a silent regression if a future refactor
        switches to tree-sitter-python or starts using byte-indexed
        source segments — either of which would reintroduce the same
        class of silent corruption fixed in the Java/TS/Kotlin/Zig
        strategies.
        """
        mgr = self._build_fixture("evals/fixtures/python_non_ascii")

        with sqlite3.connect(mgr.index_path) as conn:
            sym_rows = conn.execute(
                "SELECT short_name, type, line, signature FROM symbols"
            ).fetchall()
            file_rows = conn.execute(
                "SELECT path, imports FROM files"
            ).fetchall()

        by_name = {
            r[0]: {"type": r[1], "line": r[2], "signature": r[3]}
            for r in sym_rows
        }

        for expected_class in ("ÖdemeService", "Günlükçü", "SiparişController"):
            self.assertIn(
                expected_class, by_name,
                f"Class {expected_class!r} missing or mangled. "
                f"Indexed short_names: {sorted(by_name.keys())}",
            )
            self.assertEqual(by_name[expected_class]["type"], "class")

        for expected_method in (
            "ÖdemeService.ödemeAl",
            "Günlükçü.info",
            "SiparişController.işle",
            "SiparişController.__init__",
        ):
            self.assertIn(
                expected_method, by_name,
                f"Method {expected_method!r} missing or mangled. "
                f"Indexed short_names: {sorted(by_name.keys())}",
            )

        # Top-level function with non-ASCII name must also land.
        self.assertIn("process_sipariş", by_name)
        self.assertEqual(by_name["process_sipariş"]["type"], "function")

        # Line numbers must be byte-exact. Non-ASCII comment bytes
        # before each declaration would otherwise shift a str-slice-
        # based counter.
        self.assertEqual(by_name["ÖdemeService"]["line"], 7)
        self.assertEqual(by_name["ÖdemeService.ödemeAl"]["line"], 10)
        self.assertEqual(by_name["SiparişController.işle"]["line"], 13)
        self.assertEqual(by_name["process_sipariş"]["line"], 22)

        # Signatures must preserve non-ASCII parameter and function
        # names intact. The Python strategy builds signatures from
        # ``arg.arg`` rather than slicing source text, so a regression
        # would most likely come from a future strategy swap.
        self.assertEqual(
            by_name["ÖdemeService.ödemeAl"]["signature"],
            "def ödemeAl(self, tutar: int) -> str:",
        )
        self.assertEqual(
            by_name["SiparişController.işle"]["signature"],
            "def işle(self, tutar: int) -> str:",
        )
        self.assertEqual(
            by_name["process_sipariş"]["signature"],
            "def process_sipariş(tutar: int) -> str:",
        )

        # Import paths must round-trip non-ASCII module + symbol segments.
        imports = next(
            json.loads(imp)
            for path, imp in file_rows
            if path.endswith("sipariş.py")
        )
        self.assertIn("src.ödeme.ÖdemeService", imports)
        self.assertIn("src.ödeme.Günlükçü", imports)

    def test_js_constructor_body_di_resolves_cross_file_service_calls(self):
        """JS DI tracking guard: ``const { X } = require('./mod')``
        brings a class into scope; ``this.svc = new X()`` in the
        constructor registers the instance-field type; a subsequent
        ``this.svc.foo()`` call inside another method must resolve to
        ``X.foo`` on the refs table, producing a cross-file
        direct-caller edge.

        Pre-fix behaviour was a silent FN: the controller-to-service
        edge was never recorded because JS had no instance-field
        tracking. This test locks in the fix ported from the TS
        strategy so Node.js service-heavy projects keep producing
        direct_callers edges through classic constructor DI.
        """
        mgr = self._build_fixture("evals/fixtures/js_non_ascii")
        edges = self._load_ref_edges(mgr)

        cross_file = [
            e for e in edges
            if e["caller_file"] != e["called_file"]
        ]
        self.assertGreaterEqual(
            len(cross_file), 2,
            f"Expected ≥2 cross-file JS DI edges, got {edges}",
        )

        by_target = {
            (e["caller_name"], e["called_name"])
            for e in edges
        }
        self.assertIn(
            ("SiparişController.işle", "ÖdemeService.ödemeAl"),
            by_target,
            f"Missing this.ödeme.ödemeAl() edge. All edges: {edges}",
        )
        self.assertIn(
            ("SiparişController.işle", "Günlükçü.info"),
            by_target,
            f"Missing this.günlük.info() edge. All edges: {edges}",
        )


class IndexFreshnessTests(unittest.TestCase):
    """Stale deep index must be surfaced so agents do not trust outdated callers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = os.path.join(self.tmp.name, "proj")
        os.makedirs(self.project)
        with open(os.path.join(self.project, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        self._write_project()
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager
        self.mgr = SQLiteIndexManager()
        self.mgr.set_project_path(self.project)
        self.assertTrue(self.mgr.build_index(force_rebuild=True))

    def tearDown(self):
        self.tmp.cleanup()

    def _write_project(self):
        with open(os.path.join(self.project, "service.py"), "w", encoding="utf-8") as f:
            f.write(
                "def helper():\n"
                "    return 1\n"
                "\n"
                "def caller():\n"
                "    return helper()\n"
            )

    def test_fresh_index_reports_fresh(self):
        # Make the build timestamp strictly newer than the source mtime so
        # the test is not sensitive to same-second clock resolution.
        self.mgr._is_loaded = True
        freshness = self.mgr.get_index_freshness()
        self.assertEqual(freshness["status"], "fresh")
        self.assertEqual(freshness["changed_files"], 0)

    def test_modified_file_after_build_reports_stale(self):
        self.mgr._is_loaded = True
        path = os.path.join(self.project, "service.py")
        future = os.path.getmtime(path) + 120
        os.utime(path, (future, future))
        freshness = self.mgr.get_index_freshness()
        self.assertEqual(freshness["status"], "stale")
        self.assertEqual(freshness["changed_files"], 1)
        self.assertIn("service.py", freshness["examples"])

    def test_context_marks_stale_index_in_missing_context(self):
        from blindspot.services.context_engine_service import ContextEngineService

        class _L:
            def __init__(self, p, mgr):
                self.base_path = p
                self.settings = None
                self.file_count = 0
                self.index_manager = mgr

        class _R:
            def __init__(self, p, mgr):
                self.lifespan_context = _L(p, mgr)

        class _C:
            def __init__(self, p, mgr):
                self.request_context = _R(p, mgr)

        path = os.path.join(self.project, "service.py")
        future = os.path.getmtime(path) + 120
        os.utime(path, (future, future))
        self.mgr._is_loaded = True
        result = ContextEngineService(_C(self.project, self.mgr)).get_context(
            target="service.py", intent="before_edit", symbol="helper"
        )
        self.assertIn("stale_index", result["missing_context"])
        self.assertEqual(result["index_freshness"]["status"], "stale")
        self.assertTrue(any("build_deep_index" in step for step in result["suggested_next_steps"]))


class CompactResponseFieldTests(unittest.TestCase):
    """Oversized responses moved to a detail file must still carry the
    actionable answer fields for the agent that called the tool."""

    def test_compact_response_keeps_core_context_fields(self):
        server = importlib.import_module("blindspot.server")
        server = importlib.reload(server)

        class _L:
            base_path = ""

        class _R:
            lifespan_context = _L()

        class _C:
            request_context = _R()

        payload = {
            "status": "success",
            "intent": "before_edit",
            "change_type": "modify",
            "overview": "x" * 4000,
            "project": {"root_name": "p"},
            "target": {"file_path": "service.py", "symbol": "helper"},
            "direct_callers": [{"file": "main.py", "count": 1}],
            "indirect_dependents": [{"file": "tests/test_service.py"}],
            "missing_context": ["stale_index"],
            "safe_edit_hints": ["hint"],
            "suggested_next_steps": ["step"],
            "symbol_context": {"found": True, "symbol": "helper", "line": 1, "source": "big"},
            "file_context": {"file_path": "service.py", "category": "other", "line_count": 5, "classes": [{"name": "X"}]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _C()
            ctx.request_context.lifespan_context.base_path = tmp
            compact = server._compact_response("get_context", payload, ctx)

        self.assertIn("detail_file", compact)
        self.assertEqual(compact["direct_callers"], payload["direct_callers"])
        self.assertEqual(compact["indirect_dependents"], payload["indirect_dependents"])
        self.assertEqual(compact["missing_context"], ["stale_index"])
        self.assertEqual(compact["safe_edit_hints"], ["hint"])
        self.assertEqual(compact["suggested_next_steps"], ["step"])
        self.assertEqual(compact["symbol_context"], {"found": True, "symbol": "helper", "line": 1})
        self.assertEqual(compact["file_context"], {"file_path": "service.py", "category": "other", "line_count": 5})


class IndexUsageCallSiteTests(unittest.TestCase):
    """Index-sourced callers should point at the call line, not the def line."""

    def test_append_index_usage_resolves_call_site_line(self):
        from blindspot.adapters.project_structure import get_project_structure

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "caller.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def caller():\n"
                    "    value = compute(1)\n"
                    "    return value\n"
                )
            resolver = SymbolResolver(tmp, get_project_structure(tmp))
            aggregated = {}
            row = {
                "caller_file": "caller.py",
                "caller_short_name": "caller",
                "caller_line": 1,
                "caller_end_line": 3,
            }
            resolver._append_index_usage(aggregated, row, "compute")
            usage = aggregated["caller.py"]["usages"][0]
            self.assertEqual(usage["line"], 2)
            self.assertIn("compute(1)", usage["snippet"])

    def test_file_scope_caller_points_at_call_line_not_import_line(self):
        from blindspot.adapters.project_structure import get_project_structure

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "views.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from app.billing import compute\n"
                    "\n"
                    "x = compute([1])\n"
                )
            resolver = SymbolResolver(tmp, get_project_structure(tmp))
            aggregated = {}
            row = {
                "caller_file": "views.py",
                "caller_short_name": "__file_scope__",
                "caller_line": 1,
                "caller_end_line": 1,
            }
            resolver._append_index_usage(aggregated, row, "compute")
            usage = aggregated["views.py"]["usages"][0]
            self.assertEqual(usage["type"], "module_script")
            self.assertEqual(usage["line"], 3)
            self.assertIn("compute([1])", usage["snippet"])


class UnicodeSymbolCategorizationTests(unittest.TestCase):
    """Unicode identifiers must survive file-summary categorization."""

    def test_categorize_symbols_keeps_unicode_identifiers(self):
        from blindspot.indexing.sqlite_index_manager import _categorize_symbols

        rows = [
            {"type": "class", "line": 1, "end_line": 5, "signature": "class ÖdemeService:", "docstring": None, "called_by": None, "short_name": "ÖdemeService"},
            {"type": "method", "line": 2, "end_line": 3, "signature": "fun ödemeAl(): String {", "docstring": None, "called_by": None, "short_name": "ÖdemeService.ödemeAl"},
            {"type": "function", "line": 7, "end_line": 8, "signature": "def process_sipariş():", "docstring": None, "called_by": None, "short_name": "process_sipariş"},
            {"type": "function", "line": 9, "end_line": 10, "signature": "s() {", "docstring": None, "called_by": None, "short_name": "s() {"},
        ]
        categorized = _categorize_symbols(rows)
        method_names = [item["name"] for item in categorized["methods"]]
        function_names = [item["name"] for item in categorized["functions"]]
        class_names = [item["name"] for item in categorized["classes"]]

        self.assertIn("ÖdemeService.ödemeAl", method_names)
        self.assertIn("process_sipariş", function_names)
        self.assertIn("ÖdemeService", class_names)
        self.assertNotIn("s() {", function_names)


class CrossLanguageEdgeGuardTests(unittest.TestCase):
    """A call in one language must not link to a same-named symbol in
    an unrelated language (PHP -> TS, Python -> Zig, etc.)."""

    def test_language_link_guard(self):
        from blindspot.indexing.sqlite_index_builder import _languages_can_link

        self.assertTrue(_languages_can_link("python", "python"))
        self.assertTrue(_languages_can_link("javascript", "typescript"))
        self.assertTrue(_languages_can_link("typescript", "javascript"))
        self.assertTrue(_languages_can_link("php", "blade"))
        self.assertFalse(_languages_can_link("php", "typescript"))
        self.assertFalse(_languages_can_link("python", "zig"))
        self.assertFalse(_languages_can_link("java", "php"))
        self.assertFalse(_languages_can_link("kotlin", "javascript"))
        # Unknown languages stay permissive.
        self.assertTrue(_languages_can_link(None, "python"))

    def test_mixed_repo_index_has_no_cross_language_refs(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        repo_root = Path(__file__).resolve().parent.parent
        php_fixture = repo_root / "evals" / "fixtures" / "php_procedural_impact"
        ts_fixture = repo_root / "evals" / "fixtures" / "ts_variable_bound_calls"
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "mixed"
            shutil.copytree(php_fixture, proj / "php_fixture")
            shutil.copytree(ts_fixture, proj / "ts_fixture")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(str(proj))
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                rows = conn.execute(
                    """
                    SELECT cf.language, clf.language
                    FROM refs r
                    JOIN files cf ON cf.id = r.caller_file_id
                    JOIN files clf ON clf.id = r.called_file_id
                    WHERE cf.language != clf.language
                    """
                ).fetchall()
        for caller_lang, callee_lang in rows:
            self.assertNotEqual(
                (caller_lang, callee_lang),
                ("php", "typescript"),
                f"Unexpected cross-language ref edge: {caller_lang} -> {callee_lang}",
            )


class EditRegionValidationTests(unittest.TestCase):
    """get_edit_region must reject invalid ranges instead of returning an empty success."""

    def _ctx(self, base_path):
        class _L:
            def __init__(self):
                self.base_path = base_path
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        return _C()

    def test_rejects_reversed_and_out_of_bounds_ranges(self):
        from blindspot.services.file_edit_service import FileEditService

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "sample.py"), "w", encoding="utf-8") as f:
                f.write("a = 1\nb = 2\nc = 3\n")
            svc = FileEditService(self._ctx(tmp))

            reversed_res = svc.get_edit_region("sample.py", start_line=3, end_line=1)
            self.assertEqual(reversed_res["status"], "error")
            self.assertIn("greater than", reversed_res["message"])

            beyond_res = svc.get_edit_region("sample.py", start_line=100, end_line=101)
            self.assertEqual(beyond_res["status"], "error")
            self.assertIn("beyond", beyond_res["message"])

            negative_res = svc.get_edit_region("sample.py", start_line=-2, end_line=2)
            self.assertEqual(negative_res["status"], "error")

            ok_res = svc.get_edit_region("sample.py", start_line=2, end_line=2, context_lines=0)
            self.assertEqual(ok_res["status"], "success")
            self.assertEqual(ok_res["region_start"], 2)
            self.assertEqual(ok_res["region_end"], 2)
            self.assertIn("b = 2", ok_res["content"])

            # end_line beyond the file is clamped with an explicit warning.
            clamped = svc.get_edit_region("sample.py", start_line=2, end_line=50, context_lines=0)
            self.assertEqual(clamped["status"], "success")
            self.assertTrue(clamped.get("clamped_end"))
            self.assertEqual(clamped["target_end"], 3)
            self.assertTrue(any("clamped" in w for w in clamped.get("warnings", [])))

            # context_lines is capped and negatives are neutralized with warnings.
            capped = svc.get_edit_region("sample.py", start_line=2, end_line=2, context_lines=9999)
            self.assertEqual(capped["status"], "success")
            self.assertEqual(capped["region_start"], 1)
            self.assertTrue(any("capped" in w for w in capped.get("warnings", [])))
            neg_ctx = svc.get_edit_region("sample.py", start_line=2, end_line=2, context_lines=-5)
            self.assertEqual(neg_ctx["region_start"], 2)
            self.assertTrue(any("Negative" in w for w in neg_ctx.get("warnings", [])))

            # Non-integer inputs are structured errors, not crashes.
            bad_type = svc.get_edit_region("sample.py", start_line="x", end_line=2)
            self.assertEqual(bad_type["status"], "error")
            self.assertIn("integers", bad_type["message"])

            # A symbol plus an explicit range warns that the range was ignored.
            with open(os.path.join(tmp, "sym.py"), "w", encoding="utf-8") as f:
                f.write("def alpha():\n    return 1\n")
            sym_res = svc.get_edit_region("sym.py", symbol="alpha", start_line=1, end_line=1)
            self.assertEqual(sym_res["status"], "success")
            self.assertEqual(sym_res.get("canonical_name"), "alpha")
            self.assertTrue(any("ignored" in w for w in sym_res.get("warnings", [])))

    def test_bom_stripped_and_binary_rejected(self):
        from blindspot.services.file_edit_service import FileEditService

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "bom.py"), "w", encoding="utf-8-sig") as f:
                f.write("x = 1\ny = 2\n")
            with open(os.path.join(tmp, "data.bin"), "wb") as f:
                f.write(b"\x00\x01\x02binary")
            svc = FileEditService(self._ctx(tmp))

            bom_res = svc.get_edit_region("bom.py", start_line=1, end_line=1, context_lines=0)
            self.assertEqual(bom_res["status"], "success")
            self.assertTrue(bom_res["content"].split("| ", 1)[1].startswith("x = 1"))

            bin_res = svc.get_edit_region("data.bin", start_line=1, end_line=1)
            self.assertEqual(bin_res["status"], "error")
            self.assertIn("Binary", bin_res["message"])


class SearchOutputParsingTests(unittest.TestCase):
    """Context lines from grep/rg/ag must attach to matches, not count as hits."""

    def test_parse_search_output_separates_matches_and_context(self):
        from blindspot.search.base import parse_search_output

        output = (
            "./src/app.py-9-    return full_path\n"
            "./src/app.py-10-\n"
            "./src/app.py:11:def run():\n"
            "./src/app.py-12-    return 1\n"
            "./src/other.py:3:def run():\n"
        )
        parsed = parse_search_output(output, "/proj")
        self.assertIn("src/app.py", parsed)
        rows = parsed["src/app.py"]
        kinds = {row[2] for row in rows}
        self.assertEqual(kinds, {"match", "context"})
        matches = [row for row in rows if row[2] == "match"]
        self.assertEqual([row[0] for row in matches], [11])
        # Leading "./" must be stripped from paths.
        self.assertNotIn("./src/app.py", parsed)

    def test_pagination_counts_only_matches_with_context(self):
        from blindspot.services.search_service import SearchService
        import tempfile as _tempfile

        class _L:
            def __init__(self):
                self.base_path = ""
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        svc = SearchService(_C())
        results = {
            "a.py": [(9, "ctx-before", "context"), (10, "TARGET", "match"), (11, "ctx-after", "context")],
            "b.py": [(5, "TARGET", "match")],
        }
        collected, pagination = svc._paginate_results(results, start_index=0, max_results=5, context_lines=1)
        self.assertEqual(pagination["total_matches"], 2)
        self.assertEqual(len(collected), 2)
        self.assertEqual(collected[0]["file"], "a.py")
        self.assertEqual(collected[0]["line"], 10)
        self.assertTrue(collected[0]["is_match"])
        self.assertEqual([c["line"] for c in collected[0]["context"]], [9, 11])


class CompactResponseToolSliceTests(unittest.TestCase):
    """Oversized tool results must keep an actionable slice inline."""

    def _compact(self, tool_name, payload):
        server = importlib.import_module("blindspot.server")
        server = importlib.reload(server)

        class _L:
            base_path = ""

        class _R:
            lifespan_context = _L()

        class _C:
            request_context = _R()

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _C()
            ctx.request_context.lifespan_context.base_path = tmp
            return server._compact_response(tool_name, payload, ctx)

    def test_search_code_keeps_results_and_pagination(self):
        payload = {
            "results": [{"file": "a.py", "line": i, "text": "x" * 300} for i in range(20)],
            "total_matches": 20,
            "has_more": True,
            "returned": 20,
            "pagination": {"total_matches": 20},
        }
        compact = self._compact("search_code", payload)
        self.assertIn("detail_file", compact)
        self.assertEqual(len(compact["results"]), 5)
        self.assertEqual(compact["total_matches"], 20)
        self.assertTrue(compact["has_more"])
        self.assertIn("pagination", compact)

    def test_get_symbol_body_keeps_metadata_and_code_preview(self):
        payload = {
            "status": "success",
            "symbol_name": "get_context",
            "canonical_name": "get_context",
            "type": "method",
            "line": 135,
            "end_line": 320,
            "signature": "def get_context(self):",
            "code": "\n".join(f"line {i}" for i in range(300)),
            "cross_file_callers": [{"file": "x.py", "text": "y" * 200} for _ in range(30)],
        }
        compact = self._compact("get_symbol_body", payload)
        self.assertIn("detail_file", compact)
        self.assertEqual(compact["symbol_name"], "get_context")
        self.assertEqual(compact["line"], 135)
        self.assertEqual(len(compact["code_lines_preview"]), 40)
        self.assertNotIn("code", compact)

    def test_get_edit_region_keeps_content_preview(self):
        payload = {
            "status": "success",
            "file_path": "a.py",
            "total_lines": 500,
            "region_start": 10,
            "region_end": 400,
            "target_start": 15,
            "target_end": 395,
            "content": "\n".join(f"{i} | code line" for i in range(400)),
        }
        compact = self._compact("get_edit_region", payload)
        self.assertIn("detail_file", compact)
        self.assertEqual(compact["region_start"], 10)
        self.assertEqual(len(compact["content_lines_preview"]), 40)
        self.assertNotIn("content", compact)


class RubyRustStrategyTests(unittest.TestCase):
    """Ruby and Rust have tree-sitter strategies that populate refs."""

    def test_ruby_strategy_extracts_symbols_and_calls(self):
        from blindspot.indexing.strategies.ruby_strategy import RubyParsingStrategy

        strategy = RubyParsingStrategy()
        content = (
            "require_relative '../services/pricing_service'\n\n"
            "module Billing\n"
            "  class CheckoutController < BaseController\n"
            "    def pay(amount)\n"
            "      svc = PricingService.new\n"
            "      svc.rate_for(amount)\n"
            "    end\n"
            "  end\n"
            "end\n"
        )
        symbols, file_info = strategy.parse_file("app/controllers/checkout_controller.rb", content)
        names = {k.split("::")[-1] for k in symbols}
        self.assertIn("CheckoutController", names)
        self.assertIn("Billing.CheckoutController.pay", names)
        self.assertIn("../services/pricing_service", file_info.imports)
        pending = file_info.pending_calls
        callers = {caller for caller, _ in pending}
        self.assertTrue(all(caller.endswith("CheckoutController.pay") for caller in callers))
        called = {called for _, called in pending}
        self.assertIn("PricingService.rate_for", called)

    def test_rust_strategy_extracts_symbols_and_scoped_calls(self):
        from blindspot.indexing.strategies.rust_strategy import RustParsingStrategy

        strategy = RustParsingStrategy()
        content = (
            "use crate::pricing::Pricing;\n\n"
            "pub struct Pricing;\n\n"
            "impl Pricing {\n"
            "    pub fn rate_for(amount: f64) -> f64 {\n"
            "        amount * 0.2\n"
            "    }\n"
            "}\n\n"
            "pub fn pay(amount: f64) -> f64 {\n"
            "    Pricing::rate_for(amount)\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/checkout.rs", content)
        names = {k.split("::")[-1] for k in symbols}
        self.assertIn("Pricing", names)
        self.assertIn("Pricing.rate_for", names)
        self.assertIn("pay", names)
        self.assertIn("crate::pricing::Pricing", file_info.imports)
        called = {called for _, called in file_info.pending_calls}
        self.assertIn("Pricing.rate_for", called)

    def test_ruby_and_rust_fixtures_produce_index_backed_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.project_management_service import ProjectManagementService

        class _L:
            def __init__(self):
                self.base_path = ""
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        repo_root = Path(__file__).resolve().parent.parent
        for fixture, target, symbol, owner, expected_caller in (
            ("ruby_rails_impact", "app/services/pricing_service.rb", "rate_for", "PricingService", "app/controllers/checkout_controller.rb"),
            ("rust_impact", "src/pricing.rs", "rate_for", "Pricing", "src/checkout.rs"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / fixture
                shutil.copytree(repo_root / "evals" / "fixtures" / fixture, dest)
                ctx = _C()
                ProjectManagementService(ctx).initialize_project(str(dest))
                IndexManagementService(ctx).rebuild_deep_index()
                result = ContextEngineService(ctx).get_context(
                    target=target, intent="before_edit", symbol=symbol, owner=owner, include_source=False
                )
                callers = {item["file"]: item for item in result.get("direct_callers", [])}
                self.assertIn(expected_caller, callers, f"{fixture}: missing index-backed caller")
                self.assertEqual(callers[expected_caller].get("evidence_source"), "index")


class SymbolAmbiguityDisambiguationTests(unittest.TestCase):
    """Identically named methods must not be silently resolved to the first one."""

    def _setup(self, tmp):
        with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(tmp, "models.py"), "w", encoding="utf-8") as f:
            f.write(
                "class User:\n"
                "    def save(self):\n"
                "        return 'user'\n"
                "\n"
                "class Order:\n"
                "    def save(self):\n"
                "        return 'order'\n"
            )

        class _L:
            def __init__(self):
                self.base_path = tmp
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        ctx = _C()
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        ProjectManagementService(ctx).initialize_project(tmp)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx

    def test_symbol_body_flags_ambiguity_and_owner_resolves(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        with tempfile.TemporaryDirectory() as tmp:
            self._setup(tmp)
            class _L:
                base_path = tmp
                settings = None
                file_count = 0
                index_manager = None
            class _R:
                lifespan_context = _L()
            class _C:
                request_context = _R()
            ctx = type("C", (), {"request_context": _R()})()
            ci = CodeIntelligenceService(ctx)
            ambiguous = ci.get_symbol_body("models.py", "save", compact=True)
            self.assertTrue(ambiguous.get("ambiguous"))
            self.assertEqual(ambiguous["ambiguous_matches"], ["Order.save", "User.save"])
            self.assertIn("owner", ambiguous["ambiguity_hint"].lower())
            resolved = ci.get_symbol_body("models.py", "save", compact=True, owner="Order")
            self.assertEqual(resolved["canonical_name"], "Order.save")
            self.assertNotIn("ambiguous", resolved)

    def test_edit_region_rejects_ambiguous_symbol_without_owner(self):
        from blindspot.services.file_edit_service import FileEditService

        with tempfile.TemporaryDirectory() as tmp:
            self._setup(tmp)

            class _L:
                def __init__(self):
                    self.base_path = tmp
                    self.settings = None
                    self.file_count = 0
                    self.index_manager = None
            class _R:
                def __init__(self):
                    self.lifespan_context = _L()
            class _C:
                def __init__(self):
                    self.request_context = _R()

            svc = FileEditService(_C())
            ambiguous = svc.get_edit_region("models.py", symbol="save")
            self.assertEqual(ambiguous["status"], "error")
            self.assertEqual(ambiguous["ambiguous_matches"], ["User.save", "Order.save"])
            self.assertIn("owner", ambiguous["message"])

            resolved = svc.get_edit_region("models.py", symbol="save", owner="Order")
            self.assertEqual(resolved["status"], "success")
            self.assertEqual(resolved["target_start"], 6)

            unknown_owner = svc.get_edit_region("models.py", symbol="save", owner="Nope")
            self.assertEqual(unknown_owner["status"], "error")
            self.assertIn("Nope", unknown_owner["message"])


class JavaKotlinCSharpStructuralTests(unittest.TestCase):
    """Regression coverage from the language-strategy audit."""

    def test_java_strategy_indexes_interface_enum_constructor_and_annotations(self):
        from blindspot.indexing.strategies.java_strategy import JavaParsingStrategy
        import sqlite3 as _sqlite3, tempfile as _tempfile

        strategy = JavaParsingStrategy()
        content = (
            "package com.example;\n\n"
            "import com.important.service.PricingService;\n\n"
            "public interface Pricer {\n"
            "    double rateFor(int a);\n"
            "}\n\n"
            "@RestController\n"
            "public class Checkout implements Pricer {\n"
            "    @GetMapping(\"/q\")\n"
            "    public double quote(int a) { return 0; }\n"
            "    public Checkout() {}\n"
            "    public static class Inner { public void go() {} }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("Checkout.java", content)
        names = {k.split("::")[-1]: v for k, v in symbols.items()}
        self.assertEqual(names["Pricer"].type, "interface")
        self.assertEqual(names["Pricer"].line, 5)
        self.assertEqual(names["Checkout"].line, 10)
        self.assertEqual(names["Checkout"].signature, "public class Checkout implements Pricer")
        self.assertEqual(names["Checkout.quote"].line, 12)
        self.assertIn("public double quote", names["Checkout.quote"].signature)
        self.assertEqual(names["Checkout.Checkout"].type, "constructor")
        self.assertEqual(names["Checkout.Inner"].type, "class")
        self.assertEqual(file_info.imports, ["com.important.service.PricingService"])
        self.assertEqual(file_info.package, "com.example")

    def test_kotlin_in_file_calls_land_in_refs(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "A.kt"), "w", encoding="utf-8") as f:
                f.write(
                    "class A {\n"
                    "    fun helper(): Int { return 1 }\n"
                    "    fun run(): Int { return helper() }\n"
                    "}\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                rows = conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                ).fetchall()
        pairs = {(r[0].split("::")[-1], r[1].split("::")[-1]) for r in rows}
        self.assertIn(("A.run", "A.helper"), pairs)

    def test_like_wildcards_in_symbol_names_do_not_cross_match(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("def get_user():\n    return 1\n")
            with open(os.path.join(tmp, "b.py"), "w", encoding="utf-8") as f:
                f.write("from a import get_user\n\ndef caller():\n    return get_user()\n")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            # `getXuser` would match `get_user` if `_` were treated as a LIKE wildcard.
            with sqlite3.connect(mgr.index_path) as conn:
                conn.execute(
                    "INSERT INTO symbols(symbol_id, file_id, type, line, short_name) "
                    "VALUES ('a.py::getXuser', 1, 'function', 2, 'getXuser')"
                )
                conn.commit()
            self.assertEqual(mgr.find_callers(called_short_name="getXuser"), [])
            rows = mgr.find_callers(called_short_name="get_user")
            self.assertTrue(any(r["caller_file"] == "b.py" for r in rows))

    def test_rust_macro_calls_produce_refs_edges(self):
        from blindspot.indexing.strategies.rust_strategy import RustParsingStrategy

        strategy = RustParsingStrategy()
        content = (
            "fn test_pay() {\n"
            "    assert_eq!(pay(100.0), 20.0);\n"
            "}\n"
            "pub fn pay(x: f64) -> f64 { x }\n"
        )
        _, file_info = strategy.parse_file("t.rs", content)
        called = {called for _, called in file_info.pending_calls}
        self.assertIn("pay", called)

    def test_foreign_keys_pragma_enabled_on_all_connections(self):
        from blindspot.indexing.sqlite_store import SQLiteIndexStore

        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteIndexStore(os.path.join(tmp, "idx.db"))
            store.initialize_schema()
            with store.connect() as conn:
                value = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        self.assertEqual(value, 1)


class RefreshIndexRebuildsDeepIndexTests(unittest.TestCase):
    """refresh_index must refresh symbol evidence, not only the file list."""

    def test_refresh_index_rebuilds_shallow_and_deep(self):
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.project_management_service import ProjectManagementService

        class _L:
            def __init__(self):
                self.base_path = ""
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "service.py"), "w", encoding="utf-8") as f:
                f.write("def helper():\n    return 1\n")
            ctx = _C()
            ProjectManagementService(ctx).initialize_project(tmp)
            message = IndexManagementService(ctx).rebuild_index()
            self.assertIn("deep", message)
            from blindspot.indexing import get_index_manager
            stats = get_index_manager().get_index_stats()
            self.assertGreaterEqual(stats.get("total_symbols", 0), 1)


class AddedFileFreshnessTests(unittest.TestCase):
    """New source files added after a deep-index build must mark it stale."""

    def test_added_source_file_reports_stale(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("def one():\n    return 1\n")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            mgr._is_loaded = True
            self.assertEqual(mgr.get_index_freshness()["status"], "fresh")

            with open(os.path.join(tmp, "b.py"), "w", encoding="utf-8") as f:
                f.write("def two():\n    return 2\n")
            mgr._freshness_cache = None
            freshness = mgr.get_index_freshness()
            self.assertEqual(freshness["status"], "stale")
            self.assertEqual(freshness["added_files"], 1)
            self.assertIn("b.py", freshness["examples"])


class InFileRefsEmissionTests(unittest.TestCase):
    """Same-file calls resolved by a strategy must also land in `refs`."""

    def _build(self, files):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, content in files.items():
            with open(os.path.join(tmp.name, name), "w", encoding="utf-8") as f:
                f.write(content)
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        self.assertTrue(mgr.build_index(force_rebuild=True))
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute("SELECT caller_symbol_id, called_symbol_id FROM refs").fetchall()
        return {(r[0].split("::")[-1], r[1].split("::")[-1]) for r in rows}

    def test_python_in_file_call_is_indexed(self):
        pairs = self._build({"a.py": "def helper():\n    return 1\n\ndef caller():\n    return helper()\n"})
        self.assertIn(("caller", "helper"), pairs)

    def test_javascript_in_file_call_is_indexed(self):
        pairs = self._build({"a.js": "function helper() { return 1; }\nfunction caller() { return helper(); }\n"})
        self.assertIn(("caller", "helper"), pairs)


class GoZigSymbolQualityTests(unittest.TestCase):
    """Go methods must not collide; Zig types must be indexed."""

    def test_go_methods_are_receiver_qualified_with_end_line(self):
        from blindspot.indexing.strategies.go_strategy import GoParsingStrategy

        strategy = GoParsingStrategy()
        content = (
            "func (s *Server) Start() error {\n"
            "    return helper()\n"
            "}\n\n"
            "func (c *Client) Start() error {\n"
            "    return nil\n"
            "}\n\n"
            "func helper() {}\n"
        )
        symbols, file_info = strategy.parse_file("a.go", content)
        names = {k.split("::")[-1]: v for k, v in symbols.items()}
        self.assertIn("Server.Start", names)
        self.assertIn("Client.Start", names)
        self.assertEqual(names["Server.Start"].line, 1)
        self.assertEqual(names["Server.Start"].end_line, 3)
        self.assertEqual(names["Client.Start"].line, 5)
        self.assertEqual(names["Client.Start"].end_line, 7)
        callers = {caller.split("::")[-1] for caller, _ in file_info.pending_calls}
        self.assertIn("Server.Start", callers)

    def test_zig_container_types_and_methods_are_indexed(self):
        from blindspot.indexing.strategies.zig_strategy import ZigParsingStrategy

        strategy = ZigParsingStrategy()
        content = (
            'const std = @import("std");\n'
            "pub const OdemeService = struct {\n"
            "    pub fn pay(self: *OdemeService, amount: u32) []const u8 {\n"
            "        _ = self;\n"
            "        return \"ok\";\n"
            "    }\n"
            "};\n\n"
            "pub fn process_order(amount: u32) []const u8 {\n"
            "    return \"ok\";\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/odeme.zig", content)
        names = {k.split("::")[-1]: v for k, v in symbols.items()}
        self.assertIn("OdemeService", names)
        self.assertEqual(names["OdemeService"].type, "struct")
        self.assertIn("OdemeService.pay", names)
        self.assertEqual(names["OdemeService.pay"].type, "method")
        self.assertIn("std", file_info.imports)
        self.assertIn("OdemeService", file_info.symbols["classes"])


class DartStrategyQualityTests(unittest.TestCase):
    """Arrow bodies, multiline signatures and comment braces in Dart."""

    def test_dart_arrow_oneline_multiline_and_comments(self):
        from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

        strategy = DartParsingStrategy()
        content = (
            "class Cart {\n"
            "  double arrow(double x) => service.rateFor(x);\n"
            "  void oneLine() { helper(); }\n"
            "  Widget build(\n"
            "    BuildContext context,\n"
            "  ) {\n"
            "    return service.rateFor(context.tier);\n"
            "  }\n"
            "  /* void fake() { helper(); } */\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("lib/cart.dart", content)
        names = {k.split("::")[-1]: v for k, v in symbols.items()}
        self.assertIn("Cart.arrow", names)
        self.assertIn("Cart.oneLine", names)
        self.assertIn("Cart.build", names)
        self.assertNotIn("fake", names)
        pending = {(caller.split("::")[-1], called) for caller, called in file_info.pending_calls}
        self.assertIn(("Cart.arrow", "rateFor"), pending)
        self.assertIn(("Cart.oneLine", "helper"), pending)
        self.assertIn(("Cart.build", "rateFor"), pending)
        self.assertNotIn(("Cart.arrow", "arrow"), pending)

    def test_dart_methods_with_mixin_and_extension_containers(self):
        from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

        strategy = DartParsingStrategy()
        content = (
            "mixin PricingMixin {\n"
            "  double discount() { return 0.1; }\n"
            "}\n"
            "extension StringExt on String {\n"
            "  bool isBlank() => trim().isEmpty;\n"
            "}\n"
            "enum Tier { basic, vip }\n"
        )
        symbols, file_info = strategy.parse_file("lib/mixin.dart", content)
        classes = set(file_info.symbols["classes"])
        self.assertIn("PricingMixin", classes)
        self.assertIn("StringExt", classes)
        self.assertIn("PricingMixin.discount", {k.split("::")[-1] for k in symbols})


class AmbiguousCallResolutionTests(unittest.TestCase):
    """A bare call matching several same-language methods must not fan out."""

    def test_ambiguous_same_language_call_creates_no_edge(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.dart"), "w", encoding="utf-8") as f:
                f.write("class A {\n  double rateFor(double x) => x * 0.2;\n}\n")
            with open(os.path.join(tmp, "b.dart"), "w", encoding="utf-8") as f:
                f.write("class B {\n  double rateFor(double x) => x * 0.3;\n}\n")
            with open(os.path.join(tmp, "u.dart"), "w", encoding="utf-8") as f:
                f.write("void run(A a) {\n  print(a.rateFor(1));\n}\n")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                rows = conn.execute("SELECT caller_symbol_id, called_symbol_id FROM refs").fetchall()
        self.assertEqual(rows, [])

    def test_unique_cross_file_call_still_resolves(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "pricing.dart"), "w", encoding="utf-8") as f:
                f.write("class PricingService {\n  double rateFor(double x) => x * 0.2;\n}\n")
            with open(os.path.join(tmp, "ui.dart"), "w", encoding="utf-8") as f:
                f.write("class Screen {\n  double total(double x) => PricingService().rateFor(x);\n}\n")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                rows = conn.execute("SELECT caller_symbol_id, called_symbol_id FROM refs").fetchall()
        pairs = {(r[0].split("::")[-1], r[1].split("::")[-1]) for r in rows}
        self.assertIn(("Screen.total", "PricingService.rateFor"), pairs)


class GoParsingRobustnessTests(unittest.TestCase):
    """Comment/string masking, one-line funcs, grouped decls and test paths."""

    def test_go_one_line_funcs_do_not_leak_caller_and_comments_are_ignored(self):
        from blindspot.indexing.strategies.go_strategy import GoParsingStrategy

        strategy = GoParsingStrategy()
        content = (
            "package p\n\n"
            "func one() { helper() }\n\n"
            "func two() {\n"
            "    other()\n"
            "}\n\n"
            "/*\n"
            "func Fake() { bad() }\n"
            "*/\n\n"
            "func three() {\n"
            "    s := \"// not a comment\"\n"
            "    /* fake() */\n"
            "    real()\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("f.go", content)
        names = {k.split("::")[-1] for k in symbols}
        self.assertNotIn("Fake", names)
        self.assertIn("three", names)
        pending = {(caller.split("::")[-1], called) for caller, called in file_info.pending_calls}
        self.assertIn(("one", "helper"), pending)
        self.assertIn(("two", "other"), pending)
        self.assertNotIn(("one", "two"), pending)
        self.assertNotIn(("one", "other"), pending)
        self.assertNotIn(("three", "fake"), pending)
        self.assertIn(("three", "real"), pending)

    def test_go_grouped_declarations_and_interface_methods(self):
        from blindspot.indexing.strategies.go_strategy import GoParsingStrategy

        strategy = GoParsingStrategy()
        content = (
            "package p\n\n"
            "type (\n"
            "    Server struct {\n"
            "        Client *Client\n"
            "    }\n"
            "    Reader interface {\n"
            "        Read() (int, error)\n"
            "        Close() error\n"
            "    }\n"
            ")\n\n"
            "const (\n"
            "    MaxRetries = 3\n"
            ")\n\n"
            "var (\n"
            "    GlobalLogger = nil\n"
            ")\n"
        )
        symbols, _ = strategy.parse_file("p.go", content)
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}
        self.assertEqual(by_name["Server"].type, "struct")
        self.assertEqual(by_name["Reader"].type, "interface")
        self.assertEqual(by_name["Reader.Read"].type, "method")
        self.assertEqual(by_name["Reader.Close"].type, "method")
        self.assertEqual(by_name["MaxRetries"].type, "const")
        self.assertEqual(by_name["GlobalLogger"].type, "var")

    def test_go_test_files_are_classified_as_test_role(self):
        from blindspot.services.context_engine_service import _classify_path_role

        self.assertEqual(_classify_path_role("internal/api/handler_test.go"), "test")
        self.assertEqual(_classify_path_role("internal/api/handler.go"), "source")
        self.assertEqual(_classify_path_role("pkg/testdata/sample.go"), "test")


class KotlinAnnotationAndExtensionTests(unittest.TestCase):
    """Kotlin @file annotations, extension functions, annotations and interfaces."""

    def test_kotlin_file_annotation_extension_interface_and_annotation_line(self):
        from blindspot.indexing.strategies.kotlin_strategy import KotlinParsingStrategy

        strategy = KotlinParsingStrategy()
        content = (
            '@file:JvmName("Utils")\n'
            "package com.example\n"
            "import com.foo.Bar\n\n"
            "fun String.shout(): String = this.uppercase()\n\n"
            "interface Pricer { fun rate(a: Int): Int }\n\n"
            "class C {\n"
            '    @GetMapping("/x")\n'
            "    fun bar(): Int { return 1 }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("A.kt", content)
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}
        self.assertIn("shout", by_name)
        self.assertEqual(by_name["Pricer"].type, "interface")
        self.assertEqual(by_name["C.bar"].line, 11)
        self.assertFalse(by_name["C.bar"].signature.startswith("@"))
        self.assertIn("com.foo.Bar", file_info.imports)
        self.assertEqual(file_info.package, "com.example")


class DartHierarchyAndLanguageDetectionTests(unittest.TestCase):
    """Dart `with` mixins and manifest-less language detection."""

    def test_dart_with_mixins_reported_in_hierarchy(self):
        from blindspot.adapters.symbol_resolver import SymbolResolver
        from blindspot.adapters.project_structure import get_project_structure

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "screen.dart"), "w", encoding="utf-8") as f:
                f.write(
                    "class Screen extends StatefulWidget with PricingMixin, Analytics {\n"
                    "  void build() {}\n"
                    "}\n"
                )
            resolver = SymbolResolver(tmp, get_project_structure(tmp))
            hierarchy = resolver.get_class_hierarchy("Screen")

        self.assertEqual(hierarchy["file"], "screen.dart")
        self.assertEqual(hierarchy["extends"], "StatefulWidget")
        self.assertIn("PricingMixin", hierarchy["mixins"])
        self.assertIn("Analytics", hierarchy["mixins"])

    def test_language_detected_from_extensions_without_manifest(self):
        from blindspot.adapters.project_structure import get_project_structure

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.dart"), "w", encoding="utf-8") as f:
                f.write("class A {}\n")
            with open(os.path.join(tmp, "b.dart"), "w", encoding="utf-8") as f:
                f.write("class B {}\n")
            structure = get_project_structure(tmp)
            self.assertEqual(structure.language, "dart")
            self.assertIn(".dart", structure.source_extensions)
            self.assertTrue(structure.walk_source_files())


class ZigCallExtractionTests(unittest.TestCase):
    """Zig call sites become cross-file refs edges."""

    def test_zig_calls_produce_refs_edges(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: zig\n")
            with open(os.path.join(tmp, "odeme.zig"), "w", encoding="utf-8") as f:
                f.write(
                    "pub const OdemeService = struct {\n"
                    "    pub fn pay(self: *OdemeService, amount: u32) []const u8 {\n"
                    "        _ = self;\n"
                    "        return \"ok\";\n"
                    "    }\n"
                    "};\n\n"
                    "pub fn process_order(amount: u32) []const u8 {\n"
                    "    var svc: OdemeService = undefined;\n"
                    "    return svc.pay(amount);\n"
                    "}\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                rows = conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                ).fetchall()
        pairs = {(r[0].split("::")[-1], r[1].split("::")[-1]) for r in rows}
        self.assertIn(("process_order", "OdemeService.pay"), pairs)


class UnicodeSearchIndexTests(unittest.TestCase):
    """BM25 tokenization must keep Unicode letters (ödemeAl, Günlükçü)."""

    def test_tokenize_preserves_unicode_and_splits_identifiers(self):
        from blindspot.indexing.search_index import tokenize

        self.assertEqual(tokenize("ödemeAl"), ["ödeme", "al"])
        self.assertEqual(tokenize("ÖdemeService.ödemeAl"), ["ödeme", "service", "ödeme", "al"])
        self.assertEqual(tokenize("Günlükçü"), ["günlükçü"])
        self.assertEqual(tokenize("order_service"), ["order", "service"])

    def test_search_symbols_ranks_unicode_symbol(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "odeme.py"), "w", encoding="utf-8") as f:
                f.write(
                    "class ÖdemeService:\n"
                    "    def ödemeAl(self, tutar):\n"
                    "        return tutar\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            hits = mgr.search_symbols("ödemeAl", limit=5)
        self.assertTrue(hits, "Unicode symbol query returned no hits")
        self.assertIn("ödemeAl", hits[0].get("short_name", ""))


class TypeScriptStrategyAuditTests(unittest.TestCase):
    """Regression tests for the TypeScript strategy audit fixes."""

    @staticmethod
    def _names(symbols):
        return {k.split("::")[-1]: v for k, v in symbols.items()}

    @staticmethod
    def _pending(file_info):
        return [
            (caller.split("::")[-1] if "::" in caller else caller, called)
            for caller, called in (getattr(file_info, "pending_calls", None) or [])
        ]

    def test_tsx_uses_tsx_grammar_and_keeps_trailing_declarations(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "export const Button = ({label}: any) => <button>{label}</button>;\n"
            "export function After() {}\n"
        )
        symbols, file_info = strategy.parse_file("src/Button.tsx", content)
        names = self._names(symbols)
        self.assertIn("Button", names)
        self.assertIn("After", names)
        self.assertEqual(names["After"].type, "function")

    def test_jsx_component_usage_emits_edges(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "function App() {\n"
            "  return <div><Child /><Ns.Button /></div>;\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/App.tsx", content)
        pending = (self._pending(file_info))
        called = {called for _, called in pending}
        self.assertIn("Child", called)
        self.assertIn("Ns.Button", called)
        self.assertNotIn("div", called)

    def test_callback_arguments_skip_parameters_and_locals(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "export function user() { return 1; }\n"
            "export function handle(user: any, data: any) { return 0; }\n"
            "function outer(user: any, data: any) {\n"
            "  handle(user, data);\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/util.ts", content)
        pending = self._pending(file_info)
        self.assertNotIn(("outer", "user"), pending)
        self.assertNotIn(("outer", "data"), pending)
        self.assertIn(("outer", "handle"), pending)

    def test_abstract_class_is_indexed(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = "export abstract class Base { helper() {} }\n"
        symbols, _ = strategy.parse_file("src/base.ts", content)
        names = self._names(symbols)
        self.assertEqual(names["Base"].type, "class")
        self.assertEqual(names["Base.helper"].type, "method")

    def test_module_level_calls_use_file_scope_and_capture_local_types(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "const svc = new Logger();\n"
            "svc.go();\n"
            "export class Logger { go() {} }\n"
        )
        symbols, file_info = strategy.parse_file("src/main.ts", content)
        names = self._names(symbols)
        self.assertIn("__file_scope__", names)
        pending = self._pending(file_info)
        self.assertNotIn(("main.ts:2", "svc.go"), pending)
        self.assertIn(("__file_scope__", "Logger.go"), pending)

    def test_class_field_handler_becomes_method_symbol(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "class C {\n"
            "  handler = () => { this.svc.go(); };\n"
            "  run() { this.handler(); }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/c.ts", content)
        names = self._names(symbols)
        self.assertEqual(names["C.handler"].type, "method")
        pending = self._pending(file_info)
        self.assertIn(("C.handler", "C.svc.go"), pending)
        self.assertIn(("C.run", "C.handler"), pending)

    def test_optional_and_readonly_parameter_properties(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "class C {\n"
            "  constructor(readonly a: Svc, private readonly b?: Svc2, c?: Svc3) { this.c = c; }\n"
            "  m() { this.a.x(); this.b.y(); this.c.z(); }\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/c.ts", content)
        pending = set(self._pending(file_info))
        self.assertIn(("C.m", "Svc.x"), pending)
        self.assertIn(("C.m", "Svc2.y"), pending)
        self.assertIn(("C.m", "Svc3.z"), pending)

    def test_generic_wrapper_receiver_and_type_parameter_edges(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "class C {\n"
            "  m() {\n"
            "    const x: Array<Svc> = [];\n"
            "    x.go();\n"
            "    const y: Promise<Other> = null as any;\n"
            "    y.then();\n"
            "  }\n"
            "  f<T>(v: T) { const z: Array<T> = []; }\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/c.ts", content)
        pending = set(self._pending(file_info))
        self.assertIn(("C.m", "Svc.go"), pending)
        self.assertIn(("C.m", "Other.then"), pending)
        called = {called for _, called in pending}
        self.assertNotIn("T", called)
        self.assertNotIn("Array", called)
        self.assertNotIn("Promise", called)

    def test_getter_and_setter_do_not_collide(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "class Box {\n"
            "  get value() { return 1; }\n"
            "  set value(v: number) { }\n"
            "}\n"
        )
        symbols, _ = strategy.parse_file("src/box.ts", content)
        names = self._names(symbols)
        self.assertIn("Box.get value", names)
        self.assertIn("Box.set value", names)
        self.assertEqual(names["Box.get value"].type, "method")

    def test_object_literal_method_not_registered_as_class_method(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "const obj = { meth() { helper(); } };\n"
            "function outer() { const inner = { x() { helper2(); } }; }\n"
        )
        symbols, file_info = strategy.parse_file("src/o.ts", content)
        names = self._names(symbols)
        self.assertNotIn("obj.meth", names)
        self.assertNotIn("outer.x", names)
        pending = set(self._pending(file_info))
        self.assertIn(("__file_scope__", "helper"), pending)
        self.assertIn(("outer", "helper2"), pending)

    def test_in_class_call_and_super_resolution(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "export abstract class Base { run() {} }\n"
            "class C extends Base {\n"
            "  helper() {}\n"
            "  run() { this.helper(); this.run(); super.run(); }\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/c.ts", content)
        pending = set(self._pending(file_info))
        self.assertIn(("C.run", "C.helper"), pending)
        self.assertIn(("C.run", "Base.run"), pending)

    def test_var_declaration_supported(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = "var fn = function() { helper(); };\n"
        symbols, file_info = strategy.parse_file("src/v.ts", content)
        names = self._names(symbols)
        self.assertIn("fn", names)
        self.assertIn(("fn", "helper"), set(self._pending(file_info)))

    def test_require_and_dynamic_import_collected_as_imports(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = "const x = require('./x');\nconst y = import('./y');\n"
        symbols, file_info = strategy.parse_file("src/r.ts", content)
        self.assertIn("./x", file_info.imports)
        self.assertIn("./y", file_info.imports)
        self.assertNotIn("require", {called for _, called in self._pending(file_info)})

    def test_import_aliases_and_namespaces_resolve_to_original_names(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "import { A as B, C } from './a';\n"
            "import * as ns from './ns';\n"
            "import X from './x';\n"
            "function f() { B.go(); ns.Thing.go(); new X(); }\n"
        )
        _, file_info = strategy.parse_file("src/imp.ts", content)
        pending = set(self._pending(file_info))
        self.assertIn(("f", "A.go"), pending)
        self.assertIn(("f", "ns.Thing.go"), pending)
        self.assertIn(("f", "X"), pending)

    def test_class_expressions_and_anonymous_default_exports(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "export const Foo = class { m() { helper(); } };\n"
            "export default class { run() {} }\n"
            "export default function() {}\n"
        )
        symbols, file_info = strategy.parse_file("src/expr.ts", content)
        names = self._names(symbols)
        self.assertEqual(names["Foo"].type, "class")
        self.assertIn("Foo.m", names)
        self.assertIn("default.run", names)
        self.assertEqual(names["default"].type, "function")
        self.assertIn(("Foo.m", "helper"), set(self._pending(file_info)))

    def test_enum_ambient_signatures_and_interface_methods(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "enum Color { Red }\n"
            "interface Repo { find(): string; }\n"
            "declare function foo(): void;\n"
            "declare class D { bar(): void; }\n"
        )
        symbols, _ = strategy.parse_file("src/decl.ts", content)
        names = self._names(symbols)
        self.assertEqual(names["Color"].type, "enum")
        self.assertEqual(names["Repo.find"].type, "method")
        self.assertEqual(names["foo"].type, "function")
        self.assertEqual(names["D.bar"].type, "method")

    def test_private_identifiers_are_normalized(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "class Svc {\n"
            "  #svc: Svc2;\n"
            "  #privateMethod() {}\n"
            "  m() { this.#svc.go(); this.#privateMethod(); }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/priv.ts", content)
        names = self._names(symbols)
        self.assertIn("Svc.privateMethod", names)
        self.assertNotIn("Svc.#privateMethod", names)
        pending = set(self._pending(file_info))
        self.assertIn(("Svc.m", "Svc2.go"), pending)
        self.assertIn(("Svc.m", "Svc.privateMethod"), pending)

    def test_non_null_parenthesized_and_as_cast_receivers_unwrapped(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "class C {\n"
            "  constructor(private svc: Svc) {}\n"
            "  m() { this.svc!.go(); (this.svc).go(); (this.svc as Svc).go(); }\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/u.ts", content)
        pending = set(self._pending(file_info))
        self.assertIn(("C.m", "Svc.go"), pending)

    def test_non_callable_top_level_consts_not_registered_as_functions(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "const router = express.Router();\n"
            "const svc = new Logger();\n"
            "const handler = () => helper();\n"
        )
        symbols, file_info = strategy.parse_file("src/top.ts", content)
        names = self._names(symbols)
        self.assertNotIn("router", names)
        self.assertNotIn("svc", names)
        self.assertEqual(names["handler"].type, "function")
        pending = set(self._pending(file_info))
        self.assertIn(("__file_scope__", "Logger"), pending)
        self.assertIn(("handler", "helper"), pending)

    def test_module_level_file_scope_call_lands_in_sqlite_refs(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "main.ts"), "w", encoding="utf-8") as f:
                f.write(
                    "export class Logger { info() {} }\n"
                    "const svc = new Logger();\n"
                    "svc.info();\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                rows = conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                ).fetchall()
        pairs = {
            (r[0].split("::")[-1], r[1].split("::")[-1]) for r in rows
        }
        self.assertIn(("__file_scope__", "Logger.info"), pairs)

    def test_callback_identifier_local_does_not_create_sqlite_ref(self):
        from blindspot.indexing.strategies.typescript_strategy import TypeScriptParsingStrategy

        strategy = TypeScriptParsingStrategy()
        content = (
            "export function user() { return 1; }\n"
            "export function handle(user: any, data: any) { return 0; }\n"
            "function run(user: any) { handle(user, null); }\n"
        )
        _, file_info = strategy.parse_file("src/cb.ts", content)
        pending = self._pending(file_info)
        self.assertNotIn(("run", "user"), pending)
        self.assertIn(("run", "handle"), pending)


class JavaScriptStrategyAuditTests(unittest.TestCase):
    """Regression tests for the JavaScript strategy audit fixes."""

    @staticmethod
    def _names(symbols):
        return {k.split("::")[-1]: v for k, v in symbols.items()}

    @staticmethod
    def _pending(file_info):
        return [
            (caller.split("::")[-1] if "::" in caller else caller, called)
            for caller, called in (getattr(file_info, "pending_calls", None) or [])
        ]

    def _build_refs(self, files):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, content in files.items():
            full = os.path.join(tmp.name, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        self.assertTrue(mgr.build_index(force_rebuild=True))
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                "SELECT caller_symbol_id, called_symbol_id FROM refs"
            ).fetchall()
        return {
            (r[0].split("::")[-1], r[1].split("::")[-1]) for r in rows
        }

    def test_jsx_component_usage_emits_edges(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "function App() {\n"
            "  return <div><Child /><Ns.Button /></div>;\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/App.jsx", content)
        pending = set(self._pending(file_info))
        self.assertIn(("App", "Child"), pending)
        self.assertIn(("App", "Ns.Button"), pending)
        self.assertNotIn(("App", "div"), pending)

    def test_callback_arguments_skip_parameters_and_locals(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "export function user() { return 1; }\n"
            "export function handle(user, data) { return 0; }\n"
            "function run(user, data) {\n"
            "  const local = () => 1;\n"
            "  handle(user, data, local);\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/util.js", content)
        pending = set(self._pending(file_info))
        self.assertNotIn(("run", "user"), pending)
        self.assertNotIn(("run", "data"), pending)
        self.assertNotIn(("run", "local"), pending)
        self.assertIn(("run", "handle"), pending)

    def test_module_level_calls_use_file_scope(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "export function bootstrap() {}\n"
            "bootstrap();\n"
            "function boot() { bootstrap(); }\n"
        )
        symbols, file_info = strategy.parse_file("src/main.js", content)
        names = self._names(symbols)
        self.assertEqual(names["__file_scope__"].type, "module")
        pending = self._pending(file_info)
        self.assertNotIn(("main.js:2", "bootstrap"), pending)
        self.assertNotIn(("main.js:2", "bootstrap()"), pending)
        self.assertIn(("__file_scope__", "bootstrap"), set(pending))
        self.assertIn(("boot", "bootstrap"), set(pending))
        self.assertIn(
            f"src/main.js::__file_scope__", names["bootstrap"].called_by
        )

    def test_module_level_call_lands_in_sqlite_refs(self):
        pairs = self._build_refs({
            "src/main.js": (
                "export class Logger { info() {} }\n"
                "const svc = new Logger();\n"
                "svc.info();\n"
            )
        })
        self.assertIn(("__file_scope__", "Logger.info"), pairs)

    def test_nested_arrow_locals_are_not_module_symbols(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "function f() {\n"
            "  const g = () => { svc.go(); };\n"
            "  g();\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/a.js", content)
        names = self._names(symbols)
        self.assertIn("f", names)
        self.assertNotIn("g", names)
        pending = set(self._pending(file_info))
        self.assertIn(("f", "svc.go"), pending)
        self.assertIn(("f", "g"), pending)

    def test_class_field_handler_becomes_method_symbol(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "class C {\n"
            "  handler = () => { this.svc.go(); };\n"
            "  run() { this.handler(); }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/c.js", content)
        names = self._names(symbols)
        self.assertEqual(names["C.handler"].type, "method")
        pending = set(self._pending(file_info))
        self.assertIn(("C.handler", "C.svc.go"), pending)
        self.assertIn(("C.run", "C.handler"), pending)

    def test_new_expression_emits_class_ref(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "function make() { return new Logger(); }\n"
            "function makeMore() { return new ns.Logger(); }\n"
        )
        _, file_info = strategy.parse_file("src/make.js", content)
        pending = set(self._pending(file_info))
        self.assertIn(("make", "Logger"), pending)
        self.assertIn(("makeMore", "Logger"), pending)

    def test_getter_and_setter_do_not_collide(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "class Box {\n"
            "  get value() { return 1; }\n"
            "  set value(v) { this.x = v; }\n"
            "}\n"
        )
        symbols, _ = strategy.parse_file("src/box.js", content)
        names = self._names(symbols)
        self.assertIn("Box.get value", names)
        self.assertIn("Box.set value", names)
        self.assertEqual(names["Box.get value"].type, "method")

    def test_object_literal_method_not_registered_as_class_method(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "const api = { handle(req) { svc.go(); } };\n"
            "function outer() { const inner = { x() { helper(); } }; }\n"
        )
        symbols, file_info = strategy.parse_file("src/o.js", content)
        names = self._names(symbols)
        self.assertNotIn("api.handle", names)
        self.assertNotIn("handle", names)
        self.assertNotIn("outer.x", names)
        pending = set(self._pending(file_info))
        self.assertIn(("__file_scope__", "svc.go"), pending)
        self.assertIn(("outer", "helper"), pending)

    def test_in_class_call_and_super_resolution(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "class Child extends Base {\n"
            "  run() { helper(); this.run(); super.run(); }\n"
            "  helper() {}\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/c.js", content)
        pending = set(self._pending(file_info))
        self.assertIn(("Child.run", "Child.helper"), pending)
        self.assertIn(("Child.run", "Base.run"), pending)
        self.assertIn(("Child.run", "Child.run"), pending)

    def test_require_and_dynamic_import_collected_as_imports(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "const svc = require('./svc');\n"
            "const lazy = import('./lazy');\n"
        )
        _, file_info = strategy.parse_file("src/r.js", content)
        self.assertIn("./svc", file_info.imports)
        self.assertIn("./lazy", file_info.imports)
        self.assertNotIn("require", {called for _, called in self._pending(file_info)})

    def test_import_aliases_and_namespaces_resolve_to_original_names(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "import { A as B, C } from './a';\n"
            "import * as ns from './ns';\n"
            "import X from './x';\n"
            "function f() { B.go(); new X(); new ns.Thing(); }\n"
        )
        _, file_info = strategy.parse_file("src/imp.js", content)
        pending = set(self._pending(file_info))
        self.assertIn(("f", "A.go"), pending)
        self.assertIn(("f", "X"), pending)
        self.assertIn(("f", "Thing"), pending)

    def test_class_expressions_and_anonymous_default_exports(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "const Foo = class { run() { helper(); } };\n"
            "export default class { run() {} }\n"
            "export default function() {}\n"
        )
        symbols, file_info = strategy.parse_file("src/expr.js", content)
        names = self._names(symbols)
        self.assertEqual(names["Foo"].type, "class")
        self.assertIn("Foo.run", names)
        self.assertIn("default.run", names)
        self.assertEqual(names["default"].type, "function")
        self.assertIn(("Foo.run", "helper"), set(self._pending(file_info)))

    def test_private_identifiers_are_normalized(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "class Svc {\n"
            "  #dep = new Dep();\n"
            "  #privateMethod() {}\n"
            "  m() { this.#dep.go(); this.#privateMethod(); }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("src/priv.js", content)
        names = self._names(symbols)
        self.assertIn("Svc.privateMethod", names)
        self.assertNotIn("Svc.#privateMethod", names)
        pending = set(self._pending(file_info))
        self.assertIn(("Svc.m", "Dep.go"), pending)
        self.assertIn(("Svc.m", "Svc.privateMethod"), pending)

    def test_export_clause_not_duplicated(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = "const a = 1;\nexport { a };\n"
        _, file_info = strategy.parse_file("src/e.js", content)
        self.assertEqual(file_info.exports, ["export { a };"])

    def test_non_callable_top_level_consts_not_registered_as_functions(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "const router = express.Router();\n"
            "const svc = new Logger();\n"
            "const handler = () => helper();\n"
        )
        symbols, file_info = strategy.parse_file("src/top.js", content)
        names = self._names(symbols)
        self.assertNotIn("router", names)
        self.assertNotIn("svc", names)
        self.assertEqual(names["handler"].type, "function")
        pending = set(self._pending(file_info))
        self.assertIn(("__file_scope__", "Logger"), pending)
        self.assertIn(("handler", "helper"), pending)

    def test_optional_chaining_and_parenthesized_receivers_unwrapped(self):
        from blindspot.indexing.strategies.javascript_strategy import JavaScriptParsingStrategy

        strategy = JavaScriptParsingStrategy()
        content = (
            "class C {\n"
            "  constructor() { this.svc = new Svc(); }\n"
            "  go() { this.svc?.go(); (this.svc)?.go(); }\n"
            "}\n"
        )
        _, file_info = strategy.parse_file("src/opt.js", content)
        pending = set(self._pending(file_info))
        self.assertIn(("C.go", "Svc.go"), pending)

    def test_mts_and_cts_extensions_supported(self):
        from blindspot.adapters.language_syntax import get_syntax_for_file
        from blindspot.adapters.project_structure import get_project_structure
        from blindspot.adapters.symbol_resolver import _has_indexed_caller_edges
        from blindspot.config import EXTENSION_LANGUAGE_MAP
        from blindspot.constants import SUPPORTED_EXTENSIONS

        for ext in (".mts", ".cts"):
            self.assertIn(ext, SUPPORTED_EXTENSIONS)
            self.assertEqual(EXTENSION_LANGUAGE_MAP.get(ext), "typescript")
            self.assertEqual(get_syntax_for_file(f"a{ext}").name, "typescript")
            self.assertTrue(_has_indexed_caller_edges(f"src/a{ext}"))
        for decl in ("a.d.mts", "a.d.cts"):
            self.assertEqual(get_syntax_for_file(decl).name, "typescript")

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.mts"), "w", encoding="utf-8") as f:
                f.write("export const x = 1;\n")
            structure = get_project_structure(tmp)
        self.assertEqual(structure.language, "typescript")
        self.assertIn(".mts", structure.source_extensions)
        self.assertIn(".cts", structure.source_extensions)
        self.assertIn(".js", structure.source_extensions)
