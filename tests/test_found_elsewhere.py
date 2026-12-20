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


class FoundElsewhereSuggestionTests(unittest.TestCase):
    """A symbol missing from the target file must point at its real file."""

    def _service(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "app.py"), "w", encoding="utf-8") as f:
            f.write("from helpers import helper\ndef main():\n    helper()\n")
        with open(os.path.join(tmp.name, "helpers.py"), "w", encoding="utf-8") as f:
            f.write(
                "def helper():\n    return 1\n"
                "class Svc:\n    def helper(self): return 2\n"
                "class Other:\n    def helper(self): return 3\n"
            )
        with open(os.path.join(tmp.name, "other.py"), "w", encoding="utf-8") as f:
            f.write("class Svc2:\n    def helper(self): return 4\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return ContextEngineService(ctx)

    def test_missing_symbol_lists_other_defining_files(self):
        result = self._service().get_context(
            target="app.py", symbol="helper", intent="before_edit",
            include_source=False,
        )
        sc = result["symbol_context"]
        self.assertFalse(sc["found"])
        elsewhere = sc["found_elsewhere"]
        files = {item["file"] for item in elsewhere}
        self.assertEqual(files, {"helpers.py", "other.py"})
        # The exact top-level function is ranked first (no qualification).
        self.assertEqual(elsewhere[0]["short_name"], "helper")
        self.assertEqual(elsewhere[0]["file"], "helpers.py")
        self.assertEqual(elsewhere[0]["line"], 1)
        self.assertEqual(elsewhere[0]["type"], "function")

    def test_suggested_next_step_names_target_and_symbol(self):
        result = self._service().get_context(
            target="app.py", symbol="helper", intent="before_edit",
            include_source=False,
        )
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("defined in another file", steps)
        self.assertIn("helpers.py", steps)
        self.assertIn("symbol='helper'", steps)
        # Several definitions: the hint must mention every candidate rather
        # than steering the agent to the first match only.
        self.assertIn("4 matches", steps)
        self.assertIn("other.py", steps)

    def test_owner_scopes_elsewhere_suggestions(self):
        result = self._service().get_context(
            target="app.py", symbol="helper", owner="Other",
            intent="before_edit", include_source=False,
        )
        elsewhere = result["symbol_context"]["found_elsewhere"]
        self.assertEqual({item["file"] for item in elsewhere}, {"helpers.py"})
        matching = [item for item in elsewhere if item["short_name"] == "Other.helper"]
        self.assertTrue(matching)
        steps = " ".join(result["suggested_next_steps"])
        self.assertIn("owner='Other'", steps)

    def test_no_elsewhere_entries_when_symbol_exists_nowhere(self):
        result = self._service().get_context(
            target="app.py", symbol="does_not_exist", intent="before_edit",
            include_source=False,
        )
        self.assertNotIn("found_elsewhere", result["symbol_context"])
        self.assertNotIn("defined in another file", " ".join(result["suggested_next_steps"]))

    def test_no_suggestion_for_symbol_defined_in_target(self):
        result = self._service().get_context(
            target="app.py", symbol="main", intent="before_edit",
            include_source=False,
        )
        self.assertTrue(result["symbol_context"]["found"])
        self.assertNotIn("found_elsewhere", result["symbol_context"])

    def test_get_edit_region_reports_found_elsewhere(self):
        from blindspot.services.file_edit_service import FileEditService

        svc = self._service()
        region = FileEditService(svc.ctx).get_edit_region(
            "app.py", symbol="helper", context_lines=0,
        )
        self.assertEqual(region["status"], "error")
        files = {item["file"] for item in region["found_elsewhere"]}
        self.assertEqual(files, {"helpers.py", "other.py"})

    def test_get_symbol_body_reports_found_elsewhere(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        svc = self._service()
        body = CodeIntelligenceService(svc.ctx).get_symbol_body(
            "app.py", "helper", compact=True,
        )
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["found_elsewhere"][0]["file"], "helpers.py")

    def test_found_elsewhere_absent_for_unknown_symbol_in_tools(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        svc = self._service()
        body = CodeIntelligenceService(svc.ctx).get_symbol_body(
            "app.py", "does_not_exist", compact=True,
        )
        region = FileEditService(svc.ctx).get_edit_region(
            "app.py", symbol="does_not_exist", context_lines=0,
        )
        self.assertNotIn("found_elsewhere", body)
        self.assertNotIn("found_elsewhere", region)

    def test_found_elsewhere_preserved_in_compact_envelope(self):
        from blindspot.server import _compact_response

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        elsewhere = [
            {"file": "helpers.py", "line": 1, "short_name": "helper"},
            {"file": "other.py", "line": 2, "short_name": "Other.helper"},
        ]
        for tool, payload in (
            (
                "get_context",
                {
                    "status": "success",
                    "symbol_context": {
                        "found": False,
                        "symbol": "helper",
                        "found_elsewhere": elsewhere,
                    },
                    "padding": "x" * 4000,
                },
            ),
            (
                "get_symbol_body",
                {
                    "status": "error",
                    "message": "Symbol 'helper' not found in file",
                    "found_elsewhere": elsewhere,
                    "padding": "x" * 4000,
                },
            ),
            (
                "get_edit_region",
                {
                    "status": "error",
                    "message": "Symbol 'helper' not found in app.py",
                    "found_elsewhere": elsewhere,
                    "padding": "x" * 4000,
                },
            ),
        ):
            with self.subTest(tool=tool):
                compact = _compact_response(tool, payload, _Ctx._C(tmp.name))
                self.assertIn("detail_file", compact)
                if tool == "get_context":
                    self.assertEqual(
                        compact["symbol_context"]["found_elsewhere"], elsewhere
                    )
                else:
                    self.assertEqual(compact["found_elsewhere"], elsewhere)


if __name__ == "__main__":
    unittest.main()
