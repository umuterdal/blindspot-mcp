import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "evals" / "fixtures" / "python_ambiguous_method"
)


class _FakeCtx:
    class _L:
        def __init__(self, base):
            self.base_path = base
            self.settings = None
            self.file_count = 0
            self.index_manager = None

    class _R:
        def __init__(self, base):
            self.lifespan_context = _FakeCtx._L(base)

    class _C:
        def __init__(self, base):
            self.request_context = _FakeCtx._R(base)

    @classmethod
    def make(cls, base):
        return cls._C(base)


class ClassTargetCallerTests(unittest.TestCase):
    """A class-level query must include instantiation (constructor) callers."""

    def test_class_lookup_resolves_constructor_edges(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            shutil.copytree(FIXTURE, repo)
            mgr = SQLiteIndexManager()
            mgr.set_project_path(repo)
            mgr.build_index(repo)

            user_callers = {
                row["caller_short_name"]
                for row in mgr.find_callers("User", "app/models.py")
            }
            order_callers = {
                row["caller_short_name"]
                for row in mgr.find_callers("Order", "app/models.py")
            }

        self.assertEqual(user_callers, {"register_user"})
        self.assertEqual(order_callers, {"place_order"})

    def test_context_for_class_reports_constructor_callers(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            shutil.copytree(FIXTURE, repo)
            ctx = _FakeCtx.make(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            result = ContextEngineService(ctx).get_context(
                target="app/models.py",
                intent="before_edit",
                symbol="User",
                include_source=False,
            )

        direct = {item["file"] for item in result.get("direct_callers", [])}
        self.assertEqual(direct, {"app/user_service.py"})

    def test_dataclass_without_init_still_reports_instantiation_callers(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "proj")
            os.makedirs(os.path.join(repo, "app"))
            with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(repo, "app", "models.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from dataclasses import dataclass\n\n"
                    "@dataclass\nclass User:\n    name: str\n"
                )
            with open(os.path.join(repo, "app", "svc.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from app.models import User\n\n"
                    "def make():\n    return User('a')\n"
                )
            ctx = _FakeCtx.make(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            result = ContextEngineService(ctx).get_context(
                target="app/models.py", symbol="User", intent="impact",
            )
        direct = {item["file"] for item in result.get("direct_callers", [])}
        self.assertEqual(direct, {"app/svc.py"})


class SymbolScopedImpactTests(unittest.TestCase):
    """File-level impact entries for sibling symbols must not leak."""

    def test_symbol_query_related_files_excludes_sibling_class(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            shutil.copytree(FIXTURE, repo)
            ctx = _FakeCtx.make(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            result = ContextEngineService(ctx).get_context(
                target="app/models.py",
                intent="before_edit",
                symbol="User",
                include_source=False,
            )

        related = set(result.get("related_files", []))
        self.assertNotIn("app/order_service.py", related)
        self.assertIn("app/user_service.py", related)
        top_symbols = {
            item.get("symbol")
            for item in result["impact_context"]
            .get("file_impact", {})
            .get("top_symbols", [])
        }
        self.assertNotIn("Order.save", top_symbols)
        self.assertNotIn("Order.__init__", top_symbols)

    def test_owner_scoped_method_query_excludes_sibling_class(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            shutil.copytree(FIXTURE, repo)
            ctx = _FakeCtx.make(repo)
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            result = ContextEngineService(ctx).get_context(
                target="app/models.py",
                intent="before_edit",
                symbol="save",
                owner="User",
                include_source=False,
            )

        self.assertNotIn("app/order_service.py", set(result.get("related_files", [])))

    def test_impact_filter_matches_short_owner_and_prefix_safety(self):
        from blindspot.services.context_engine_service import ContextEngineService

        match = ContextEngineService._impact_entry_matches_symbol
        self.assertTrue(match("User.save", "save", "User"))
        self.assertTrue(match("Shop.Services.User.save", "save", "User"))
        self.assertFalse(match("Order.save", "save", "User"))
        self.assertTrue(match("User.__init__", "User", None))
        self.assertFalse(match("UserService.__init__", "User", None))
        self.assertTrue(match("User.validate", "validate", None))


if __name__ == "__main__":
    unittest.main()
