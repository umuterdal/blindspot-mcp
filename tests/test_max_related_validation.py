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


class MaxRelatedValidationTests(unittest.TestCase):
    """max_related must reject values that silently empty the context."""

    def _context(self, **kwargs):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            shutil.copytree(FIXTURE, repo)
            ctx = _Ctx._C(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            return ContextEngineService(ctx).get_context(
                target="app/models.py", symbol="save", owner="User",
                include_source=False, **kwargs,
            )

    def test_rejects_zero_and_negative(self):
        for bad in (0, -5):
            result = self._context(max_related=bad)
            self.assertEqual(result["status"], "error", bad)
            self.assertIn("max_related", result["message"])

    def test_rejects_bool(self):
        result = self._context(max_related=True)
        self.assertEqual(result["status"], "error")
        self.assertIn("max_related", result["message"])

    def test_caps_large_value(self):
        result = self._context(max_related=500)
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result.get("direct_callers", [])), 1)


if __name__ == "__main__":
    unittest.main()
