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


class FreshnessAddedFileTests(unittest.TestCase):
    """A file added inside the freshness cache TTL must still report stale."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = os.path.join(tmp.name, "src")
        os.makedirs(src)
        with open(os.path.join(src, "core.py"), "w", encoding="utf-8") as f:
            f.write("def target(x):\n    return x * 2\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return tmp.name, ctx

    def test_added_file_within_ttl_invalidates_freshness_cache(self):
        from blindspot.indexing import get_index_manager

        project, ctx = self._setup()
        mgr = get_index_manager()
        first = mgr.get_index_freshness()
        self.assertEqual(first["status"], "fresh")

        with open(os.path.join(project, "src", "newcaller.py"), "w", encoding="utf-8") as f:
            f.write("from src.core import target\ndef fresh():\n    return target(1)\n")
        second = mgr.get_index_freshness()
        self.assertEqual(second["status"], "stale")
        self.assertGreaterEqual(second.get("added_files", 0), 1)
        self.assertIn("src/newcaller.py", second.get("examples", []))

    def test_context_reports_stale_index_and_low_confidence_after_added_file(self):
        from blindspot.services.context_engine_service import ContextEngineService

        project, ctx = self._setup()
        svc = ContextEngineService(ctx)
        first = svc.get_context(
            target="src/core.py", intent="impact", symbol="target",
            include_source=False,
        )
        self.assertEqual(first["confidence"], "high")
        self.assertNotIn("stale_index", first["missing_context"])

        with open(os.path.join(project, "src", "newcaller.py"), "w", encoding="utf-8") as f:
            f.write("from src.core import target\ndef fresh():\n    return target(1)\n")
        second = svc.get_context(
            target="src/core.py", intent="impact", symbol="target",
            include_source=False,
        )
        self.assertIn("stale_index", second["missing_context"])
        self.assertEqual(second["confidence"], "low")
        self.assertIn("stale", second.get("index_freshness", {}).get("status", ""))
        self.assertTrue(
            any("build_deep_index" in step for step in second["suggested_next_steps"])
        )

    def test_existing_file_edit_still_reports_stale_inside_ttl(self):
        from blindspot.services.context_engine_service import ContextEngineService

        project, ctx = self._setup()
        svc = ContextEngineService(ctx)
        svc.get_context(
            target="src/core.py", intent="impact", symbol="target",
            include_source=False,
        )
        core = os.path.join(project, "src", "core.py")
        future = os.path.getmtime(core) + 120
        os.utime(core, (future, future))
        stale = svc.get_context(
            target="src/core.py", intent="impact", symbol="target",
            include_source=False,
        )
        self.assertIn("stale_index", stale["missing_context"])

    def test_freshness_tree_fingerprint_ignores_excluded_dirs(self):
        from blindspot.indexing import get_index_manager

        project, _ctx = self._setup()
        mgr = get_index_manager()
        os.makedirs(os.path.join(project, ".git"), exist_ok=True)
        before = mgr._project_tree_fingerprint()
        with open(os.path.join(project, ".git", "x"), "w", encoding="utf-8") as f:
            f.write("x")
        # .git is filtered out of the walk, so the fingerprint is unchanged.
        after = mgr._project_tree_fingerprint()
        self.assertEqual(before, after)

    def test_freshness_tree_fingerprint_changes_on_new_file(self):
        from blindspot.indexing import get_index_manager

        project, _ctx = self._setup()
        mgr = get_index_manager()
        before = mgr._project_tree_fingerprint()
        with open(os.path.join(project, "src", "extra.py"), "w", encoding="utf-8") as f:
            f.write("def extra():\n    return 1\n")
        after = mgr._project_tree_fingerprint()
        self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()
