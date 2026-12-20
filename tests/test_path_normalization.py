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


class AbsoluteAndDirectoryTargetTests(unittest.TestCase):
    """Absolute in-project paths and directories must get actionable results."""

    def _setup(self, tmp):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        repo = os.path.join(tmp, "repo")
        shutil.copytree(FIXTURE, repo)
        ctx = _Ctx._C(repo)
        ProjectManagementService(ctx).initialize_project(repo)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx, repo

    def test_absolute_target_is_normalized_for_context_and_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, repo = self._setup(tmp)
            abs_path = os.path.join(repo, "app/models.py")
            result = ContextEngineService(ctx).get_context(
                target=abs_path, intent="before_edit", symbol="save",
                owner="User", include_source=False,
            )
            body = CodeIntelligenceService(ctx).get_symbol_body(
                abs_path, "save", compact=True, owner="User",
            )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["target"]["file_path"], "app/models.py")
        self.assertEqual(
            [item["file"] for item in result.get("direct_callers", [])],
            ["app/user_service.py"],
        )
        self.assertNotIn("deep_index", result.get("missing_context", []))
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["file_path"], "app/models.py")
        self.assertEqual(
            [c["file"] for c in body.get("cross_file_callers", [])],
            ["app/user_service.py"],
        )

    def test_directory_target_returns_actionable_error(self):
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            result = ContextEngineService(ctx).get_context(
                target="app", intent="file",
            )
        self.assertEqual(result["status"], "error")
        self.assertIn("directory", result["message"])
        self.assertIn("find_files", result["message"])

    def test_backslash_and_duplicate_separators_normalized(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            svc = ContextEngineService(ctx)
            results = []
            for variant in ("app\\models.py", "app//models.py", "./app/models.py"):
                r = svc.get_context(
                    target=variant, symbol="save", owner="User",
                    intent="before_edit", include_source=False,
                )
                results.append(r)
            body = CodeIntelligenceService(ctx).get_symbol_body(
                "app\\models.py", "save", compact=True, owner="User",
            )
        for r in results:
            self.assertEqual(r["status"], "success")
            self.assertEqual(r["target"]["file_path"], "app/models.py")
            self.assertEqual(
                [d["file"] for d in r.get("direct_callers", [])],
                ["app/user_service.py"],
            )
            self.assertNotIn("deep_index", r.get("missing_context", []))
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["file_path"], "app/models.py")
        self.assertEqual(
            [c["file"] for c in body.get("cross_file_callers", [])],
            ["app/user_service.py"],
        )

    def test_overview_mentions_missing_symbol(self):
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            result = ContextEngineService(ctx).get_context(
                target="app/models.py", intent="before_edit", symbol="nope",
            )
        self.assertIn("not found", result["overview"])
        self.assertIn("symbol:nope", result["missing_context"])

    def test_impact_without_symbol_suggests_symbol_scope(self):
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            result = ContextEngineService(ctx).get_context(
                target="app/models.py", intent="impact",
            )
        steps = " ".join(result.get("suggested_next_steps", []))
        self.assertIn("symbol=<name>", steps)

    def test_dot_segments_normalized_across_tools(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.file_edit_service import FileEditService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            weird = "app/../app/models.py"
            ctx_res = ContextEngineService(ctx).get_context(
                target=weird, symbol="User.save", intent="before_edit",
                include_source=False,
            )
            edit_res = FileEditService(ctx).get_edit_region(
                weird, symbol="User.save",
            )
            body_res = CodeIntelligenceService(ctx).get_symbol_body(
                weird, "User.save", compact=True,
            )
        self.assertEqual(ctx_res["status"], "success")
        self.assertEqual(ctx_res["target"]["file_path"], "app/models.py")
        self.assertEqual(
            [d["file"] for d in ctx_res.get("direct_callers", [])],
            ["app/user_service.py"],
        )
        self.assertEqual(edit_res["status"], "success")
        self.assertEqual(edit_res.get("canonical_name"), "User.save")
        self.assertEqual(body_res["status"], "success")
        self.assertEqual(body_res["file_path"], "app/models.py")
        self.assertEqual(
            [c["file"] for c in body_res.get("cross_file_callers", [])],
            ["app/user_service.py"],
        )

    def test_traversal_still_rejected(self):
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            result = ContextEngineService(ctx).get_context(
                target="../escape.py", intent="file",
            )
        self.assertEqual(result["status"], "error")
        self.assertIn("traversal", result["message"].lower())

    def test_whitespace_padded_paths_resolve(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.file_edit_service import FileEditService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        with tempfile.TemporaryDirectory() as tmp:
            ctx, _ = self._setup(tmp)
            padded = " app/models.py "
            ctx_res = ContextEngineService(ctx).get_context(
                target=padded, symbol="User.save", intent="before_edit",
                include_source=False,
            )
            edit_res = FileEditService(ctx).get_edit_region(
                padded, symbol="User.save",
            )
            body_res = CodeIntelligenceService(ctx).get_symbol_body(
                padded, "User.save", compact=True,
            )
        self.assertEqual(ctx_res["status"], "success")
        self.assertEqual(ctx_res["target"]["file_path"], "app/models.py")
        self.assertEqual(edit_res["status"], "success")
        self.assertEqual(edit_res.get("canonical_name"), "User.save")
        self.assertEqual(body_res["status"], "success")
        self.assertEqual(body_res["file_path"], "app/models.py")


    def test_project_path_with_surrounding_whitespace_initializes(self):
        from blindspot.services.project_management_service import ProjectManagementService

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _Ctx._C("")
            message = ProjectManagementService(ctx).initialize_project(f"  {tmp}  ")
            self.assertIn(tmp, message)
            self.assertEqual(ctx.request_context.lifespan_context.base_path, tmp)


if __name__ == "__main__":
    unittest.main()
