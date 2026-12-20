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


class SearchInputValidationTests(unittest.TestCase):
    """search_code must validate option types before invoking backends."""

    def _service(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.search_service import SearchService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "a.py"), "w", encoding="utf-8") as handle:
            handle.write("def save():\n    return 1\n")
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        return SearchService(ctx)

    def test_rejects_invalid_option_types(self):
        svc = self._service()
        invalid = [
            {"context_lines": -1},
            {"context_lines": "x"},
            {"context_lines": True},
            {"case_sensitive": "yes"},
            {"fuzzy": 1},
            {"regex": "yes"},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    svc.search_code("save", **overrides)

    def test_accepts_valid_options(self):
        svc = self._service()
        result = svc.search_code("save", case_sensitive=False, fuzzy=True, regex=False, context_lines=1)
        self.assertEqual(result["pagination"]["total_matches"], 1)

    def test_whitespace_only_pattern_is_rejected(self):
        svc = self._service()
        for pattern in ("   ", "\t", "\n"):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ValueError):
                    svc.search_code(pattern)
        # A whitespace-containing regex is still a valid regex query.
        regex_result = svc.search_code("def\\s+save", regex=True)
        self.assertEqual(regex_result["pagination"]["total_matches"], 1)

    def test_non_string_pattern_is_rejected_cleanly(self):
        svc = self._service()
        for bad in (5, None, ["save"]):
            with self.subTest(pattern=bad):
                with self.assertRaises(ValueError):
                    svc.search_code(bad)


if __name__ == "__main__":
    unittest.main()
