import os
import tempfile
import unittest
from pathlib import Path


class OwnerScopeAndDeclarationLineTests(unittest.TestCase):
    """Owner-scoped lookups must not leak a same-named method elsewhere."""

    def _setup_repo(self, tmp: str) -> None:
        import shutil

        src = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"
        dest = Path(tmp) / "repo"
        shutil.copytree(src, dest)
        self._repo = str(dest)

    def _ctx(self, tmp: str):
        class _L:
            def __init__(self):
                self.base_path = tmp
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        return _C()

    def test_owner_query_does_not_leak_other_class_callers(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            self._setup_repo(tmp)
            ctx = self._ctx(self._repo)
            ProjectManagementService(ctx).initialize_project(self._repo)
            IndexManagementService(ctx).rebuild_deep_index()
            result = ContextEngineService(ctx).get_context(
                target="app/models.py", intent="before_edit",
                symbol="save", owner="User", include_source=False,
            )

        direct = {item["file"].split("/")[-1] for item in result.get("direct_callers", [])}
        self.assertEqual(direct, {"user_service.py"})
        related = {item.split("/")[-1] for item in result.get("related_files", [])}
        self.assertNotIn("order_service.py", related)
        symbol_callers = {
            (item.get("file") or "").split("/")[-1]
            for item in (result.get("symbol_context") or {}).get("callers", [])
        }
        self.assertNotIn("order_service.py", symbol_callers)
        rel_files = {
            (ref.get("file") or "").split("/")[-1]
            for ref in result.get("relationship_context", {}).get("references", {}).get("files", [])
        }
        self.assertNotIn("order_service.py", rel_files)

    def test_unknown_owner_does_not_fall_back_to_suffix_match(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        with tempfile.TemporaryDirectory() as tmp:
            self._setup_repo(tmp)
            body = CodeIntelligenceService(self._ctx(self._repo)).get_symbol_body(
                "app/models.py", "save", compact=True, owner="Nope",
            )
        self.assertEqual(body["status"], "error")


class ScanDeclarationLineTests(unittest.TestCase):
    """Scan fallback must not treat `__construct` declarations as caller edges."""

    def test_other_class_constructor_declaration_is_not_a_reference(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager
        from blindspot.adapters.project_structure import get_project_structure
        from blindspot.adapters.symbol_resolver import SymbolResolver

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: php\n")
            os.makedirs(os.path.join(tmp, "app"), exist_ok=True)
            with open(os.path.join(tmp, "app", "A.php"), "w", encoding="utf-8") as f:
                f.write(
                    "<?php\n"
                    "class A {\n"
                    "    public function __construct() {}\n"
                    "    public function run() { return 1; }\n"
                    "}\n"
                )
            with open(os.path.join(tmp, "app", "B.php"), "w", encoding="utf-8") as f:
                f.write(
                    "<?php\n"
                    "class B {\n"
                    "    public function __construct() {}\n"
                    "}\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            mgr.build_index(force_rebuild=True)
            resolver = SymbolResolver(tmp, get_project_structure(tmp), index_manager=mgr)
            refs = resolver.find_references(
                "__construct",
                definition_file="app/A.php",
                owner="A",
            )
        files = {item["file"] for item in refs.get("references", [])}
        self.assertNotIn("app/B.php", files)


if __name__ == "__main__":
    unittest.main()
