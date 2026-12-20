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


def _write(root, rel, content):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(content)


class ConfigAndExtensionlessFilesTests(unittest.TestCase):
    """Agents need find_files/search on Makefile, Dockerfile, pyproject.toml etc."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, "Makefile", "all:\n\techo hi\n")
        _write(tmp.name, "Dockerfile", "FROM python:3.12\n")
        _write(tmp.name, "pyproject.toml", "[project]\nname = 'demo'\n")
        _write(tmp.name, "requirements.txt", "mcp>=1.2\n")
        _write(tmp.name, "settings.ini", "[server]\nport = 8080\n")
        _write(tmp.name, "deploy.conf", "workers = 4\n")
        _write(tmp.name, ".env", "MODE=dev\n")
        _write(tmp.name, "random.unknown", "x\n")
        _write(tmp.name, "src/a.py", "x = 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return tmp.name, ctx

    def test_find_files_locates_extensionless_and_config_files(self):
        from blindspot.services.file_discovery_service import FileDiscoveryService

        _root, ctx = self._setup()
        svc = FileDiscoveryService(ctx)
        self.assertEqual(svc.find_files("Makefile"), ["Makefile"])
        self.assertEqual(svc.find_files("Dockerfile"), ["Dockerfile"])
        self.assertEqual(svc.find_files("*.toml"), ["pyproject.toml"])
        self.assertEqual(svc.find_files("*.txt"), ["requirements.txt"])
        self.assertEqual(svc.find_files("*.ini"), ["settings.ini"])
        self.assertEqual(svc.find_files("*.conf"), ["deploy.conf"])
        self.assertNotIn("random.unknown", svc.find_files("*"))

    def test_index_includes_config_files_and_skips_unknown_extension(self):
        from blindspot.indexing import get_index_manager

        _root, _ctx = self._setup()
        indexed = set(get_index_manager().list_indexed_files())
        self.assertIn("Makefile", indexed)
        self.assertIn("Dockerfile", indexed)
        self.assertIn("pyproject.toml", indexed)
        self.assertIn("requirements.txt", indexed)
        self.assertNotIn("random.unknown", indexed)

    def test_config_file_summary_uses_config_language(self):
        from blindspot.indexing import get_index_manager

        _root, _ctx = self._setup()
        summary = get_index_manager().get_file_summary("pyproject.toml")
        self.assertEqual(summary["language"], "config")
        self.assertEqual(summary["line_count"], 2)

    def test_extensionless_config_files_get_config_language(self):
        from blindspot.indexing import get_index_manager

        _root, _ctx = self._setup()
        manager = get_index_manager()
        for name in ("Makefile", "Dockerfile", ".env"):
            summary = manager.get_file_summary(name)
            self.assertIsNotNone(summary, name)
            self.assertEqual(summary["language"], "config", name)

    def test_symbol_lookup_on_extensionless_config_file_redirects(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        _root, ctx = self._setup()
        body = CodeIntelligenceService(ctx).get_symbol_body(
            "Makefile", "all", compact=True,
        )
        self.assertEqual(body["status"], "error")
        self.assertTrue(body["symbol_lookup_unavailable"])
        self.assertEqual(body["language"], "config")
        self.assertIn("No code symbols", body["message"])

    def test_get_context_file_context_includes_language(self):
        from blindspot.services.context_engine_service import ContextEngineService

        _root, ctx = self._setup()
        result = ContextEngineService(ctx).get_context(
            target="Makefile", intent="file", include_source=False,
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["file_context"]["language"], "config")
        self.assertEqual(result["file_context"]["line_count"], 2)

    def test_file_filter_allow_lists_by_extension_and_basename(self):
        from pathlib import Path
        from blindspot.utils.file_filter import FileFilter

        ff = FileFilter()
        for name in (
            "Makefile", "Dockerfile", "pyproject.toml", "requirements.txt",
            "settings.ini", "deploy.conf", ".env", ".gitignore",
        ):
            self.assertTrue(ff.is_supported_file_type(Path(name)), name)
        for name in ("random.unknown", ".hidden", "notes.bak", "a.tmp"):
            self.assertFalse(ff.is_supported_file_type(Path(name)), name)

    def test_search_code_finds_text_in_extensionless_file(self):
        from blindspot.services.search_service import SearchService

        _root, ctx = self._setup()
        result = SearchService(ctx).search_code("FROM python")
        files = [hit["file"] for hit in result.get("results", [])]
        self.assertIn("Dockerfile", files)

    def test_edit_region_symbol_on_config_file_redirects(self):
        from blindspot.services.file_edit_service import FileEditService

        _root, ctx = self._setup()
        result = FileEditService(ctx).get_edit_region("Makefile", symbol="all")
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["symbol_lookup_unavailable"])
        self.assertEqual(result["language"], "config")
        self.assertIn("start_line/end_line", result["message"])

    def test_allowlisted_dotfiles_are_indexed_and_others_stay_excluded(self):
        from blindspot.indexing import get_index_manager
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, ".dockerignore", "node_modules\n")
        _write(tmp.name, ".editorconfig", "root = true\n")
        _write(tmp.name, ".gitignore", "*.log\n")
        _write(tmp.name, ".env", "A=1\n")
        _write(tmp.name, ".secret", "NOPE\n")
        _write(tmp.name, "src.py", "x = 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        manager = get_index_manager()
        indexed = set(manager.list_indexed_files())
        for name in (".dockerignore", ".editorconfig", ".gitignore", ".env"):
            self.assertIn(name, indexed)
            self.assertEqual(manager.get_file_summary(name)["language"], "config")
        self.assertNotIn(".secret", indexed)

    def test_gemfile_and_rakefile_use_ruby_strategy_and_extract_symbols(self):
        from blindspot.indexing import get_index_manager
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, "Rakefile", "task :default do\n  puts 1\nend\n\ndef helper\n  1\nend\n")
        _write(tmp.name, "Gemfile", "source 'https://rubygems.org'\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        summary = get_index_manager().get_file_summary("Rakefile")
        self.assertEqual(summary["language"], "ruby")
        self.assertEqual([f["name"] for f in summary["functions"]], ["helper"])

    def test_project_snapshot_counts_indexed_config_files(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        _root, ctx = self._setup()
        snapshot = GenericIntelligenceService(ctx).get_project_snapshot()
        metrics = snapshot["metrics"]
        self.assertGreaterEqual(metrics["total_files"], 8)
        self.assertIn("(none)", metrics["by_extension"])
        self.assertIn(".toml", metrics["by_extension"])


if __name__ == "__main__":
    unittest.main()
