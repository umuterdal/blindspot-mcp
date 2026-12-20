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


class DocumentFileSymbolLookupTests(unittest.TestCase):
    """Non-code files have no symbols; tools must say so with a useful hint."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = os.path.join(tmp.name, "src")
        os.makedirs(src)
        with open(os.path.join(tmp.name, "config.yaml"), "w", encoding="utf-8") as f:
            f.write("name: demo\ndeps:\n  - a\n")
        with open(os.path.join(tmp.name, "README.md"), "w", encoding="utf-8") as f:
            f.write("# Title\nsome text\n")
        with open(os.path.join(src, "m.py"), "w", encoding="utf-8") as f:
            f.write("def f():\n    return 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx

    def test_get_context_yaml_symbol_reports_document_only(self):
        from blindspot.services.context_engine_service import ContextEngineService

        result = ContextEngineService(self._setup()).get_context(
            target="config.yaml", intent="before_edit", symbol="name",
            include_source=False,
        )
        sc = result["symbol_context"]
        self.assertFalse(sc["found"])
        self.assertTrue(sc["symbol_lookup_unavailable"])
        self.assertEqual(sc["language"], "yaml")
        self.assertIn("No code symbols", sc["message"])
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("get_edit_region", steps)
        self.assertIn("search_code", steps)
        self.assertNotIn("owner=", steps)

    def test_get_symbol_body_markdown_reports_document_only(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        body = CodeIntelligenceService(self._setup()).get_symbol_body(
            "README.md", "Title", compact=True,
        )
        self.assertEqual(body["status"], "error")
        self.assertTrue(body["symbol_lookup_unavailable"])
        self.assertEqual(body["language"], "markdown")
        self.assertIn("No code symbols", body["message"])
        self.assertIn("get_edit_region", body["message"])

    def test_code_file_missing_symbol_keeps_original_message(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        body = CodeIntelligenceService(self._setup()).get_symbol_body(
            "src/m.py", "zzz", compact=True,
        )
        self.assertEqual(body["message"], "Symbol 'zzz' not found in file")
        self.assertNotIn("symbol_lookup_unavailable", body)

    def test_compact_envelope_preserves_document_flags(self):
        from blindspot.server import _compact_response

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        payload = {
            "status": "error",
            "symbol_name": "name",
            "language": "yaml",
            "symbol_lookup_unavailable": True,
            "padding": "x" * 4000,
        }
        compact = _compact_response("get_symbol_body", payload, _Ctx._C(tmp.name))
        self.assertIn("detail_file", compact)
        self.assertTrue(compact["symbol_lookup_unavailable"])
        self.assertEqual(compact["language"], "yaml")


if __name__ == "__main__":
    unittest.main()
