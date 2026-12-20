import os
import shutil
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


def _write(root, rel, content):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(content)


def _service(root):
    from blindspot.services.project_management_service import ProjectManagementService
    from blindspot.services.search_service import SearchService

    ctx = _Ctx._C(root)
    ProjectManagementService(ctx).initialize_project(root)
    return SearchService(ctx)


class ExcludedSearchPathDotfileTests(unittest.TestCase):
    def test_allowlisted_dotfiles_pass_only_outside_hidden_dirs(self):
        from blindspot.search.base import is_excluded_search_path

        self.assertFalse(is_excluded_search_path(".env"))
        self.assertFalse(is_excluded_search_path("sub/.env"))
        self.assertFalse(is_excluded_search_path(".gitignore"))
        self.assertFalse(is_excluded_search_path("sub/.dockerignore"))
        self.assertFalse(is_excluded_search_path(".editorconfig"))
        self.assertTrue(is_excluded_search_path(".hidden/.env"))
        self.assertTrue(is_excluded_search_path(".secret"))
        self.assertTrue(is_excluded_search_path(".hidden/h.py"))
        self.assertTrue(is_excluded_search_path(".blindspot/x.json"))


class SearchCodeDotfileTests(unittest.TestCase):
    def _fixture(self, root):
        _write(root, ".env", "MODE=prod\n")
        _write(root, "sub/.env", "MODE=sub\n")
        _write(root, "normal.py", "MODE = 'py'\n")
        _write(root, ".secret", "MODE=secret\n")
        _write(root, ".hidden/h.py", "MODE = 'hidden'\n")
        _write(root, ".hidden/.env", "MODE=hiddenenv\n")

    def test_search_code_finds_dotfile_outside_hidden_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._fixture(tmp)
            svc = _service(tmp)
            result = svc.search_code("MODE", file_pattern=".env")
            files = sorted(hit["file"] for hit in result["results"])
            self.assertEqual(files, [".env", "sub/.env"])

    def test_search_code_excludes_non_allowlisted_hidden_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._fixture(tmp)
            svc = _service(tmp)
            result = svc.search_code("MODE", max_results=100)
            files = sorted(hit["file"] for hit in result["results"])
            self.assertIn(".env", files)
            self.assertIn("sub/.env", files)
            self.assertIn("normal.py", files)
            self.assertNotIn(".secret", files)
            self.assertNotIn(".hidden/h.py", files)
            self.assertNotIn(".hidden/.env", files)


class RipgrepDotfileTests(unittest.TestCase):
    def test_direct_search_finds_allowlisted_dotfiles_only(self):
        if shutil.which("rg") is None:
            self.skipTest("rg unavailable")
        from blindspot.search.ripgrep import RipgrepStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, ".env", "MODE=prod\n")
            _write(tmp, "sub/.env", "MODE=sub\n")
            _write(tmp, ".gitignore", "ignored.py\n")
            _write(tmp, "ignored.py", "MODE=ignored\n")
            _write(tmp, "kept.py", "MODE=kept\n")
            _write(tmp, ".secret", "MODE=secret\n")
            _write(tmp, ".hidden/h.py", "MODE=hidden\n")
            _write(tmp, ".hidden/.env", "MODE=hiddenenv\n")
            results = RipgrepStrategy().search("MODE", tmp)
        self.assertIn(".env", results)
        self.assertIn("sub/.env", results)
        self.assertIn("kept.py", results)
        self.assertNotIn("ignored.py", results)
        self.assertNotIn(".secret", results)
        self.assertNotIn(".hidden/h.py", results)
        self.assertNotIn(".hidden/.env", results)


class GrepDotfileTests(unittest.TestCase):
    def test_direct_search_finds_dotfile_and_filters_others(self):
        if shutil.which("grep") is None:
            self.skipTest("grep unavailable")
        from blindspot.search.grep import GrepStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, ".env", "MODE=prod\n")
            _write(tmp, "sub/.env", "MODE=sub\n")
            _write(tmp, "normal.py", "MODE=py\n")
            _write(tmp, ".secret", "MODE=secret\n")
            _write(tmp, ".hidden/h.py", "MODE=hidden\n")
            results = GrepStrategy().search("MODE", tmp)
        self.assertIn(".env", results)
        self.assertIn("sub/.env", results)
        self.assertIn("normal.py", results)
        self.assertNotIn(".secret", results)
        self.assertNotIn(".hidden/h.py", results)


class BasicDotfileTests(unittest.TestCase):
    def test_direct_search_finds_dotfile_and_skips_hidden(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, ".env", "MODE=prod\n")
            _write(tmp, "sub/.env", "MODE=sub\n")
            _write(tmp, "normal.py", "MODE=py\n")
            _write(tmp, ".secret", "MODE=secret\n")
            _write(tmp, ".hidden/h.py", "MODE=hidden\n")
            results = BasicSearchStrategy().search("MODE", tmp)
        self.assertIn(".env", results)
        self.assertIn("sub/.env", results)
        self.assertIn("normal.py", results)
        self.assertNotIn(".secret", results)
        self.assertNotIn(".hidden/h.py", results)


class PathGlobParityTests(unittest.TestCase):
    def _fixture(self, root):
        _write(root, "sub/Makefile", "echo hi\n")
        _write(root, "Makefile", "echo hi\n")
        _write(root, "sub/a.txt", "echo hi\n")
        _write(root, "other.txt", "echo hi\n")

    def test_grep_path_glob_patterns(self):
        if shutil.which("grep") is None:
            self.skipTest("grep unavailable")
        from blindspot.search.grep import GrepStrategy

        with tempfile.TemporaryDirectory() as tmp:
            self._fixture(tmp)
            makefiles = GrepStrategy().search("echo hi", tmp, file_pattern="*/Makefile")
            sub_all = GrepStrategy().search("echo hi", tmp, file_pattern="sub/*")
        self.assertEqual(list(makefiles.keys()), ["sub/Makefile"])
        self.assertEqual(sorted(sub_all.keys()), ["sub/Makefile", "sub/a.txt"])

    def test_search_code_path_glob_pattern(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._fixture(tmp)
            svc = _service(tmp)
            result = svc.search_code("echo hi", file_pattern="*/Makefile")
        self.assertEqual(sorted(hit["file"] for hit in result["results"]), ["sub/Makefile"])

    def test_path_matches_glob_semantics(self):
        from blindspot.search.base import path_matches_glob

        self.assertTrue(path_matches_glob("sub/Makefile", "*/Makefile"))
        self.assertTrue(path_matches_glob("src/a.py", "src/*.py"))
        self.assertFalse(path_matches_glob("src/deep/a.py", "src/*.py"))
        self.assertTrue(path_matches_glob("a/b/c.py", "**/*.py"))
        self.assertTrue(path_matches_glob("a.py", "*.py"))
        self.assertTrue(path_matches_glob("src/a.py", "*.py"))


if __name__ == "__main__":
    unittest.main()
