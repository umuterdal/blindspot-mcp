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


class ProjectSnapshotDeepIndexSignalTests(unittest.TestCase):
    """Project intent must say when the deep index (classes/hotspots) is missing."""

    def test_missing_deep_index_flagged_then_cleared(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(repo, "a.py"), "w", encoding="utf-8") as f:
                f.write("class Foo:\n    def bar(self):\n        return 1\n")
            ctx = _Ctx._C(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            svc = ContextEngineService(ctx)

            before = svc.get_context(intent="project")
            self.assertIn("deep_index", before.get("missing_context", []))
            self.assertTrue(
                any("build_deep_index" in step for step in before.get("suggested_next_steps", []))
            )

            IndexManagementService(ctx).rebuild_deep_index()
            after = svc.get_context(intent="project")
            self.assertNotIn("deep_index", after.get("missing_context", []))
            self.assertTrue(after["project_snapshot"].get("top_classes"))


if __name__ == "__main__":
    unittest.main()
