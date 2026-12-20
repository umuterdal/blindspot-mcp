import os
import tempfile
import unittest
from pathlib import Path


class FileDiscoveryValidationTests(unittest.TestCase):
    """find_files must validate max_results and return stable ordering."""

    def _service(self, repo):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.file_discovery_service import FileDiscoveryService

        class _L:
            base_path = ""
            settings = None
            file_count = 0
            index_manager = None

        class _R:
            lifespan_context = _L()

        class _C:
            request_context = _R()

        ctx = _C()
        ProjectManagementService(ctx).initialize_project(repo)
        return FileDiscoveryService(ctx)

    def test_sorted_and_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(os.path.join(repo, "src"))
            with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            for rel in ("b.py", "a.py", "src/z.py", "src/m.py"):
                with open(os.path.join(repo, rel), "w", encoding="utf-8") as f:
                    f.write("x = 1\n")
            svc = self._service(repo)
            self.assertEqual(svc.find_files("*.py"), ["a.py", "b.py", "src/m.py", "src/z.py"])
            self.assertEqual(svc.find_files("*.py", max_results=2), ["a.py", "b.py"])
            self.assertEqual(len(svc.find_files("*.py", max_results=None)), 4)
            for bad in (0, -1, True, "3"):
                with self.assertRaises(ValueError):
                    svc.find_files("*.py", max_results=bad)
            for bad_pattern in (5, None, ["*.py"]):
                with self.assertRaises(ValueError):
                    svc.find_files(bad_pattern)


if __name__ == "__main__":
    unittest.main()
