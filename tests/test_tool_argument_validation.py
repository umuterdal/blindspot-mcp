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


class ToolArgumentValidationTests(unittest.TestCase):
    """Non-string symbol/owner and boolean line arguments cannot crash tools."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = os.path.join(tmp.name, "src")
        os.makedirs(src)
        with open(os.path.join(src, "m.py"), "w", encoding="utf-8") as f:
            f.write("def f(x):\n    return x\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx

    def test_symbol_body_rejects_non_string_owner_and_symbol(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        svc = CodeIntelligenceService(self._setup())
        for kwargs in (
            {"owner": 5},
            {"owner": ["User"]},
            {"symbol_name": 5},
            {"symbol_name": None},
            {"symbol_name": ["f"]},
        ):
            with self.subTest(kwargs=kwargs):
                symbol = kwargs.pop("symbol_name", "f")
                result = svc.get_symbol_body("src/m.py", symbol, **kwargs)
                self.assertEqual(result["status"], "error")
                self.assertIn("must be a string", result["message"])

    def test_edit_region_rejects_boolean_and_non_string_arguments(self):
        from blindspot.services.file_edit_service import FileEditService

        svc = FileEditService(self._setup())
        cases = (
            {"start_line": True, "end_line": 2},
            {"start_line": 1, "end_line": False},
            {"start_line": 1, "end_line": 2, "context_lines": True},
            {"symbol": "f", "owner": 5},
            {"symbol": 5},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                result = svc.get_edit_region("src/m.py", **kwargs)
                self.assertEqual(result["status"], "error")

    def test_edit_region_accepts_numeric_strings_and_negative_context_warns(self):
        from blindspot.services.file_edit_service import FileEditService

        svc = FileEditService(self._setup())
        numeric = svc.get_edit_region("src/m.py", start_line="1", end_line="2")
        self.assertEqual(numeric["status"], "success")
        self.assertEqual((numeric["region_start"], numeric["region_end"]), (1, 2))
        negative = svc.get_edit_region(
            "src/m.py", start_line=1, end_line=2, context_lines=-1,
        )
        self.assertEqual(negative["status"], "success")
        self.assertTrue(any("Negative context_lines" in w for w in negative.get("warnings", [])))

    def test_valid_symbol_body_unchanged(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService

        svc = CodeIntelligenceService(self._setup())
        body = svc.get_symbol_body("src/m.py", "f", compact=True)
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["canonical_name"], "f")


if __name__ == "__main__":
    unittest.main()
