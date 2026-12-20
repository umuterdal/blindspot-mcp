import importlib
import os
import tempfile
import threading
import time
import unittest


class FIFOLimiterTests(unittest.TestCase):
    """A later waiter timing out must not strand an earlier waiter."""

    def test_later_timeout_does_not_strand_earlier_ticket(self):
        from blindspot.server import FIFOConcurrencyLimiter

        limiter = FIFOConcurrencyLimiter(1, timeout=5)
        limiter.acquire()
        outcome = {}

        def first():
            try:
                limiter.acquire()
                outcome["first"] = "ok"
                limiter.release()
            except TimeoutError:
                outcome["first"] = "timeout"

        def second():
            try:
                limiter.acquire(timeout=0.15)
                outcome["second"] = "ok"
                limiter.release()
            except TimeoutError:
                outcome["second"] = "timeout"

        thread1 = threading.Thread(target=first)
        thread1.start()
        time.sleep(0.03)
        thread2 = threading.Thread(target=second)
        thread2.start()
        time.sleep(0.25)  # second has timed out by now
        limiter.release()
        thread1.join(2)
        thread2.join(2)
        self.assertEqual(outcome.get("second"), "timeout")
        self.assertEqual(outcome.get("first"), "ok")


class ServerAnnotationsTests(unittest.TestCase):
    """Tool surface advertises read-only vs index-write hints."""

    def test_tools_have_annotations(self):
        import asyncio

        server = importlib.import_module("blindspot.server")
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        for name in ("get_context", "get_symbol_body", "get_edit_region", "search_code", "find_files", "get_project_snapshot"):
            self.assertIsNotNone(tools[name].annotations, name)
            self.assertTrue(tools[name].annotations.readOnlyHint, name)
        for name in ("set_project_path", "refresh_index", "build_deep_index"):
            self.assertIsNotNone(tools[name].annotations, name)
            self.assertFalse(tools[name].annotations.readOnlyHint, name)


class ToolPrefixInstructionTests(unittest.TestCase):
    """--tool-prefix must rewrite instructions so names stay valid."""

    def test_prefix_rewrites_instructions(self):
        import importlib

        server = importlib.import_module("blindspot.server")
        server = importlib.reload(server)
        server._apply_tool_prefix("x_")
        instructions = server.mcp._mcp_server.instructions
        self.assertIn("x_get_context", instructions)
        self.assertIn("`x_set_project_path()`", instructions)


class CompactResponsePreviewTests(unittest.TestCase):
    """Clipped previews must not claim the symbol/region is complete."""

    def test_get_symbol_body_clipped_preview_marks_truncated(self):
        server = importlib.import_module("blindspot.server")
        server = importlib.reload(server)

        class _L:
            base_path = ""

        class _R:
            lifespan_context = _L()

        class _C:
            request_context = _R()

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _C()
            ctx.request_context.lifespan_context.base_path = tmp
            code = "\n".join(f"line {i:03d} " + "x" * 60 for i in range(80))
            result = {
                "status": "success",
                "symbol_name": "big",
                "file_path": "a.py",
                "line": 1,
                "end_line": 80,
                "truncated": False,
                "code": code,
            }
            compact = server._compact_response("get_symbol_body", result, ctx)
        self.assertIn("detail_file", compact)
        self.assertTrue(compact.get("truncated"))
        self.assertTrue(compact.get("code_preview_truncated"))
        self.assertEqual(len(compact["code_lines_preview"]), 40)


class SearchRegexGateTests(unittest.TestCase):
    """Ordinary regexes like \\d+ must be accepted with regex=True."""

    def test_safe_regex_accepts_common_patterns(self):
        from blindspot.search.base import is_safe_regex_pattern

        self.assertTrue(is_safe_regex_pattern(r"\d+"))
        self.assertTrue(is_safe_regex_pattern(r"def \w+"))
        self.assertTrue(is_safe_regex_pattern(r"foo|bar"))
        self.assertFalse(is_safe_regex_pattern(r"(.+)+"))
        self.assertFalse(is_safe_regex_pattern("[invalid"))

    def test_grep_literal_mode_uses_fixed_strings(self):
        import blindspot.search.grep as grep_mod

        with open(grep_mod.__file__, encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("cmd.append('-F')", source)
        self.assertNotIn("Auto-detect if pattern looks like a safe regex", source)


class ProjectSwitchTests(unittest.TestCase):
    """Switching projects must not return the previous project's file list."""

    def test_switch_project_resets_file_list(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            with open(os.path.join(t1, "one.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            with open(os.path.join(t2, "two.py"), "w", encoding="utf-8") as f:
                f.write("y = 2\n")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(t1)
            mgr.build_index(force_rebuild=True)
            self.assertEqual(mgr.find_files("*"), ["one.py"])
            mgr.set_project_path(t2)
            files = mgr.find_files("*")
        self.assertNotIn("one.py", files)


class PathValidationTests(unittest.TestCase):
    """Absolute paths inside the project are accepted; outside are rejected."""

    def test_absolute_inside_project_is_accepted(self):
        from blindspot.utils.validation import ValidationHelper

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src"))
            target = os.path.join(tmp, "src", "a.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            self.assertIsNone(ValidationHelper.validate_file_path(target, tmp))
            self.assertIsNotNone(ValidationHelper.validate_file_path("/etc/passwd", tmp))
            self.assertIsNotNone(ValidationHelper.validate_file_path("../escape.py", tmp))


if __name__ == "__main__":
    unittest.main()


class RustGenericImplTests(unittest.TestCase):
    """Rust impl<T> Repo<T> must yield valid short names for index summaries."""

    def test_generic_impl_type_normalized(self):
        from blindspot.indexing.strategies.rust_strategy import RustParsingStrategy

        symbols, info = RustParsingStrategy().parse_file(
            "src/repo.rs",
            "pub struct Repo<T> { v: T }\n"
            "impl<T> Repo<T> {\n"
            "    pub fn find(&self) -> i32 { helper() }\n"
            "}\n"
            "impl<'a> Service<'a> { pub fn run(&self) {} }\n",
        )
        names = {k.split("::")[-1] for k in symbols}
        self.assertIn("Repo.find", names)
        self.assertIn("Service.run", names)
        self.assertFalse(any("<" in n for n in names))
        pending = {(c.split("::")[-1], t) for c, t in info.pending_calls}
        self.assertIn(("Repo.find", "helper"), pending)


class IndexerPathAndSearchExcludeTests(unittest.TestCase):
    """--indexer-path moves index storage; search honors yaml exclude_dirs."""

    def test_custom_index_root_used_by_both_managers(self):
        from blindspot.project_settings import ProjectSettings
        from blindspot.indexing.shallow_index_manager import ShallowIndexManager
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as idx:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("def f():\n    return 1\n")
            previous = ProjectSettings.custom_index_root
            ProjectSettings.custom_index_root = idx
            try:
                shallow = ShallowIndexManager()
                shallow.set_project_path(tmp)
                deep = SQLiteIndexManager()
                deep.set_project_path(tmp)
                self.assertEqual(shallow.temp_dir, deep.temp_dir)
                self.assertTrue(shallow.temp_dir.startswith(idx))
            finally:
                ProjectSettings.custom_index_root = previous

    def test_search_respects_yaml_exclude_dirs(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.search_service import SearchService

        class _L:
            def __init__(self, p):
                self.base_path = p
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self, p):
                self.lifespan_context = _L(p)

        class _C:
            def __init__(self, p):
                self.request_context = _R(p)

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\nexclude_dirs:\n  - generated\n")
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("VALUE = 1\n")
            os.makedirs(os.path.join(tmp, "generated"))
            with open(os.path.join(tmp, "generated", "g.py"), "w", encoding="utf-8") as f:
                f.write("VALUE = 2\n")
            ctx = _C(tmp)
            ProjectManagementService(ctx).initialize_project(tmp)
            result = SearchService(ctx).search_code("VALUE")
        files = {item.get("file") for item in result.get("results", [])}
        self.assertIn("a.py", files)
        self.assertNotIn("generated/g.py", files)


class ProjectInitAtomicityTests(unittest.TestCase):
    """Failed project init must not mutate base_path; yaml edits refresh config."""

    def test_failed_switch_keeps_previous_base_path(self):
        from blindspot.services.project_management_service import ProjectManagementService

        class _L:
            def __init__(self, p):
                self.base_path = p
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self, p):
                self.lifespan_context = _L(p)

        class _C:
            def __init__(self, p):
                self.request_context = _R(p)

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            ctx = _C(tmp)
            svc = ProjectManagementService(ctx)
            original_set = svc._shallow_manager.set_project_path
            svc._shallow_manager.set_project_path = lambda *a, **k: False
            try:
                with self.assertRaises(RuntimeError):
                    svc.initialize_project(tmp)
            finally:
                svc._shallow_manager.set_project_path = original_set
            self.assertEqual(ctx.request_context.lifespan_context.base_path, tmp)

    def test_yaml_edit_picked_up_on_reinit(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.file_discovery_service import FileDiscoveryService

        class _L:
            def __init__(self, p):
                self.base_path = p
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self, p):
                self.lifespan_context = _L(p)

        class _C:
            def __init__(self, p):
                self.request_context = _R(p)

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            os.makedirs(os.path.join(tmp, "generated"))
            with open(os.path.join(tmp, "generated", "g.py"), "w", encoding="utf-8") as f:
                f.write("y = 2\n")
            ctx = _C(tmp)
            ProjectManagementService(ctx).initialize_project(tmp)
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\nexclude_dirs:\n  - generated\n")
            ProjectManagementService(ctx).initialize_project(tmp)
            files = FileDiscoveryService(ctx).find_files("*.py")
            self.assertIn("a.py", files)
            self.assertNotIn("generated/g.py", files)


class RequestProjectHeaderTests(unittest.TestCase):
    """Mcp-Project-Path header must select project, manager, and base_path."""

    def test_header_project_initializes_manager_and_base_path(self):
        from blindspot.request_context import RequestContextManager
        from blindspot.project_manager_cache import get_manager_cache
        from blindspot.utils.context_helper import ContextHelper

        class _L:
            def __init__(self, p):
                self.base_path = p
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self, p):
                self.lifespan_context = _L(p)

        class _C:
            def __init__(self, p):
                self.request_context = _R(p)

        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            with open(os.path.join(b, "x.py"), "w", encoding="utf-8") as f:
                f.write("def foo():\n    return 1\n")
            cache = get_manager_cache()
            cache.clear_project(b)
            try:
                with RequestContextManager(b):
                    manager = cache.get_sqlite_manager()
                    self.assertEqual(manager.project_path, b)
                    self.assertEqual(ContextHelper(_C(a)).base_path, b)
            finally:
                cache.clear_project(b)


class PythonSelfAttributeInferenceTests(unittest.TestCase):
    """Python strategy resolves self.attr calls set via __init__/annotations."""

    def test_self_attr_from_init_and_annotation(self):
        from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

        content = (
            "from svc import Service, Other\n"
            "class Controller:\n"
            "    def __init__(self, svc: Service):\n"
            "        self.svc = svc\n"
            "        self.local = Other()\n"
            "    def run(self):\n"
            "        return self.svc.call() + self.local.go()\n"
            "class Badge:\n"
            "    def paint(self): pass\n"
            "class View:\n"
            "    badge: Badge\n"
            "    def draw(self):\n"
            "        return self.badge.paint()\n"
        )
        _symbols, info = PythonParsingStrategy().parse_file("x.py", content)
        pending = {(c.split("::")[-1], t) for c, t in info.pending_calls}
        self.assertIn(("Controller.run", "Service.call"), pending)
        self.assertIn(("Controller.run", "Other.go"), pending)
        self.assertIn(("View.draw", "Badge.paint"), pending)
