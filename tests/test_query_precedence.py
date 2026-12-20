import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"


class QueryPrecedenceTests(unittest.TestCase):
    """Explicit symbol/owner must win over inference from query."""

    def _service(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        shutil.copytree(FIXTURE, repo)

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
        IndexManagementService(ctx).rebuild_deep_index()
        return ContextEngineService(ctx)

    def test_explicit_symbol_overrides_query_inference(self):
        svc = self._service()
        result = svc.get_context(
            query="User save", symbol="Order.save",
            intent="before_edit", include_source=False,
        )
        self.assertEqual(result["target"]["symbol"], "Order.save")
        self.assertEqual(
            [d["file"] for d in result.get("direct_callers", [])],
            ["app/order_service.py"],
        )
        self.assertIsNone(result["query_resolution"].get("owner"))
        self.assertEqual(result["query_resolution"].get("overridden_symbol"), "save")

    def test_explicit_owner_overrides_query_owner(self):
        svc = self._service()
        result = svc.get_context(
            query="User save", owner="Order",
            intent="before_edit", include_source=False,
        )
        self.assertEqual(
            [d["file"] for d in result.get("direct_callers", [])],
            ["app/order_service.py"],
        )
        self.assertEqual(result["query_resolution"].get("overridden_owner"), "User")
        # Override metadata must not keep pointing at the inferred candidate.
        self.assertIsNone(result["query_resolution"].get("match_symbol_id"))
        self.assertEqual(
            result["query_resolution"].get("inferred_match_symbol_id"),
            "app/models.py::User.save",
        )
        self.assertIn("owner", result["query_resolution"].get("selection_reason", "").lower())

    def test_query_with_same_file_target_infers_symbol_in_scope(self):
        svc = self._service()
        result = svc.get_context(
            target="app/models.py", query="User save",
            intent="before_edit", include_source=False,
        )
        self.assertEqual(result["target"]["symbol"], "save")
        self.assertEqual(result["target"]["owner"], "User")
        self.assertEqual(result["query_resolution"].get("scope"), "within_target")
        self.assertEqual(
            [d["file"] for d in result.get("direct_callers", [])],
            ["app/user_service.py"],
        )

    def test_query_with_other_file_target_is_not_applied(self):
        svc = self._service()
        result = svc.get_context(
            target="app/user_service.py", query="User save",
            intent="before_edit", include_source=False,
        )
        self.assertIsNone(result["target"]["symbol"])
        self.assertIsNone(result.get("query_resolution"))
        self.assertFalse(result.get("symbol_context", {}).get("found", False))

    def test_symbol_and_owner_whitespace_and_dots_are_trimmed(self):
        from blindspot.services.context_engine_service import ContextEngineService

        svc = self._service()
        for sym, owner in ((" save ", " User "), (".save", None), ("save.", None), (" User.save ", " User ")):
            result = svc.get_context(
                target="app/models.py", symbol=sym, owner=owner,
                intent="before_edit", include_source=False,
            )
            self.assertTrue(result["symbol_context"]["found"], (sym, owner))
            self.assertIn(
                "app/user_service.py",
                [d["file"] for d in result.get("direct_callers", [])],
                (sym, owner),
            )

    def test_truncated_source_excerpt_is_flagged(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            body = "def big():\n" + "".join(
                f"    x{i} = {i}\n" for i in range(300)
            ) + "    return x0\n"
            with open(os.path.join(repo, "big.py"), "w", encoding="utf-8") as f:
                f.write(body)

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
            IndexManagementService(ctx).rebuild_deep_index()
            result = ContextEngineService(ctx).get_context(
                target="big.py", symbol="big", intent="before_edit",
            )
        sc = result["symbol_context"]
        self.assertEqual(len(sc["source_excerpt"].splitlines()), 150)
        self.assertTrue(sc.get("source_excerpt_truncated"))
        self.assertEqual(sc.get("source_excerpt_lines"), 150)
        self.assertIn("get_edit_region", sc.get("truncation_note", ""))

    def test_query_only_still_infers(self):
        svc = self._service()
        result = svc.get_context(
            query="User save", intent="before_edit", include_source=False,
        )
        self.assertEqual(result["target"]["symbol"], "save")
        self.assertEqual(
            [d["file"] for d in result.get("direct_callers", [])],
            ["app/user_service.py"],
        )


if __name__ == "__main__":
    unittest.main()
