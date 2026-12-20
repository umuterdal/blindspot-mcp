import os
import tempfile
import time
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


class _RepoMixin:
    def _make_repo(self, files):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        os.makedirs(repo)
        with open(os.path.join(repo, ".blindspot.yaml"), "w", encoding="utf-8") as f:
            f.write("language: python\n")
        for rel, content in files.items():
            path = os.path.join(repo, rel)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            if isinstance(content, bytes):
                with open(path, "wb") as f:
                    f.write(content)
            else:
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(content)
        ctx = _Ctx._C(repo)
        ProjectManagementService(ctx).initialize_project(repo)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx, repo


class EditRegionDecoratorAndEdgeTests(_RepoMixin, unittest.TestCase):
    """Decorators, one-line bodies and heuristic block ends."""

    def test_python_decorators_included_and_region_line_correct(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        src = (
            "@functools.lru_cache(maxsize=8)\n"
            "@app.route(\"/x\")\n"
            "def decorated(a,\n"
            "              b: int = 2):\n"
            "    \"\"\"Doc\n"
            "    multiline.\"\"\"\n"
            "    return a + b\n"
            "\n"
            "class C:\n"
            "    @property\n"
            "    def prop(self):\n"
            "        return 1\n"
        )
        ctx, _ = self._make_repo({"m.py": src})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)

        body = ci.get_symbol_body("m.py", "decorated")
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["line"], 1)
        self.assertEqual(body["end_line"], 7)
        self.assertTrue(body["code"].startswith("@functools.lru_cache"))
        self.assertIn("def decorated(a,", body["code"])
        self.assertIn("multiline.", body["code"])

        region = svc.get_edit_region("m.py", symbol="decorated", context_lines=0)
        self.assertEqual(region["target_start"], 1)
        self.assertEqual(region["target_end"], 7)
        self.assertIn("   1 | @functools.lru_cache", region["content"])

        prop = svc.get_edit_region("m.py", symbol="prop", owner="C", context_lines=0)
        self.assertEqual(prop["target_start"], 10)
        self.assertIn("@property", prop["content"])

    def test_one_line_symbol_does_not_bleed_into_next_blank_line(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        src = "def f(): return 1\n\ndef g():\n    return 2\n"
        ctx, _ = self._make_repo({"m.py": src})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)

        body = ci.get_symbol_body("m.py", "f")
        self.assertEqual(body["end_line"], 1)
        self.assertEqual(body["code"], "def f(): return 1\n")

        region = svc.get_edit_region("m.py", symbol="f", context_lines=0)
        self.assertEqual(region["target_start"], 1)
        self.assertEqual(region["target_end"], 1)
        self.assertNotIn("| ", region["content"].splitlines()[-1][:6] + "x")
        self.assertEqual(len(region["content"].splitlines()), 1)

    def test_estimate_block_end_handles_col0_signatures_and_decorators(self):
        from blindspot.services.file_edit_service import FileEditService as F

        sig = "def f(\n    a,\n):\n    return a\n\ndef g():\n    pass\n".split("\n")
        self.assertEqual(F._estimate_block_end(sig, 1), 4)

        col0_args = "def f(\na,\nb\n):\n    return 1\n\ndef g():\n    pass\n".split("\n")
        # Body ends at the last non-blank line (5); the blank line 6 and the
        # next declaration must not be included.
        self.assertEqual(F._estimate_block_end(col0_args, 1), 5)

        decorated = "@dec\ndef f():\n    return 1\n\ndef g():\n    pass\n".split("\n")
        self.assertEqual(F._estimate_block_end(decorated, 1), 3)

        dec_method = (
            "class C:\n"
            "    @dec\n"
            "    def m(self):\n"
            "        return 1\n"
            "\n"
            "    def n(self):\n"
            "        pass\n"
        ).split("\n")
        self.assertEqual(F._estimate_block_end(dec_method, 2), 4)

        ts_deco = '@Component({selector: "x"})\nexport class Baz {\n  x = 1;\n}\n'.split("\n")
        self.assertEqual(F._estimate_block_end(ts_deco, 1), 4)

        cs_attr = (
            '[Obsolete]\n[Route("x")]\npublic void M() {\n    int x = 1;\n}\n'
        ).split("\n")
        self.assertEqual(F._estimate_block_end(cs_attr, 1), 5)

    def test_async_multiline_unicode_symbols(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        src = (
            "async def fetch(\n"
            "    x: int,\n"
            ") -> int:\n"
            "    \"\"\"Unicode döndürür.\"\"\"\n"
            "    return x\n"
            "\n"
            "def ünïcode_λ(α: int) -> int:\n"
            "    return α\n"
        )
        ctx, _ = self._make_repo({"ü.py": src})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)

        body = ci.get_symbol_body("ü.py", "fetch")
        self.assertEqual(body["line"], 1)
        self.assertEqual(body["end_line"], 5)
        self.assertTrue(body["signature"].startswith("async def fetch("))
        self.assertIn("Unicode döndürür.", body["docstring"] or "")

        reg = svc.get_edit_region("ü.py", symbol="ünïcode_λ", context_lines=0)
        self.assertEqual(reg["status"], "success")
        self.assertEqual(reg["target_start"], 7)
        self.assertEqual(reg["target_end"], 8)
        self.assertIn("ünïcode_λ", reg["content"])


class EditRegionOwnerAndQualifiedTests(_RepoMixin, unittest.TestCase):
    """Owner / qualified-name normalization across languages."""

    def test_php_namespace_and_double_colon_qualified_symbol(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        src = (
            "<?php\n"
            "namespace App\\Core;\n"
            "class Service {\n"
            "    public function handle($x) {\n"
            "        return $x;\n"
            "    }\n"
            "}\n"
        )
        ctx, _ = self._make_repo({"app/S.php": src})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)

        for sym, owner in (
            ("App\\Core\\Service::handle", None),
            ("Service::handle", None),
            ("handle", "App\\Core\\Service"),
            ("handle", "Service"),
        ):
            with self.subTest(symbol=sym, owner=owner):
                region = svc.get_edit_region("app/S.php", symbol=sym, owner=owner, context_lines=0)
                self.assertEqual(region["status"], "success")
                self.assertEqual(region["canonical_name"], "Service.handle")
                self.assertEqual(region["target_start"], 4)
                body = ci.get_symbol_body("app/S.php", sym, owner=owner, compact=True)
                self.assertEqual(body["status"], "success")
                self.assertEqual(body["line"], 4)

    def test_nested_owner_resolves_short_and_qualified_class(self):
        from blindspot.services.file_edit_service import FileEditService

        src = (
            "class Outer:\n"
            "    class Inner:\n"
            "        def m(self):\n"
            "            return 1\n"
        )
        ctx, _ = self._make_repo({"w.py": src})
        svc = FileEditService(ctx)
        for owner in ("Outer.Inner", "Inner"):
            region = svc.get_edit_region("w.py", symbol="m", owner=owner, context_lines=0)
            self.assertEqual(region["status"], "success", region)
            self.assertEqual(region["canonical_name"], "Inner.m")
            self.assertEqual(region["target_start"], 3)
        wrong = svc.get_edit_region("w.py", symbol="m", owner="Outer", context_lines=0)
        self.assertEqual(wrong["status"], "error")
        self.assertIn("not under owner", wrong["message"])

    def test_owner_not_found_error_messages_are_explicit(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        src = "class Helper:\n    def run(self):\n        return 1\n\ndef run():\n    return 2\n"
        ctx, _ = self._make_repo({"m.py": src})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)

        body = ci.get_symbol_body("m.py", "run", owner="Nope", compact=True)
        self.assertEqual(body["status"], "error")
        self.assertIn("not found under owner 'Nope'", body["message"])

        region = svc.get_edit_region("m.py", symbol="run", owner="Nope", context_lines=0)
        self.assertEqual(region["status"], "error")
        self.assertIn("not under owner 'Nope'", region["message"])

        punct = ci.get_symbol_body("m.py", " ... ", compact=True)
        self.assertEqual(punct["status"], "error")
        self.assertIn("punctuation", punct["message"])


class EditRegionPathAndLiveParseTests(_RepoMixin, unittest.TestCase):
    """Path normalization and live-parse fallback edge cases."""

    def test_backslash_and_duplicate_separator_paths_for_both_tools(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, repo = self._make_repo({"app/m.py": "def f():\n    return 1\n"})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)
        abs_path = os.path.join(repo, "app/m.py")
        for variant in ("app\\m.py", "app//m.py", "./app/m.py", "app/../app/m.py", abs_path):
            region = svc.get_edit_region(variant, symbol="f", context_lines=0)
            self.assertEqual(region["status"], "success", (variant, region))
            body = ci.get_symbol_body(variant, "f")
            self.assertEqual(body["status"], "success", (variant, body))
            self.assertIn("def f():", body["code"])

    def test_directory_and_invalid_path_inputs(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, _ = self._make_repo({"app/m.py": "def f():\n    return 1\n"})
        ci = CodeIntelligenceService(ctx)
        svc = FileEditService(ctx)

        region = svc.get_edit_region("app", symbol="f")
        self.assertEqual(region["status"], "error")
        self.assertIn("directory", region["message"])

        body = ci.get_symbol_body("app", "f", compact=True)
        self.assertEqual(body["status"], "error")
        self.assertIn("directory", body["message"])

        for bad in (None, 123):
            with self.subTest(bad=bad):
                r = svc.get_edit_region(bad, symbol="f")
                self.assertEqual(r["status"], "error")
                self.assertIn("string", r["message"])
                b = ci.get_symbol_body(bad, "f", compact=True)
                self.assertEqual(b["status"], "error")
                self.assertIn("string", b["message"])

    def test_deleted_last_symbol_in_file_reports_index_stale(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, repo = self._make_repo({"solo.py": "def only():\n    return 1\n"})
        path = os.path.join(repo, "solo.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# only comment left\n")
        future = time.time() + 5
        os.utime(path, (future, future))

        body = CodeIntelligenceService(ctx).get_symbol_body("solo.py", "only", compact=True)
        self.assertEqual(body["status"], "error")
        self.assertTrue(body.get("index_stale"))

        region = FileEditService(ctx).get_edit_region("solo.py", symbol="only", context_lines=0)
        self.assertEqual(region["status"], "error")
        self.assertTrue(region.get("index_stale"))

    def test_shifted_decorated_symbol_reports_corrected_lines(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.file_edit_service import FileEditService

        ctx, repo = self._make_repo(
            {"m.py": "@dec\ndef foo():\n    return 1\n\nclass A:\n    @dec\n    def bar(self):\n        return 2\n"}
        )
        path = os.path.join(repo, "m.py")
        with open(path, encoding="utf-8") as f:
            content = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n\n" + content)
        future = time.time() + 5
        os.utime(path, (future, future))

        region = FileEditService(ctx).get_edit_region("m.py", symbol="bar", owner="A", context_lines=0)
        self.assertEqual(region["status"], "success")
        self.assertTrue(region.get("line_corrected_from_live_parse"))
        self.assertEqual(region["target_start"], 8)
        self.assertIn("@dec", region["content"])

        body = CodeIntelligenceService(ctx).get_symbol_body("m.py", "foo", compact=True)
        self.assertEqual(body["line"], 3)
        self.assertEqual(body["end_line"], 5)
        self.assertTrue(body.get("line_corrected_from_live_parse"))
        self.assertEqual(body.get("indexed_line"), 1)


if __name__ == "__main__":
    unittest.main()
