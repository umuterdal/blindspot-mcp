import os
import shutil
import tempfile
import time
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


class StaleLineCorrectionTests(unittest.TestCase):
    """Editing a file above a symbol must not return the wrong code block."""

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

    def _shift(self, repo):
        path = os.path.join(repo, "app/models.py")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n" * 15 + content)
        future = time.time() + 5
        os.utime(path, (future, future))

    def test_symbol_body_and_edit_region_follow_shifted_lines(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, repo = self._setup()
        fresh = CodeIntelligenceService(ctx).get_symbol_body(
            "app/models.py", "save", compact=True, owner="User",
        )
        self.assertEqual(fresh["line"], 8)
        self.assertFalse(fresh.get("line_corrected_from_live_parse"))

        self._shift(repo)
        body = CodeIntelligenceService(ctx).get_symbol_body(
            "app/models.py", "save", compact=False, owner="User",
        )
        self.assertEqual(body["line"], 23)
        self.assertTrue(body.get("line_corrected_from_live_parse"))
        self.assertEqual(body.get("indexed_line"), 8)
        self.assertIn("def save(self)", (body.get("code") or "").splitlines()[0])

        region = FileEditService(ctx).get_edit_region(
            "app/models.py", symbol="save", owner="User", context_lines=0,
        )
        self.assertEqual(region["target_start"], 23)
        self.assertTrue(region.get("line_corrected_from_live_parse"))
        self.assertIn("def save(self)", region["content"])

    def test_context_symbol_reports_correction(self):
        from blindspot.services.context_engine_service import ContextEngineService

        ctx, repo = self._setup()
        self._shift(repo)
        result = ContextEngineService(ctx).get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="before_edit", include_source=False,
        )
        sc = result["symbol_context"]
        self.assertEqual(sc["line"], 23)
        self.assertTrue(sc.get("line_corrected_from_live_parse"))
        self.assertEqual(sc.get("indexed_line"), 8)

    def test_live_parse_is_cached_per_file_version(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services import code_intelligence_service as ci_module
        from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

        ctx, repo = self._setup()
        ci_module._LIVE_SYMBOL_LINES_CACHE.clear()
        self.addCleanup(ci_module._LIVE_SYMBOL_LINES_CACHE.clear)
        calls = {"count": 0}
        original = PythonParsingStrategy.parse_file

        def counting(self, *args, **kwargs):
            calls["count"] += 1
            return original(self, *args, **kwargs)

        PythonParsingStrategy.parse_file = counting
        try:
            ci = CodeIntelligenceService(ctx)
            ci.get_symbol_body("app/models.py", "save", compact=True, owner="User")
            ci.get_symbol_body("app/models.py", "save", compact=True, owner="User")
            ci.get_symbol_body("app/models.py", "User", compact=True)
            after_same_version = calls["count"]

            self._shift(repo)
            ci.get_symbol_body("app/models.py", "save", compact=True, owner="User")
            after_edit = calls["count"]
        finally:
            PythonParsingStrategy.parse_file = original

        self.assertEqual(after_same_version, 1)
        self.assertEqual(after_edit, 2)

    def _delete_user_save(self, repo):
        path = os.path.join(repo, "app/models.py")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        removed = content.replace(
            '    def save(self) -> None:\n        print(f"saving user {self.name}")\n', ""
        )
        self.assertNotEqual(removed, content)
        with open(path, "w", encoding="utf-8") as f:
            f.write(removed)
        future = time.time() + 5
        os.utime(path, (future, future))

    def test_deleted_symbol_is_reported_as_stale_not_empty_code(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, repo = self._setup()
        self._delete_user_save(repo)
        ci = CodeIntelligenceService(ctx)
        body = ci.get_symbol_body("app/models.py", "save", owner="User")
        self.assertEqual(body["status"], "error")
        self.assertTrue(body.get("index_stale"))
        self.assertIn("no longer exists", body["message"])
        self.assertIn("build_deep_index", body["message"])

        region = FileEditService(ctx).get_edit_region(
            "app/models.py", symbol="save", owner="User",
        )
        self.assertEqual(region["status"], "error")
        self.assertTrue(region.get("index_stale"))

        # Sibling symbols are still corrected from the live parse.
        order = ci.get_symbol_body("app/models.py", "save", owner="Order", compact=True)
        self.assertEqual(order["status"], "success")
        self.assertTrue(order.get("line_corrected_from_live_parse"))

    def test_deleted_symbol_context_does_not_leak_stale_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService

        ctx, repo = self._setup()
        self._delete_user_save(repo)
        result = ContextEngineService(ctx).get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="before_edit", include_source=False,
        )
        sc = result["symbol_context"]
        self.assertFalse(sc["found"])
        self.assertTrue(sc.get("index_stale"))
        self.assertEqual(result["direct_callers"], [])
        self.assertEqual(result["indirect_dependents"], [])
        self.assertEqual(result["risk_reasons"], [])
        self.assertEqual(result["relationship_context"], {})
        self.assertEqual(result["impact_context"], {})
        self.assertEqual(result["related_files"], ["app/models.py"])
        self.assertIn("stale_index", result["missing_context"])
        self.assertEqual(result["confidence"], "low")

    def test_deleted_file_is_dropped_from_find_files_and_body_errors(self):
        from blindspot.services.file_discovery_service import FileDiscoveryService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        ctx, repo = self._setup()
        os.remove(os.path.join(repo, "app/order_service.py"))
        files = FileDiscoveryService(ctx).find_files("*.py")
        self.assertNotIn("app/order_service.py", files)
        body = CodeIntelligenceService(ctx).get_symbol_body(
            "app/order_service.py", "place_order", compact=True,
        )
        self.assertEqual(body["status"], "error")

    def test_newly_added_symbol_is_found_via_live_parse_and_flagged(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, repo = self._setup()
        path = os.path.join(repo, "app/user_service.py")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(content + "\n\ndef cancel_user(user_id):\n    return user_id\n")
        future = time.time() + 5
        os.utime(path, (future, future))

        body = CodeIntelligenceService(ctx).get_symbol_body(
            "app/user_service.py", "cancel_user", compact=True,
        )
        self.assertEqual(body["status"], "success")
        self.assertTrue(body.get("found_via_live_parse"))
        self.assertTrue(body.get("index_stale"))
        self.assertEqual(body["line"], 12)
        region = FileEditService(ctx).get_edit_region(
            "app/user_service.py", symbol="cancel_user", context_lines=0,
        )
        self.assertEqual(region["status"], "success")
        self.assertEqual(region["target_start"], 12)
        result = ContextEngineService(ctx).get_context(
            target="app/user_service.py", symbol="cancel_user",
            intent="before_edit", include_source=False,
        )
        sc = result["symbol_context"]
        self.assertTrue(sc["found"])
        self.assertTrue(sc.get("found_via_live_parse"))
        self.assertTrue(sc.get("index_stale"))
        self.assertIn("missing from the deep index", " ".join(result["risk_reasons"]))
        self.assertIn("stale_index", result["missing_context"])


if __name__ == "__main__":
    unittest.main()
