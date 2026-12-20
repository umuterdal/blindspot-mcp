import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"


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


class SymbolInputValidationTests(unittest.TestCase):
    """Blank/punctuation-only symbol input must fail with a clear message."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        shutil.copytree(FIXTURE, repo)
        ctx = _Ctx._C(repo)
        ProjectManagementService(ctx).initialize_project(repo)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx

    def test_symbol_body_rejects_blank_symbol(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        ci = CodeIntelligenceService(self._setup())
        for name in ("", "   ", "."):
            result = ci.get_symbol_body("app/models.py", name)
            self.assertEqual(result["status"], "error")
            self.assertIn("empty", result["message"].lower())

    def test_edit_region_rejects_punctuation_only_symbol(self):
        from blindspot.services.file_edit_service import FileEditService

        svc = FileEditService(self._setup())
        result = svc.get_edit_region("app/models.py", symbol=" . ")
        self.assertEqual(result["status"], "error")
        self.assertIn("symbol", result["message"].lower())

    def test_symbol_body_without_project_path_reports_setup_message(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        ctx = _Ctx._C("")
        result = CodeIntelligenceService(ctx).get_symbol_body("a.py", "x")
        self.assertEqual(result["status"], "error")
        self.assertIn("set_project_path", result["message"])

    def test_context_engine_rejects_non_string_arguments(self):
        from blindspot.services.context_engine_service import ContextEngineService

        ctx = self._setup()
        svc = ContextEngineService(ctx)
        for kwargs in (
            {"target": 123, "intent": "file"},
            {"target": "app/models.py", "symbol": 123},
            {"target": "app/models.py", "owner": 123},
            {"target": "app/models.py", "query": 123},
        ):
            with self.subTest(kwargs=kwargs):
                result = svc.get_context(**kwargs)
                self.assertEqual(result["status"], "error")
                self.assertIn("must be a string", result["message"])


if __name__ == "__main__":
    unittest.main()
