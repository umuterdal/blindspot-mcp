import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"


class NextStepsForUnresolvedSymbolTests(unittest.TestCase):
    """suggested_next_steps must reflect whether the symbol actually resolved."""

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

    def test_missing_symbol_does_not_suggest_inspecting_callers(self):
        result = self._service().get_context(
            target="app/models.py", symbol="nope", intent="before_edit",
            include_source=False,
        )
        self.assertFalse(result["symbol_context"]["found"])
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("not found", steps)
        self.assertNotIn("Inspect direct_callers", steps)

    def test_wrong_owner_does_not_suggest_inspecting_callers(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", owner="Nope",
            intent="before_edit", include_source=False,
        )
        self.assertFalse(result["symbol_context"]["found"])
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("not found", steps)
        self.assertNotIn("Inspect direct_callers", steps)

    def test_ambiguous_symbol_suggests_owner(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", intent="before_edit",
            include_source=False,
        )
        self.assertTrue(result["symbol_context"].get("ambiguous"))
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("owner=", steps)

    def test_resolved_symbol_keeps_caller_steps(self):
        result = self._service().get_context(
            target="app/models.py", symbol="save", owner="User",
            intent="before_edit", include_source=False,
        )
        self.assertTrue(result["symbol_context"]["found"])
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("Inspect direct_callers", steps)

    def test_unresolved_symbol_never_reports_localized_low_risk(self):
        svc = self._service()
        nope = svc.get_context(
            target="app/models.py", symbol="nope", intent="before_edit",
            include_source=False,
        )
        wrong_owner = svc.get_context(
            target="app/models.py", symbol="save", owner="Nope",
            intent="before_edit", include_source=False,
        )
        for result in (nope, wrong_owner):
            joined = " ".join(result.get("risk_reasons", []))
            self.assertNotIn("localized", joined)
            self.assertIn("could not be resolved", joined)
            self.assertIsNone(result["target"]["canonical_symbol"])
            self.assertIsNone(result["edit_plan"].get("primary_symbol"))
        self.assertIn("owner 'Nope'", " ".join(wrong_owner["risk_reasons"]))


if __name__ == "__main__":
    unittest.main()
