import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"


class ContextConsistencyAuditTests(unittest.TestCase):
    """Regression coverage for the get_context audit findings."""

    def _service(self, fixture=FIXTURE, index_override=None):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        shutil.copytree(fixture, repo)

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
        if index_override is not None:
            base = ctx.request_context.lifespan_context.index_manager
            if base is None:
                from blindspot.indexing import get_index_manager
                base = get_index_manager()
            index_override._base = base
            ctx.request_context.lifespan_context.index_manager = index_override
        return ContextEngineService(ctx)

    def test_ambiguous_symbol_callers_are_scoped_to_canonical_owner(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", intent="before_edit",
            include_source=False,
        )
        self.assertTrue(result["symbol_context"].get("ambiguous"))
        callers = {
            item["file"] for item in result["symbol_context"].get("callers", [])
        }
        # User.save was selected; Order caller must not leak in.
        self.assertNotIn("app/order_service.py", callers)

    def test_related_file_reasons_always_appear_in_related_files(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="before_edit", include_source=False,
        )
        related = set(result["related_files"])
        reason_files = {item["file"] for item in result["related_file_reasons"]}
        self.assertTrue(reason_files.issubset(related), reason_files - related)

    def test_unresolved_symbol_overview_does_not_claim_low_risk(self):
        result = self._service().get_context(
            target="app/models.py", symbol="nope", intent="before_edit",
            include_source=False,
        )
        self.assertIn("unverified", result["overview"])
        self.assertNotIn("low across 0", result["overview"])

    def test_intent_symbol_with_found_symbol_gives_inspection_steps(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="symbol", include_source=False,
        )
        steps = " ".join(result["suggested_next_steps"])
        self.assertNotIn("Pass symbol=", steps)
        self.assertIn("Inspect direct_callers", steps)

    def test_intent_file_with_found_symbol_includes_symbol_impact(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="file", include_source=False,
        )
        self.assertIn("symbol_impact", result["impact_context"])
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("Inspect direct_callers", steps)

    def test_ambiguous_query_candidates_include_symbol_and_owner(self):
        result = self._service().get_context(
            query="save", intent="before_edit", include_source=False,
        )
        self.assertEqual(result["status"], "needs_target")
        candidates = result["query_candidates"]
        self.assertGreaterEqual(len(candidates), 2)
        owners = {c.get("owner") for c in candidates}
        self.assertEqual(owners, {"User", "Order"})
        for c in candidates:
            self.assertEqual(c.get("symbol"), "save")

    def test_semantic_related_suppressed_when_symbol_not_found(self):
        class _FakeIndex:
            _base = None

            def __getattr__(self, name):
                return getattr(self._base, name)

            def search_symbols(self, _query, limit=20):
                return [{
                    "symbol_id": "s1", "file": "app/other.py",
                    "short_name": "other_helper", "score": 9.0,
                }]

            def find_cochanged_files(self, _target, limit=8):
                return []

        svc = self._service(index_override=_FakeIndex())
        result = svc.get_context(
            target="app/models.py", symbol="nope", intent="before_edit",
            include_source=False,
        )
        roles = {r.get("role") for r in result["related_file_reasons"]}
        self.assertNotIn("semantic_related", roles)

    def test_semantic_related_skips_low_score_and_generic_hook(self):
        class _FakeIndex:
            _base = None

            def __getattr__(self, name):
                return getattr(self._base, name)

            def search_symbols(self, _query, limit=20):
                return [
                    {"symbol_id": "weak", "file": "app/weak.py",
                     "short_name": "WeakHelper", "score": 0.5},
                    {"symbol_id": "hook", "file": "app/hook.py",
                     "short_name": "__construct", "score": 20.0},
                    {"symbol_id": "good", "file": "app/good.py",
                     "short_name": "PaymentRelated", "score": 9.0},
                ]

            def find_cochanged_files(self, _target, limit=8):
                return []

        svc = self._service(index_override=_FakeIndex())
        result = svc.get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="before_edit", include_source=False,
        )
        semantic = {
            r["file"] for r in result["related_file_reasons"]
            if r.get("role") == "semantic_related"
        }
        self.assertNotIn("app/weak.py", semantic)
        self.assertNotIn("app/hook.py", semantic)


if __name__ == "__main__":
    unittest.main()
