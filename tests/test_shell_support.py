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


def _write(root, rel, content):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(content)


def _setup(files):
    from blindspot.services.project_management_service import ProjectManagementService
    from blindspot.services.index_management_service import IndexManagementService

    tmp = tempfile.TemporaryDirectory()
    for rel, content in files.items():
        _write(tmp.name, rel, content)
    ctx = _Ctx._C(tmp.name)
    ProjectManagementService(ctx).initialize_project(tmp.name)
    IndexManagementService(ctx).rebuild_deep_index()
    return tmp, ctx


class ShellFallbackExtractionTests(unittest.TestCase):
    def test_extracts_paren_and_function_keyword_forms(self):
        from blindspot.indexing.strategies.fallback_strategy import FallbackParsingStrategy

        content = (
            "#!/bin/bash\n"
            "# comment\n"
            "say() {\n"
            "  echo hello\n"
            "}\n"
            "function greet {\n"
            "  echo hi\n"
            "}\n"
            "function deploy() {\n"
            "  echo deploy\n"
            "}\n"
        )
        strategy = FallbackParsingStrategy("shell")
        symbols, info = strategy.parse_file("run.sh", content)
        self.assertEqual(sorted(info.symbols["functions"]), ["deploy", "greet", "say"])
        self.assertEqual(sorted(symbols.keys()), ["run.sh::deploy", "run.sh::greet", "run.sh::say"])
        self.assertEqual(symbols["run.sh::say"].line, 3)
        self.assertEqual(symbols["run.sh::say"].end_line, 5)
        self.assertEqual(symbols["run.sh::deploy"].line, 9)
        self.assertEqual(symbols["run.sh::deploy"].end_line, 11)

    def test_does_not_extract_calls_or_aliases_as_functions(self):
        from blindspot.indexing.strategies.fallback_strategy import FallbackParsingStrategy

        content = (
            "#!/bin/bash\n"
            "say() {\n"
            "  echo hello\n"
            "}\n"
            "say\n"
            "alias ll='ls -la'\n"
            "for f in *.sh; do echo $f; done\n"
        )
        strategy = FallbackParsingStrategy("shell")
        symbols, _ = strategy.parse_file("run.sh", content)
        # ``__file_scope__`` is the synthetic caller for top-level ``say``;
        # it is not a real function symbol.
        real = [k for k in symbols if not k.endswith("__file_scope__")]
        self.assertEqual(real, ["run.sh::say"])


class ShellSyntaxClassificationTests(unittest.TestCase):
    def test_shell_syntax_adapter_is_registered(self):
        from blindspot.adapters.language_syntax import get_syntax_for_file

        for ext in (".sh", ".bash", ".zsh"):
            self.assertEqual(get_syntax_for_file(f"x{ext}").name, "shell")

    def test_shell_command_vs_argument_classification(self):
        from blindspot.adapters.language_syntax import get_syntax_for_file

        syn = get_syntax_for_file("deploy.sh")
        self.assertEqual(syn.classify_usage("deploy", "deploy"), "function_call")
        self.assertEqual(syn.classify_usage("deploy arg", "deploy"), "function_call")
        self.assertEqual(syn.classify_usage("foo && deploy", "deploy"), "function_call")
        self.assertEqual(syn.classify_usage("source ./deploy.sh", "deploy"), "import")
        self.assertEqual(syn.classify_usage("echo deploy", "deploy"), "reference")
        self.assertIsNone(syn.classify_usage("# deploy", "deploy"))

    def test_shell_function_keyword_line_is_declaration(self):
        from blindspot.adapters.symbol_resolver import SymbolResolver

        self.assertTrue(SymbolResolver._is_symbol_declaration_line("deploy() {", "deploy"))
        self.assertTrue(SymbolResolver._is_symbol_declaration_line("function deploy {", "deploy"))
        self.assertFalse(SymbolResolver._is_symbol_declaration_line("deploy arg", "deploy"))


class ShellIndexIntegrationTests(unittest.TestCase):
    def test_shell_files_have_symbols_and_cross_file_callers(self):
        from blindspot.services.code_intelligence_service import CodeIntelligenceService
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService
        from blindspot.adapters.project_structure import get_project_structure

        tmp, ctx = _setup({
            "scripts/deploy.sh": (
                "#!/bin/bash\n"
                "util() {\n"
                "  echo util\n"
                "}\n"
                "deploy() {\n"
                "  util\n"
                "  echo done\n"
                "}\n"
            ),
            "scripts/main.sh": (
                "#!/bin/bash\n"
                "# deploy is documented here\n"
                "echo \"deploy\"\n"
                "deploy\n"
            ),
        })
        self.addCleanup(tmp.cleanup)
        ci = CodeIntelligenceService(ctx)
        summary = ci.analyze_file("scripts/deploy.sh")
        self.assertEqual(summary["language"], "shell")
        self.assertEqual(sorted(f["name"] for f in summary["functions"]), ["deploy", "util"])
        util = next(f for f in summary["functions"] if f["name"] == "util")
        self.assertEqual(util["called_by"], ["scripts/deploy.sh::deploy"])

        body = ci.get_symbol_body("scripts/deploy.sh", "util", compact=True)
        self.assertEqual(body["status"], "success")
        self.assertEqual((body["line"], body["end_line"]), (2, 4))

        refs = GenericIntelligenceService(ctx).find_references(
            "deploy", definition_file="scripts/deploy.sh",
        )
        files = {r["file"]: r for r in refs["references"]}
        self.assertEqual(set(files), {"scripts/main.sh"})
        # The comment and string mentions are not caller edges.
        self.assertEqual([u["line"] for u in files["scripts/main.sh"]["usages"]], [4])

        structure = get_project_structure(tmp.name)
        self.assertIn(".sh", structure.source_extensions)
        walked = {os.path.basename(p) for p, _ in structure.walk_source_files()}
        self.assertIn("deploy.sh", walked)

    def test_context_engine_impact_reports_shell_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService

        tmp, ctx = _setup({
            "scripts/deploy.sh": (
                "#!/bin/bash\n"
                "deploy() {\n"
                "  echo done\n"
                "}\n"
            ),
            "scripts/main.sh": (
                "#!/bin/bash\n"
                "deploy\n"
            ),
        })
        self.addCleanup(tmp.cleanup)
        result = ContextEngineService(ctx).get_context(
            target="scripts/deploy.sh", intent="impact", symbol="deploy",
            include_source=False,
        )
        self.assertEqual(result["confidence"], "high")
        self.assertEqual(
            [c["file"] for c in result["direct_callers"]], ["scripts/main.sh"]
        )

    def test_context_engine_tags_shell_index_callers_as_function_call(self):
        from blindspot.services.context_engine_service import ContextEngineService

        tmp, ctx = _setup({
            "scripts/deploy.sh": (
                "#!/bin/bash\n"
                "deploy() {\n"
                "  echo done\n"
                "}\n"
            ),
            "scripts/check_deploy.sh": (
                "#!/bin/bash\n"
                "function check() {\n"
                "  deploy arg\n"
                "}\n"
            ),
        })
        self.addCleanup(tmp.cleanup)
        result = ContextEngineService(ctx).get_context(
            target="scripts/deploy.sh", intent="impact", symbol="deploy",
            include_source=False,
        )
        callers = {
            c["file"]: c for c in result["direct_callers"]
            if c["file"] == "scripts/check_deploy.sh"
        }
        self.assertIn("scripts/check_deploy.sh", callers)
        caller = callers["scripts/check_deploy.sh"]
        self.assertEqual(caller["evidence_source"], "index")
        self.assertEqual(caller["strongest_usage"], "function_call")
        self.assertIn("function_call", caller["usage_types"])
        self.assertNotIn("method_call", caller["usage_types"])

    def test_shell_source_and_dot_imports_are_indexed(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        tmp, ctx = _setup({
            "scripts/lib.sh": "#!/bin/bash\nsay() {\n  echo hi\n}\n",
            "scripts/run.sh": (
                "#!/bin/bash\n"
                "source ./lib.sh\n"
                ". ./shared.sh\n"
                "say\n"
            ),
        })
        self.addCleanup(tmp.cleanup)
        result = GenericIntelligenceService(ctx).get_project_snapshot()
        graph = result["import_graph"]
        self.assertEqual(graph.get("scripts/run.sh"), ["./lib.sh", "./shared.sh"])


def info_symbols(symbols):
    return [
        (sid.split("::")[-1], sym)
        for sid, sym in symbols.items()
        if sym.type == "function"
    ]


if __name__ == "__main__":
    unittest.main()
