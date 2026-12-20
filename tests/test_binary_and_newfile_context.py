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


class BinaryAndNewFileContextTests(unittest.TestCase):
    """Binary files must error; unindexed new files must still yield context."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(tmp.name, "a.py"), "w", encoding="utf-8") as f:
            f.write("def save():\n    return 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx, tmp.name

    def test_binary_target_errors_with_real_reason(self):
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        ctx, repo = self._setup()
        with open(os.path.join(repo, "data.bin"), "wb") as f:
            f.write(b"\x00\x01\x02binary")
        result = ContextEngineService(ctx).get_context(
            target="data.bin", symbol="save", intent="before_edit",
            include_source=False,
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("Binary", result["message"])
        body = CodeIntelligenceService(ctx).get_symbol_body(
            "data.bin", "save", compact=True,
        )
        self.assertEqual(body["status"], "error")
        self.assertIn("Binary", body["message"])

    def test_new_file_after_index_build_is_parsed_live(self):
        from blindspot.services.context_engine_service import ContextEngineService

        ctx, repo = self._setup()
        with open(os.path.join(repo, "added.py"), "w", encoding="utf-8") as f:
            f.write(
                "class New:\n"
                "    def run(self):\n"
                "        return 1\n\n"
                "def added_fn():\n"
                "    return 2\n"
            )
        svc = ContextEngineService(ctx)
        result = svc.get_context(
            target="added.py", symbol="added_fn", intent="before_edit",
            include_source=False,
        )
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["symbol_context"]["found"])
        self.assertEqual(result["file_context"]["functions"], ["added_fn"])
        self.assertEqual(result["file_context"]["classes"], ["New"])
        method = svc.get_context(
            target="added.py", symbol="run", owner="New", intent="before_edit",
            include_source=False,
        )
        self.assertTrue(method["symbol_context"]["found"])
        self.assertEqual(method["symbol_context"]["canonical_name"], "New.run")


class NewlyAddedFileDiscoveryTests(unittest.TestCase):
    """New files created within the same second as the index must show up."""

    def test_added_file_surfaces_in_find_files_after_ttl(self):
        import time
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.file_discovery_service import FileDiscoveryService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(tmp.name, "a.py"), "w", encoding="utf-8") as f:
            f.write("def save():\n    return 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        svc = FileDiscoveryService(ctx)
        self.assertEqual(svc.find_files("*.py"), ["a.py"])
        with open(os.path.join(tmp.name, "b.py"), "w", encoding="utf-8") as f:
            f.write("def run():\n    return 1\n")
        # Expire the stale-check TTL without relying on wall-clock alignment.
        svc._index_manager._last_stale_check = None
        self.assertEqual(svc.find_files("*.py"), ["a.py", "b.py"])


class ExcludedDirShallowRefreshTests(unittest.TestCase):
    """Editing a file in an excluded directory must not rebuild the index."""

    def test_excluded_dir_change_does_not_trigger_rebuild(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.file_discovery_service import FileDiscoveryService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\nexclude_dirs:\n  - generated\n")
        with open(os.path.join(tmp.name, "a.py"), "w", encoding="utf-8") as f:
            f.write("def save():\n    return 1\n")
        os.makedirs(os.path.join(tmp.name, "generated"))
        with open(os.path.join(tmp.name, "generated", "g.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        svc = FileDiscoveryService(ctx)
        mgr = svc._index_manager
        self.assertEqual(svc.find_files("*.py"), ["a.py"])
        future = 1e12
        os.utime(os.path.join(tmp.name, "generated", "g.py"), (future, future))
        mgr._last_stale_check = None
        self.assertFalse(mgr.refresh_if_stale())
        # A real new source file still triggers a rebuild.
        with open(os.path.join(tmp.name, "b.py"), "w", encoding="utf-8") as f:
            f.write("def run():\n    return 1\n")
        os.utime(os.path.join(tmp.name, "b.py"), (future + 10, future + 10))
        mgr._last_stale_check = None
        self.assertTrue(mgr.refresh_if_stale())
        self.assertIn("b.py", mgr._file_list)


class BrokenFileContextTests(unittest.TestCase):
    """Unparseable files must be flagged instead of returning empty success."""

    def test_broken_file_reports_parse_error(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(tmp.name, "a.py"), "w", encoding="utf-8") as f:
            f.write("def save():\n    return 1\n")
        with open(os.path.join(tmp.name, "broken.py"), "w", encoding="utf-8") as f:
            f.write("def broken(:\n    pass\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        svc = ContextEngineService(ctx)
        broken = svc.get_context(target="broken.py", intent="before_edit")
        self.assertIn("parse_error", broken["missing_context"])
        self.assertNotEqual(broken["confidence"], "high")
        self.assertTrue(any("parsed" in step for step in broken["suggested_next_steps"]))
        good = svc.get_context(target="a.py", intent="before_edit", include_source=False)
        self.assertNotIn("parse_error", good["missing_context"])

    def test_symbol_tools_report_parse_error_not_not_found(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService
        from blindspot.services.context_engine_service import ContextEngineService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        with open(os.path.join(tmp.name, "broken.py"), "w", encoding="utf-8") as f:
            f.write("def broken(:\n    pass\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()

        body = CodeIntelligenceService(ctx).get_symbol_body(
            "broken.py", "broken", compact=True,
        )
        self.assertEqual(body["status"], "error")
        self.assertTrue(body.get("parse_error"))
        self.assertIn("Live parse failed", body["message"])
        self.assertNotEqual(body["message"], "Symbol 'broken' not found in file")

        region = FileEditService(ctx).get_edit_region("broken.py", symbol="broken")
        self.assertEqual(region["status"], "error")
        self.assertTrue(region.get("parse_error"))
        self.assertIn("Live parse failed", region["message"])

        result = ContextEngineService(ctx).get_context(
            target="broken.py", intent="before_edit", symbol="broken",
            include_source=False,
        )
        self.assertIn("parse_error", result["missing_context"])
        self.assertTrue(result["symbol_context"].get("parse_error"))
        self.assertNotIn("not found", result["symbol_context"]["message"].lower())


if __name__ == "__main__":
    unittest.main()
