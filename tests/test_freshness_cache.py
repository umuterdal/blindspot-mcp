import os
import tempfile
import unittest


class FreshnessCacheTests(unittest.TestCase):
    """Edits within the freshness TTL must still report stale."""

    def _make_project(self, tmp: str) -> str:
        project = os.path.join(tmp, "proj")
        os.makedirs(project)
        with open(os.path.join(project, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(project, "service.py"), "w", encoding="utf-8") as f:
            f.write("def helper():\n    return 1\n\ndef caller():\n    return helper()\n")
        return project

    def test_focus_file_edit_within_ttl_reports_stale(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            project = self._make_project(tmp)
            mgr = SQLiteIndexManager()
            mgr.set_project_path(project)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            mgr._is_loaded = True
            first = mgr.get_index_freshness(focus_files=["service.py"])
            self.assertEqual(first["status"], "fresh")
            # Edit inside the TTL window: cached "fresh" must not mask it.
            path = os.path.join(project, "service.py")
            future = os.path.getmtime(path) + 120
            os.utime(path, (future, future))
            second = mgr.get_index_freshness(focus_files=["service.py"])
            self.assertEqual(second["status"], "stale")
            self.assertIn("service.py", second["examples"])

    def test_project_intent_reports_stale_index_and_empty_repo_confidence(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        class _L:
            def __init__(self, p, mgr=None):
                self.base_path = p
                self.settings = None
                self.file_count = 0
                self.index_manager = mgr

        class _R:
            def __init__(self, p, mgr=None):
                self.lifespan_context = _L(p, mgr)

        class _C:
            def __init__(self, p, mgr=None):
                self.request_context = _R(p, mgr)

        with tempfile.TemporaryDirectory() as tmp:
            project = self._make_project(tmp)
            ctx = _C(project)
            ProjectManagementService(ctx).initialize_project(project)
            IndexManagementService(ctx).rebuild_deep_index()
            mgr = ctx.request_context.lifespan_context.index_manager
            from blindspot.indexing import get_index_manager
            mgr = mgr or get_index_manager()
            path = os.path.join(project, "service.py")
            future = os.path.getmtime(path) + 120
            os.utime(path, (future, future))
            stale = ContextEngineService(ctx).get_context(intent="project")
            self.assertIn("stale_index", stale.get("missing_context", []))
            self.assertEqual(stale.get("index_freshness", {}).get("status"), "stale")

        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "empty")
            os.makedirs(empty)
            with open(os.path.join(empty, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            ctx = _C(empty)
            ProjectManagementService(ctx).initialize_project(empty)
            result = ContextEngineService(ctx).get_context(intent="project")
            self.assertIn("no_indexed_files", result.get("missing_context", []))
            self.assertNotEqual(result.get("confidence"), "high")


if __name__ == "__main__":
    unittest.main()
