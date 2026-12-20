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


class QualifiedSymbolInputTests(unittest.TestCase):
    """symbol='User.save' must work with or without owner=User across tools."""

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
        return ctx, repo

    def test_qualified_symbol_without_owner_reports_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService

        ctx, _ = self._setup()
        result = ContextEngineService(ctx).get_context(
            target="app/models.py", symbol="User.save",
            intent="before_edit", include_source=False,
        )
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["symbol_context"]["found"])
        self.assertEqual(
            [d["file"] for d in result.get("direct_callers", [])],
            ["app/user_service.py"],
        )

    def test_qualified_symbol_with_matching_owner(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, _ = self._setup()
        result = ContextEngineService(ctx).get_context(
            target="app/models.py", symbol="User.save", owner="User",
            intent="before_edit", include_source=False,
        )
        self.assertTrue(result["symbol_context"]["found"])
        self.assertEqual(
            [d["file"] for d in result.get("direct_callers", [])],
            ["app/user_service.py"],
        )
        body = CodeIntelligenceService(ctx).get_symbol_body(
            "app/models.py", "User.save", compact=True, owner="User",
        )
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["canonical_name"], "User.save")
        region = FileEditService(ctx).get_edit_region(
            "app/models.py", symbol="User.save", owner="User",
        )
        self.assertEqual(region["status"], "success")
        self.assertEqual(region["canonical_name"], "User.save")

    def test_conflicting_owner_reports_not_found(self):
        from blindspot.services.context_engine_service import ContextEngineService

        ctx, _ = self._setup()
        result = ContextEngineService(ctx).get_context(
            target="app/models.py", symbol="User.save", owner="Order",
            intent="before_edit", include_source=False,
        )
        self.assertFalse(result["symbol_context"]["found"])
        self.assertEqual(result.get("direct_callers"), [])

    def test_owner_selects_method_when_top_level_function_shares_name(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.file_edit_service import FileEditService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(repo, "m.py"), "w", encoding="utf-8") as f:
                f.write(
                    "class Helper:\n    def run(self):\n        return 1\n\n"
                    "def run():\n    return 2\n"
                )
            ctx = _Ctx._C(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            svc = FileEditService(ctx)
            method_region = svc.get_edit_region("m.py", symbol="run", owner="Helper")
            bad_owner = svc.get_edit_region("m.py", symbol="run", owner="Nope")
        self.assertEqual(method_region["status"], "success")
        self.assertEqual(method_region["canonical_name"], "Helper.run")
        self.assertEqual(method_region["target_start"], 2)
        self.assertEqual(bad_owner["status"], "error")
        self.assertIn("Helper.run", bad_owner["available_symbols"])


if __name__ == "__main__":
    unittest.main()
