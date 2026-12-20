import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch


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


def _service(root):
    from blindspot.services.project_management_service import ProjectManagementService
    from blindspot.services.search_service import SearchService

    ctx = _Ctx._C(root)
    ProjectManagementService(ctx).initialize_project(root)
    return SearchService(ctx)


class MultilineRequirementDetectionTests(unittest.TestCase):
    def test_literal_and_regex_newline_detection(self):
        from blindspot.search.base import pattern_requires_multiline

        self.assertTrue(pattern_requires_multiline("a\nb"))
        self.assertTrue(pattern_requires_multiline("a\r\nb"))
        self.assertTrue(pattern_requires_multiline(r"def save\(\):\n    return", regex=True))
        self.assertTrue(pattern_requires_multiline(r"a\r\nb", regex=True))
        # Literal backslash-n in a non-regex (fixed-string) search is two chars.
        self.assertFalse(pattern_requires_multiline(r"\n", regex=False))
        # Escaped backslash followed by n is not a newline escape.
        self.assertFalse(pattern_requires_multiline(r"\\n", regex=True))
        self.assertFalse(pattern_requires_multiline("return x", regex=False))
        self.assertFalse(pattern_requires_multiline(r"return\s+x", regex=True))


class BasicMultilineStrategyTests(unittest.TestCase):
    def test_literal_multiline_reports_single_match_at_start_line(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "a.py", "def save():\n    return x\n\ndef save():\n    return y\n")
            results = BasicSearchStrategy().search("def save():\n    return x", tmp)
        matches = [r for r in results["a.py"] if r[2] == "match"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][0], 1)
        self.assertIn("\n", matches[0][1])

    def test_partial_multiline_does_not_match(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "a.py", "def save():\n    return y\n")
            results = BasicSearchStrategy().search("def save():\n    return x", tmp)
        self.assertEqual(results, {})

    def test_multiline_regex_escape_matches(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "a.py", "def save():\n    return x\n")
            results = BasicSearchStrategy().search(
                r"def save\(\):\n    return x", tmp, regex=True
            )
        matches = [r for r in results["a.py"] if r[2] == "match"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][0], 1)
        self.assertEqual(matches[0][1], "def save():\n    return x")

    def test_multiline_context_surrounds_whole_match_span(self):
        from blindspot.services.search_service import SearchService

        svc = SearchService.__new__(SearchService)
        collected, pagination = svc._paginate_results(
            {"a.py": [
                (1, "top = 1", "context"),
                (2, "def save():\n    return x", "match"),
                (4, "    y = 2", "context"),
                (5, "bottom = 3", "context"),
            ]},
            0,
            10,
            context_lines=1,
        )
        self.assertEqual(pagination["total_matches"], 1)
        hit = collected[0]
        self.assertEqual(hit["line"], 2)
        self.assertIn("\n", hit["text"])
        self.assertEqual(hit["context"], [{"line": 1, "text": "top = 1"}, {"line": 4, "text": "    y = 2"}])

    def test_multiline_search_with_context_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                tmp,
                "a.py",
                "top = 1\ndef save():\n    return x\n    y = 2\nbottom = 3\n",
            )
            svc = _service(tmp)
            result = svc.search_code("def save():\n    return x", context_lines=1)
        self.assertEqual(result["pagination"]["total_matches"], 1)
        hit = result["results"][0]
        self.assertEqual(hit["line"], 2)
        self.assertIn("\n", hit["text"])
        ctx_lines = sorted(c["line"] for c in hit["context"])
        # Line 1 and 4 are adjacent to the 2-line match; line 3 is inside it.
        self.assertEqual(ctx_lines, [1, 4])


class BackendMultilineContractTests(unittest.TestCase):
    """Line-oriented backends reject multiline patterns so SearchService falls back."""

    def test_line_oriented_backends_raise_runtime_error(self):
        from blindspot.search.ag import AgStrategy
        from blindspot.search.grep import GrepStrategy
        from blindspot.search.ugrep import UgrepStrategy

        with tempfile.TemporaryDirectory() as tmp:
            for strategy in (GrepStrategy(), AgStrategy(), UgrepStrategy()):
                with self.subTest(strategy=strategy.name):
                    with self.assertRaises(RuntimeError):
                        strategy.search("def save():\n    return x", tmp)
                    with self.assertRaises(RuntimeError):
                        strategy.search(r"a\nb", tmp, regex=True)

    def test_partial_multiline_has_no_false_positive_via_fallback(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "a.py", "only def save():\nother\n")
            svc = _service(tmp)
            with patch.object(
                svc, "_available_strategies", return_value=[BasicSearchStrategy()]
            ):
                result = svc.search_code("def save():\n    return x")
        self.assertEqual(result["pagination"]["total_matches"], 0)


class RipgrepMultilineIntegrationTests(unittest.TestCase):
    """Real ripgrep end-to-end multiline literal and regex searches."""

    def test_search_code_multiline_literal_and_regex(self):
        if shutil.which("rg") is None:
            self.skipTest("rg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "a.py", "top = 1\ndef save():\n    return x\ny = 2\n")
            _write(tmp, "b.py", "def save():\n    return y\n")
            svc = _service(tmp)
            literal = svc.search_code("def save():\n    return x")
            regex = svc.search_code(r"def save\(\):\n    return x", regex=True)
        for result in (literal, regex):
            self.assertEqual(result["pagination"]["total_matches"], 1)
            hit = result["results"][0]
            self.assertEqual(hit["file"], "a.py")
            self.assertEqual(hit["line"], 2)
            self.assertIn("return x", hit["text"])

    def test_ripgrep_multiline_context_lines(self):
        if shutil.which("rg") is None:
            self.skipTest("rg unavailable")
        from blindspot.search.ripgrep import RipgrepStrategy

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "a.py", "z = 0\ndef save():\n    return x\ny = 2\nw = 3\n")
            results = RipgrepStrategy().search(
                "def save():\n    return x", tmp, context_lines=1
            )
        rows = results["a.py"]
        kinds = sorted((r[0], r[2]) for r in rows)
        self.assertEqual(kinds, [(1, "context"), (2, "match"), (4, "context")])
        match = [r for r in rows if r[2] == "match"][0]
        self.assertEqual(match[1], "def save():\n    return x")

    def test_ripgrep_multiline_uses_json_mode(self):
        from blindspot.search.ripgrep import RipgrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=proc) as run:
            RipgrepStrategy().search("a\nb", "/tmp")
        cmd = run.call_args[0][0]
        self.assertIn("--multiline", cmd)
        self.assertIn("--json", cmd)
        # Fixed-string multiline is rewritten to an LF/CRLF regex.
        self.assertNotIn("--fixed-strings", cmd)
        self.assertEqual(cmd[-2], r"a(?:\r\n|\n|\r)b")

    def test_ripgrep_multiline_crlf_and_lf_parity(self):
        if shutil.which("rg") is None:
            self.skipTest("rg unavailable")
        from blindspot.services.search_service import SearchService
        from blindspot.search.basic import BasicSearchStrategy
        from blindspot.services.project_management_service import ProjectManagementService

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "lf.py", "def save():\n    return x\n")
            with open(os.path.join(tmp, "crlf.py"), "w", encoding="utf-8", newline="") as handle:
                handle.write("def save():\r\n    return x\r\n")
            svc = _service(tmp)
            ripgrep_result = svc.search_code("def save():\n    return x")
            basic = BasicSearchStrategy().search("def save():\n    return x", tmp)
            with patch.object(
                svc, "_available_strategies", return_value=[BasicSearchStrategy()]
            ):
                basic_result = svc.search_code("def save():\n    return x")
        for result in (ripgrep_result, basic_result):
            files = sorted(hit["file"] for hit in result["results"])
            self.assertEqual(files, ["crlf.py", "lf.py"])
            self.assertEqual(result["pagination"]["total_matches"], 2)
        self.assertIn("lf.py", basic)
        self.assertIn("crlf.py", basic)
        _ = SearchService, ProjectManagementService

    def test_ripgrep_multiline_regex_crlf_and_lf_parity(self):
        if shutil.which("rg") is None:
            self.skipTest("rg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "lf.py", "def save():\n    return x\n")
            with open(os.path.join(tmp, "crlf.py"), "w", encoding="utf-8", newline="") as handle:
                handle.write("def save():\r\n    return x\r\n")
            svc = _service(tmp)
            result = svc.search_code(r"def save\(\):\n    return x", regex=True)
        self.assertEqual(result["pagination"]["total_matches"], 2)
        self.assertEqual(sorted(hit["file"] for hit in result["results"]), ["crlf.py", "lf.py"])
        self.assertTrue(all(hit["line"] == 1 for hit in result["results"]))

    def test_normalize_multiline_regex_handles_escapes(self):
        from blindspot.search.base import literal_to_multiline_regex, normalize_multiline_regex

        self.assertEqual(normalize_multiline_regex(r"a\nb"), r"a(?:\r\n|\n|\r)b")
        self.assertEqual(normalize_multiline_regex(r"a\r?\nb"), r"a(?:\r\n|\n|\r)b")
        self.assertEqual(normalize_multiline_regex(r"a\\nb"), r"a\\nb")
        self.assertEqual(normalize_multiline_regex(r"[\n]"), r"[\n]")
        self.assertEqual(normalize_multiline_regex("a\nb"), r"a(?:\r\n|\n|\r)b")
        self.assertEqual(
            literal_to_multiline_regex("def save():\n    return x"),
            r"def save\(\):(?:\r\n|\n|\r)    return x",
        )
        # CRLF literals match LF files too.
        self.assertEqual(
            literal_to_multiline_regex("a\r\nb"), literal_to_multiline_regex("a\nb")
        )

    def test_ripgrep_regex_newline_uses_multiline(self):
        from blindspot.search.ripgrep import RipgrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=proc) as run:
            RipgrepStrategy().search(r"a\nb", "/tmp", regex=True)
        cmd = run.call_args[0][0]
        self.assertIn("--multiline", cmd)
        self.assertIn("--json", cmd)
        self.assertNotIn("--fixed-strings", cmd)

    def test_single_line_pattern_does_not_use_multiline_mode(self):
        from blindspot.search.ripgrep import RipgrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=proc) as run:
            RipgrepStrategy().search("return", "/tmp")
        cmd = run.call_args[0][0]
        self.assertNotIn("--multiline", cmd)
        self.assertNotIn("--json", cmd)
        self.assertIn("--fixed-strings", cmd)


if __name__ == "__main__":
    unittest.main()
