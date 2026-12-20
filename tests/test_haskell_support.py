import os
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


def _write(root, rel, content):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(content)


def _setup(files):
    from blindspot.services.project_management_service import ProjectManagementService
    from blindspot.services.index_management_service import IndexManagementService

    tmp = tempfile.TemporaryDirectory()
    for rel, content in files.items():
        _write(tmp.name, rel, content)
    ctx = _Ctx._C(tmp.name)
    ProjectManagementService(ctx).initialize_project(tmp.name)
    IndexManagementService(ctx).rebuild_deep_index()
    return tmp, ctx


class HaskellFallbackExtractionTests(unittest.TestCase):
    def test_collects_free_application_calls(self):
        from blindspot.indexing.strategies.fallback_strategy import (
            FallbackParsingStrategy,
        )

        content = (
            "module Order where\n"
            "import Pricing\n"
            "total :: Int\n"
            "total = rate 1\n"
        )
        strategy = FallbackParsingStrategy("haskell")
        symbols, info = strategy.parse_file("src/Order.hs", content)
        self.assertIn("src/Order.hs::total", symbols)
        pending = {(c.split("::")[-1], t) for c, t in info.pending_calls}
        self.assertIn(("total", "rate"), pending)


class HaskellSyntaxClassificationTests(unittest.TestCase):
    def test_haskell_syntax_adapter_is_registered(self):
        from blindspot.adapters.language_syntax import get_syntax_for_file

        self.assertEqual(get_syntax_for_file("Order.hs").name, "haskell")

    def test_classifies_import_signature_definition_and_call(self):
        from blindspot.adapters.language_syntax import get_syntax_for_file

        syn = get_syntax_for_file("Order.hs")
        self.assertEqual(syn.classify_usage("total = rate 1", "rate"), "function_call")
        self.assertIsNone(syn.classify_usage("rate x = x + 1", "rate"))
        self.assertEqual(syn.classify_usage("import Pricing", "Pricing"), "import")
        self.assertEqual(syn.classify_usage("rate :: Int -> Int", "rate"), "reference")
        self.assertEqual(
            syn.classify_usage("main = map rate xs", "rate"), "function_call"
        )
        self.assertIsNone(syn.classify_usage("-- rate 1", "rate"))


class HaskellIndexIntegrationTests(unittest.TestCase):
    def _files(self):
        return {
            "src/Pricing.hs": (
                "module Pricing where\n"
                "rate :: Int -> Int\n"
                "rate x = x + 1\n"
            ),
            "src/Order.hs": (
                "module Order where\n"
                "import Pricing\n"
                "total :: Int\n"
                "total = rate 1\n"
            ),
        }

    def test_find_references_reports_cross_file_caller(self):
        from blindspot.services.generic_intelligence_service import (
            GenericIntelligenceService,
        )

        tmp, ctx = _setup(self._files())
        self.addCleanup(tmp.cleanup)
        refs = GenericIntelligenceService(ctx).find_references(
            "rate", definition_file="src/Pricing.hs",
        )
        self.assertIn("src/Order.hs", [r["file"] for r in refs["references"]])
        # The definition's own signature and equation lines are not
        # references to the symbol.
        self.assertNotIn("src/Pricing.hs", [r["file"] for r in refs["references"]])

    def test_context_engine_impact_reports_haskell_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService

        tmp, ctx = _setup(self._files())
        self.addCleanup(tmp.cleanup)
        result = ContextEngineService(ctx).get_context(
            target="src/Pricing.hs", intent="impact", symbol="rate",
            include_source=False,
        )
        self.assertIn(
            "src/Order.hs", [c["file"] for c in result["direct_callers"]]
        )
        caller = next(
            c for c in result["direct_callers"] if c["file"] == "src/Order.hs"
        )
        self.assertEqual(caller["strongest_usage"], "function_call")


if __name__ == "__main__":
    unittest.main()
