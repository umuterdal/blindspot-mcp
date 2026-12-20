"""Regression tests for search backend reliability and semantics fixes."""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch


def _make_ctx(base_path, settings=None):
    class _L:
        def __init__(self):
            self.base_path = base_path
            self.settings = settings
            self.file_count = 0
            self.index_manager = None

    class _R:
        def __init__(self):
            self.lifespan_context = _L()

    class _C:
        def __init__(self):
            self.request_context = _R()

    return _C()


class _FakeSettings:
    def __init__(self, strategies, base_path=None):
        self.available_strategies = list(strategies)
        self.base_path = base_path

    def get_preferred_search_tool(self):
        return self.available_strategies[0] if self.available_strategies else None

    def refresh_available_strategies(self):
        return None

    def get_search_tools_config(self):
        return {
            "available_tools": [s.name for s in self.available_strategies],
            "preferred_tool": self.available_strategies[0].name
            if self.available_strategies
            else None,
        }

    def get_file_watcher_config(self):
        return {}


class _FakeStrategy:
    def __init__(self, name, result=None, exc=None):
        self._name = name
        self._result = result
        self._exc = exc
        self.calls = 0

    @property
    def name(self):
        return self._name

    def configure_excludes(self, file_filter):
        self.file_filter = file_filter

    def search(self, **kwargs):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._result


class UgrepErrorSemanticsTests(unittest.TestCase):
    """ugrep must raise on execution errors and resolve ugrep/ug binary."""

    def test_nonzero_exit_raises_runtime_error(self):
        from blindspot.search.ugrep import UgrepStrategy

        proc = MagicMock(returncode=2, stdout="", stderr="bad pattern")
        with patch("shutil.which", side_effect=lambda name: "/usr/bin/ugrep" if name == "ugrep" else None):
            with patch("subprocess.run", return_value=proc):
                with self.assertRaises(RuntimeError) as ctx:
                    UgrepStrategy().search("x", "/tmp")
        self.assertIn("ugrep", str(ctx.exception))

    def test_timeout_raises_runtime_error(self):
        import subprocess
        from blindspot.search.ugrep import UgrepStrategy

        with patch("shutil.which", side_effect=lambda name: "/usr/bin/ug" if name == "ug" else None):
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ug", 1)):
                with self.assertRaises(RuntimeError):
                    UgrepStrategy().search("x", "/tmp")

    def test_missing_binary_raises_runtime_error_not_dict(self):
        from blindspot.search.ugrep import UgrepStrategy

        with patch("shutil.which", return_value=None):
            strategy = UgrepStrategy()
            self.assertFalse(strategy.is_available())
            with self.assertRaises(RuntimeError):
                strategy.search("x", "/tmp")

    def test_is_available_accepts_ugrep_or_ug(self):
        from blindspot.search.ugrep import UgrepStrategy

        with patch("shutil.which", side_effect=lambda name: "/usr/bin/ugrep" if name == "ugrep" else None):
            self.assertTrue(UgrepStrategy().is_available())
        with patch("shutil.which", side_effect=lambda name: "/usr/bin/ug" if name == "ug" else None):
            self.assertTrue(UgrepStrategy().is_available())
        with patch("shutil.which", return_value=None):
            self.assertFalse(UgrepStrategy().is_available())

    def test_uses_resolved_executable(self):
        from blindspot.search.ugrep import UgrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        with patch("shutil.which", side_effect=lambda name: "/opt/bin/ug" if name == "ug" else None):
            with patch("subprocess.run", return_value=proc) as run:
                UgrepStrategy().search("x", "/tmp")
        self.assertEqual(run.call_args[0][0][0], "/opt/bin/ug")


class SearchServiceFallbackTests(unittest.TestCase):
    """SearchService falls back to next strategy on runtime errors."""

    def test_falls_back_to_second_strategy(self):
        from blindspot.services.search_service import SearchService

        first = _FakeStrategy("first", exc=RuntimeError("permission denied"))
        second = _FakeStrategy(
            "second",
            result={"a.py": [(1, "VALUE = 1", "match")]},
        )
        settings = _FakeSettings([first, second])
        with tempfile.TemporaryDirectory() as tmp:
            settings.base_path = tmp
            svc = SearchService(_make_ctx(tmp, settings))
            result = svc.search_code("VALUE")
        self.assertEqual([r["file"] for r in result["results"]], ["a.py"])
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)

    def test_error_dict_from_strategy_triggers_fallback(self):
        from blindspot.services.search_service import SearchService

        first = _FakeStrategy("first", result={"error": "boom"})
        second = _FakeStrategy("second", result={"a.py": [(2, "VALUE", "match")]})
        settings = _FakeSettings([first, second])
        with tempfile.TemporaryDirectory() as tmp:
            settings.base_path = tmp
            svc = SearchService(_make_ctx(tmp, settings))
            result = svc.search_code("VALUE")
        self.assertEqual(result["results"][0]["file"], "a.py")

    def test_all_backends_fail_mentions_backends(self):
        from blindspot.services.search_service import SearchService

        first = _FakeStrategy("first", exc=RuntimeError("nope"))
        second = _FakeStrategy("second", exc=RuntimeError("also nope"))
        settings = _FakeSettings([first, second])
        with tempfile.TemporaryDirectory() as tmp:
            settings.base_path = tmp
            svc = SearchService(_make_ctx(tmp, settings))
            with self.assertRaises(ValueError) as ctx:
                svc.search_code("VALUE")
        message = str(ctx.exception)
        self.assertIn("all available backends", message)
        self.assertIn("first", message)
        self.assertIn("second", message)

    def test_validation_errors_do_not_fall_back(self):
        from blindspot.services.search_service import SearchService

        first = _FakeStrategy("first")
        second = _FakeStrategy("second", result={"a.py": [(1, "x", "match")]})
        settings = _FakeSettings([first, second])
        with tempfile.TemporaryDirectory() as tmp:
            settings.base_path = tmp
            svc = SearchService(_make_ctx(tmp, settings))
            for kwargs, pattern in (
                ({"regex": True}, "(a+)+"),
                ({"regex": True}, "[invalid"),
                ({"regex": True, "fuzzy": True}, "foo"),
                ({"file_pattern": "/abs/*.py"}, "x"),
                ({"max_results": 0}, "x"),
            ):
                with self.assertRaises(ValueError):
                    svc.search_code(pattern, **kwargs)
        self.assertEqual(first.calls, 0)
        self.assertEqual(second.calls, 0)


class ExcludeAndHiddenFilterTests(unittest.TestCase):
    """Centralized search result filter excludes hidden and configured dirs."""

    def test_filter_drops_hidden_and_excluded_dirs(self):
        from blindspot.services.search_service import SearchService

        with tempfile.TemporaryDirectory() as tmp:
            settings = _FakeSettings([], base_path=tmp)
            svc = SearchService(_make_ctx(tmp, settings))
            results = {
                "a.py": [(1, "x", "match")],
                "src/b.py": [(1, "x", "match")],
                ".blindspot/output/o.json": [(1, "x", "match")],
                ".hidden/c.py": [(1, "x", "match")],
                "generated/g.py": [(1, "x", "match")],
                "src/generated/nested.py": [(1, "x", "match")],
                "pyproject.toml": [(1, "x", "match")],
                "Makefile": [(1, "x", "match")],
            }
            svc.file_filter.exclude_dirs.update({"generated", "src/generated"})
            filtered = svc._filter_results(results)
        self.assertIn("a.py", filtered)
        self.assertIn("src/b.py", filtered)
        self.assertIn("pyproject.toml", filtered)
        self.assertIn("Makefile", filtered)
        self.assertNotIn(".blindspot/output/o.json", filtered)
        self.assertNotIn(".hidden/c.py", filtered)
        self.assertNotIn("generated/g.py", filtered)
        self.assertNotIn("src/generated/nested.py", filtered)

    def test_filter_merges_yaml_exclude_dirs(self):
        from blindspot.services.search_service import SearchService

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\nexclude_dirs:\n  - vendor_gen\n")
            settings = _FakeSettings([], base_path=tmp)
            svc = SearchService(_make_ctx(tmp, settings))
            filtered = svc._filter_results(
                {
                    "vendor_gen/x.py": [(1, "x", "match")],
                    "ok.py": [(1, "x", "match")],
                }
            )
        self.assertEqual(list(filtered.keys()), ["ok.py"])

    def test_is_excluded_search_path_matches_dir_components_and_patterns(self):
        from blindspot.search.base import is_excluded_search_path

        self.assertTrue(is_excluded_search_path("src/generated/a.py", ["src/generated"]))
        self.assertTrue(is_excluded_search_path("x/pkg.egg-info/a.py", ["*.egg-info"]))
        self.assertFalse(is_excluded_search_path("src/other/a.py", ["src/generated"]))
        self.assertTrue(is_excluded_search_path("a/b.log", [], ["*.log"]))
        self.assertFalse(is_excluded_search_path("a/b.py", [], ["*.log"]))
        self.assertTrue(is_excluded_search_path(".blindspot/output/x.json"))
        self.assertFalse(is_excluded_search_path("README.md"))

    def test_ripgrep_respects_ignore_and_skips_hidden_by_default(self):
        import shutil
        from blindspot.search.ripgrep import RipgrepStrategy

        if shutil.which("rg") is None:
            self.skipTest("rg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".gitignore"), "w", encoding="utf-8") as f:
                f.write("ignored.py\n")
            with open(os.path.join(tmp, "ignored.py"), "w", encoding="utf-8") as f:
                f.write("TARGET = 1\n")
            with open(os.path.join(tmp, "kept.py"), "w", encoding="utf-8") as f:
                f.write("TARGET = 2\n")
            os.makedirs(os.path.join(tmp, ".hidden"))
            with open(os.path.join(tmp, ".hidden", "h.py"), "w", encoding="utf-8") as f:
                f.write("TARGET = 3\n")
            os.makedirs(os.path.join(tmp, ".blindspot", "output"))
            with open(os.path.join(tmp, ".blindspot", "output", "o.json"), "w", encoding="utf-8") as f:
                f.write("TARGET 4\n")
            results = RipgrepStrategy().search("TARGET", tmp)
        self.assertIn("kept.py", results)
        self.assertNotIn("ignored.py", results)
        self.assertNotIn(".hidden/h.py", results)
        self.assertNotIn(".blindspot/output/o.json", results)


class RegexSafetyTests(unittest.TestCase):
    """Nested quantifiers and ambiguous alternations are rejected."""

    def test_nested_quantifiers_rejected(self):
        from blindspot.search.base import is_safe_regex_pattern

        for bad in (
            r"(a+)+",
            r"(a|aa)+$",
            r"(.+)+",
            r"(a*)+",
            r"(\d+\.)+\d+",
            r"(?=.*)+",
            r"([a-z]+)*",
            r"(\p{L}+)+",
        ):
            self.assertFalse(is_safe_regex_pattern(bad), bad)

    def test_benign_regexes_allowed(self):
        from blindspot.search.base import is_safe_regex_pattern

        for good in (
            r"\d+",
            r"def \w+",
            r"foo|bar",
            r"(?:foo|bar)+",
            r"(a+)?b",
            r"(?<=foo)bar",
            r"(?<name>a+)",
            r"\p{L}+",
            r"\bC\+\+",
        ):
            self.assertTrue(is_safe_regex_pattern(good), good)

    def test_validation_helper_uses_same_safety_check(self):
        from blindspot.utils.validation import ValidationHelper

        self.assertIsNotNone(ValidationHelper.validate_search_pattern(r"(a|aa)+$", regex=True))
        self.assertIsNotNone(ValidationHelper.validate_search_pattern(r"(a+)+", regex=True))
        self.assertIsNone(ValidationHelper.validate_search_pattern(r"\d+", regex=True))
        self.assertIsNone(ValidationHelper.validate_search_pattern(r"\p{L}+", regex=True))
        self.assertIsNotNone(ValidationHelper.validate_search_pattern("[invalid", regex=True))

    def test_basic_search_rejects_invalid_python_regex(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                BasicSearchStrategy().search(r"\p{L}+", tmp, regex=True)


class FuzzyBoundaryTests(unittest.TestCase):
    """Fuzzy word boundaries only appear next to word-character edges."""

    def test_non_word_edges_do_not_get_wrong_boundaries(self):
        from blindspot.search.base import create_word_boundary_pattern

        self.assertEqual(create_word_boundary_pattern("@Component"), r"@Component\b")
        self.assertEqual(create_word_boundary_pattern("C++"), r"\bC\+\+")
        self.assertEqual(
            create_word_boundary_pattern("foo-bar"),
            r"\bfoo-bar|foo-bar\b",
        )
        self.assertEqual(
            create_word_boundary_pattern("foo bar"),
            r"\bfoo bar|foo bar\b",
        )
        self.assertEqual(create_word_boundary_pattern("test"), r"\btest|test\b")

    def test_fuzzy_and_regex_are_mutually_exclusive(self):
        from blindspot.search.basic import BasicSearchStrategy
        from blindspot.search.ripgrep import RipgrepStrategy
        from blindspot.search.ugrep import UgrepStrategy
        from blindspot.services.search_service import SearchService

        with tempfile.TemporaryDirectory() as tmp:
            settings = _FakeSettings([], base_path=tmp)
            svc = SearchService(_make_ctx(tmp, settings))
            with self.assertRaises(ValueError):
                svc.search_code("foo", fuzzy=True, regex=True)
            for strategy in (BasicSearchStrategy(), RipgrepStrategy(), UgrepStrategy()):
                with self.assertRaises(ValueError):
                    strategy.search("foo", tmp, fuzzy=True, regex=True)

    def test_ugrep_fuzzy_uses_same_pattern_not_native_fuzzy(self):
        from blindspot.search.ugrep import UgrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        with patch("shutil.which", side_effect=lambda name: "/usr/bin/ugrep" if name == "ugrep" else None):
            with patch("subprocess.run", return_value=proc) as run:
                UgrepStrategy().search("@Component", "/tmp", fuzzy=True)
        cmd = run.call_args[0][0]
        self.assertNotIn("--fuzzy", cmd)
        self.assertIn("@Component\\b", cmd)

    def test_grep_prefers_pcre_when_supported(self):
        import blindspot.search.grep as grep_mod
        from blindspot.search.grep import GrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        previous = dict(grep_mod._PCRE_SUPPORT)
        grep_mod._PCRE_SUPPORT[grep_mod.shutil.which("grep") or "grep"] = True
        try:
            with patch("subprocess.run", return_value=proc) as run:
                GrepStrategy().search(r"\d+", "/tmp", regex=True)
            self.assertIn("-P", run.call_args[0][0])
        finally:
            grep_mod._PCRE_SUPPORT.clear()
            grep_mod._PCRE_SUPPORT.update(previous)

    def test_grep_falls_back_to_ere_without_pcre(self):
        import blindspot.search.grep as grep_mod
        from blindspot.search.grep import GrepStrategy

        proc = MagicMock(returncode=0, stdout="", stderr="")
        exe = grep_mod.shutil.which("grep") or "grep"
        previous = dict(grep_mod._PCRE_SUPPORT)
        grep_mod._PCRE_SUPPORT[exe] = False
        try:
            with patch("subprocess.run", return_value=proc) as run:
                GrepStrategy().search(r"\d+", "/tmp", regex=True)
            cmd = run.call_args[0][0]
            self.assertIn("-E", cmd)
            self.assertNotIn("-P", cmd)
        finally:
            grep_mod._PCRE_SUPPORT.clear()
            grep_mod._PCRE_SUPPORT.update(previous)


class ParseOutputTests(unittest.TestCase):
    """Hyphenated paths and colons in content parse correctly."""

    def test_hyphenated_path_context_and_match_lines(self):
        from blindspot.search.base import parse_search_output

        output = (
            "./tests/test-2-foo.py-10-    x = 1\n"
            "./tests/test-2-foo.py:11:    target = 2\n"
            "./tests/test-2-foo.py-12-    y = 3\n"
        )
        parsed = parse_search_output(output, "/proj")
        rows = parsed["tests/test-2-foo.py"]
        self.assertEqual([(r[0], r[2]) for r in rows], [(10, "context"), (11, "match"), (12, "context")])
        self.assertEqual(rows[1][1], "    target = 2")

    def test_context_line_with_colon_digits_in_content(self):
        from blindspot.search.base import parse_search_output

        output = "./src/log.py-5-    ts = '2024-01-02:13:00'\n./src/log.py:6:TARGET\n"
        parsed = parse_search_output(output, "/proj")
        rows = parsed["src/log.py"]
        self.assertEqual(rows[0][0], 5)
        self.assertEqual(rows[0][2], "context")
        self.assertEqual(rows[1][0], 6)
        self.assertEqual(rows[1][2], "match")

    def test_match_line_with_colon_in_content(self):
        from blindspot.search.base import parse_search_output

        output = "./src/app.py:7:key: 2024-01-02:13:00:10\n"
        parsed = parse_search_output(output, "/proj")
        rows = parsed["src/app.py"]
        self.assertEqual(rows, [(7, "key: 2024-01-02:13:00:10", "match")])

    def test_null_terminated_output(self):
        from blindspot.search.base import parse_search_output

        output = "./tests/test-2-foo.py\x0010-    x = 1\n./tests/test-2-foo.py\x0011:target = 2\n"
        parsed = parse_search_output(output, "/proj")
        rows = parsed["tests/test-2-foo.py"]
        self.assertEqual([(r[0], r[2]) for r in rows], [(10, "context"), (11, "match")])


class BasicStrategyTests(unittest.TestCase):
    """Basic strategy context lines, path globs, binary skip, slashes."""

    def _write(self, root, rel, content, mode="w"):
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, mode) as f:
            f.write(content)

    def test_context_lines_attached_with_kind(self):
        from blindspot.search.basic import BasicSearchStrategy
        from blindspot.services.search_service import SearchService

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "a.py", "l1\nl2\nTARGET\nl4\nl5\n")
            results = BasicSearchStrategy().search("TARGET", tmp, context_lines=1)
            rows = results["a.py"]
            self.assertEqual([(r[0], r[2]) for r in rows], [(2, "context"), (3, "match"), (4, "context")])
            svc = SearchService(_make_ctx(tmp, _FakeSettings([], base_path=tmp)))
            collected, pagination = svc._paginate_results(results, 0, 10, context_lines=1)
            self.assertEqual(pagination["total_matches"], 1)
            self.assertEqual([c["line"] for c in collected[0]["context"]], [2, 4])

    def test_path_pattern_glob_with_slash_and_doublestar(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "src/a.py", "TARGET\n")
            self._write(tmp, "src/sub/b.py", "TARGET\n")
            self._write(tmp, "other/c.py", "TARGET\n")
            self.assertEqual(
                sorted(BasicSearchStrategy().search("TARGET", tmp, file_pattern="src/*.py")),
                ["src/a.py"],
            )
            self.assertEqual(
                sorted(BasicSearchStrategy().search("TARGET", tmp, file_pattern="*.py")),
                ["other/c.py", "src/a.py", "src/sub/b.py"],
            )
            self.assertEqual(
                sorted(BasicSearchStrategy().search("TARGET", tmp, file_pattern="src/**/*.py")),
                ["src/a.py", "src/sub/b.py"],
            )

    def test_binary_files_skipped_and_hidden_dirs_skipped(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "text.py", "TARGET\n")
            self._write(tmp, "data.bin", b"TARGET\x00binary", mode="wb")
            self._write(tmp, ".hidden/h.py", "TARGET\n")
            results = BasicSearchStrategy().search("TARGET", tmp)
        self.assertEqual(list(results.keys()), ["text.py"])

    def test_non_utf8_content_kept_with_replacement(self):
        from blindspot.search.basic import BasicSearchStrategy

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "latin.py"), "wb") as f:
                f.write(b"caf\xe9 TARGET\n")
            results = BasicSearchStrategy().search("TARGET", tmp)
        self.assertIn("latin.py", results)
        self.assertIn("\ufffd", results["latin.py"][0][1])

    def test_capabilities_reported_from_strategy(self):
        from blindspot.services.search_service import SearchService

        with tempfile.TemporaryDirectory() as tmp:
            settings = _FakeSettings([_FakeStrategy("stub")], base_path=tmp)
            cached = getattr(SearchService, "_request_settings_cache", None)
            svc = SearchService(_make_ctx(tmp, settings))
            caps = svc.get_search_capabilities()
            # Strategy without explicit flags defaults to True for all.
            self.assertTrue(caps["supports_context_lines"])

            class _NoCtx(_FakeStrategy):
                supports_context_lines = False
                supports_regex = False

            settings = _FakeSettings([_NoCtx("limited")], base_path=tmp)
            svc = SearchService(_make_ctx(tmp, settings))
            caps = svc.get_search_capabilities()
            self.assertFalse(caps["supports_context_lines"])
            self.assertFalse(caps["supports_regex"])
            self.assertTrue(caps["supports_fuzzy"])
            _ = cached


class FindFilesMaxResultsTests(unittest.TestCase):
    """find_files validates max_results (None=all, positive int only)."""

    def _service(self, repo):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.file_discovery_service import FileDiscoveryService

        ctx = _make_ctx(repo, None)
        ProjectManagementService(ctx).initialize_project(repo)
        return FileDiscoveryService(ctx)

    def test_max_results_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            for name in ("a.py", "b.py"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                    f.write("x = 1\n")
            svc = self._service(tmp)
            self.assertEqual(svc.find_files("*.py", max_results=None), ["a.py", "b.py"])
            self.assertEqual(svc.find_files("*.py", max_results=1), ["a.py"])
            for bad in (0, -1, True, False, "3", 1.5):
                with self.assertRaises(ValueError):
                    svc.find_files("*.py", max_results=bad)


if __name__ == "__main__":
    unittest.main()
