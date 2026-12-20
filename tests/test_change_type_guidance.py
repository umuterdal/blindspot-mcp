import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"


class _L:
    def __init__(self):
        self.base_path = ""
        self.settings = None
        self.file_count = 0
        self.index_manager = None


class _R:
    def __init__(self):
        self.lifespan_context = _L()


class _C:
    def __init__(self):
        self.request_context = _R()


class ChangeTypeGuidanceTests(unittest.TestCase):
    """change_type must shape edit_plan and hints, not just risk score."""

    def _context(self, change_type):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "proj")
            shutil.copytree(FIXTURE, repo)
            ctx = _C()
            ProjectManagementService(ctx).initialize_project(repo)
            IndexManagementService(ctx).rebuild_deep_index()
            return ContextEngineService(ctx).get_context(
                target="app/models.py",
                symbol="save",
                owner="User",
                intent="before_edit",
                change_type=change_type,
                include_source=False,
            )

    def test_rename_hints_do_not_tell_agent_to_keep_name(self):
        result = self._context("rename")
        hints = " ".join(result.get("safe_edit_hints", []))
        self.assertNotIn("Keep the symbol name", hints)
        self.assertIn("new name", hints)
        self.assertIn("string-based references", hints)
        steps = " ".join(result["edit_plan"]["steps"])
        self.assertIn("Rename 'User.save'", steps)

    def test_delete_plan_removes_symbol_and_callers(self):
        result = self._context("delete")
        hints = " ".join(result.get("safe_edit_hints", []))
        self.assertNotIn("Keep the symbol name", hints)
        steps = " ".join(result["edit_plan"]["steps"])
        self.assertIn("Remove 'User.save'", steps)
        self.assertIn("deleted symbol", steps)

    def test_signature_change_plan_updates_callers(self):
        result = self._context("signature_change")
        hints = " ".join(result.get("safe_edit_hints", []))
        self.assertNotIn("Keep the symbol name and call signature stable", hints)
        self.assertIn("old signature", hints)
        self.assertEqual(result["edit_plan"]["coordination_level"], "high")

    def test_modify_keeps_stability_hint(self):
        result = self._context("modify")
        hints = " ".join(result.get("safe_edit_hints", []))
        self.assertIn("Keep the symbol name and call signature stable", hints)
        self.assertTrue(result["edit_plan"]["steps"][0].startswith("Edit app/models.py first."))

    def test_contract_change_hints(self):
        result = self._context("contract_change")
        hints = " ".join(result.get("safe_edit_hints", []))
        self.assertIn("Update all direct callers and overrides", hints)


if __name__ == "__main__":
    unittest.main()
