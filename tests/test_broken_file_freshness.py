import os
import tempfile
import time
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


class BrokenFileFreshnessTests(unittest.TestCase):
    """A permanently unparseable file must not keep the index 'stale' forever."""

    def test_broken_file_is_not_reported_as_added_after_build(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.indexing import get_index_manager

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(repo, "good.py"), "w", encoding="utf-8") as f:
                f.write("def alpha():\n    return 1\n")
            with open(os.path.join(repo, "broken.py"), "w", encoding="utf-8") as f:
                f.write("def broken(:\n")

            ctx = _Ctx._C(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            mgr = get_index_manager()
            mgr._freshness_cache = None

            result = ContextEngineService(ctx).get_context(
                target="good.py", intent="before_edit",
            )
            self.assertNotIn("stale_index", result.get("missing_context", []))

            # A genuinely new file after the build still reports stale.
            with open(os.path.join(repo, "newfile.py"), "w", encoding="utf-8") as f:
                f.write("def n():\n    return 3\n")
            future = time.time() + 5
            os.utime(os.path.join(repo, "newfile.py"), (future, future))
            mgr._freshness_cache = None
            stale = ContextEngineService(ctx).get_context(
                target="good.py", intent="before_edit",
            )
            self.assertIn("stale_index", stale.get("missing_context", []))
            self.assertIn(
                "newfile.py",
                stale.get("index_freshness", {}).get("examples", []),
            )


if __name__ == "__main__":
    unittest.main()
