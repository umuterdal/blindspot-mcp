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


class TypeScriptFallbackInferenceTests(unittest.TestCase):
    """`const svc = p ?? new Svc()` and ternaries resolve receiver types."""

    def _setup(self, files):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = os.path.join(tmp.name, "src")
        os.makedirs(src)
        for rel, content in files.items():
            with open(os.path.join(tmp.name, rel), "w", encoding="utf-8") as f:
                f.write(content)
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx

    def _files(self, extra):
        files = {
            "src/pricing.ts": (
                "export class Pricing {\n"
                "  rate(x: number): number { return x * 2; }\n"
                "}\n"
            ),
        }
        files.update(extra)
        return files

    def test_nullish_coalescing_and_optional_chain(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        ctx = self._setup(self._files({
            "src/a.ts": (
                "import { Pricing } from './pricing';\n"
                "export function run(p?: Pricing) {\n"
                "  const svc = p ?? new Pricing();\n"
                "  return svc?.rate(1);\n"
                "}\n"
            ),
        }))
        refs = GenericIntelligenceService(ctx).find_references(
            "rate", definition_file="src/pricing.ts", owner="Pricing",
        )
        self.assertEqual([r["file"] for r in refs["references"]], ["src/a.ts"])

    def test_ternary_fallback(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        ctx = self._setup(self._files({
            "src/b.ts": (
                "import { Pricing } from './pricing';\n"
                "export function run(p?: Pricing) {\n"
                "  const svc = p ? p : new Pricing();\n"
                "  return svc.rate(1);\n"
                "}\n"
            ),
        }))
        refs = GenericIntelligenceService(ctx).find_references(
            "rate", definition_file="src/pricing.ts", owner="Pricing",
        )
        self.assertEqual([r["file"] for r in refs["references"]], ["src/b.ts"])

    def test_mismatched_branches_do_not_infer(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        ctx = self._setup(self._files({
            "src/bad.ts": (
                "import { Pricing } from './pricing';\n"
                "export class Other { rate(x: number): number { return 1; } }\n"
                "export function run(p?: Pricing) {\n"
                "  const svc = p ?? new Other();\n"
                "  return svc.rate(1);\n"
                "}\n"
            ),
        }))
        refs = GenericIntelligenceService(ctx).find_references(
            "rate", definition_file="src/pricing.ts", owner="Pricing",
        )
        self.assertNotIn("src/bad.ts", {r["file"] for r in refs["references"]})

    def test_logical_or_fallback(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        ctx = self._setup(self._files({
            "src/c.ts": (
                "import { Pricing } from './pricing';\n"
                "export function run(p?: Pricing) {\n"
                "  const svc = p || new Pricing();\n"
                "  return svc.rate(1);\n"
                "}\n"
            ),
        }))
        refs = GenericIntelligenceService(ctx).find_references(
            "rate", definition_file="src/pricing.ts", owner="Pricing",
        )
        self.assertEqual([r["file"] for r in refs["references"]], ["src/c.ts"])

    def test_javascript_fallback_forms(self):
        from blindspot.services.generic_intelligence_service import GenericIntelligenceService

        ctx = self._setup({
            "src/pricing.js": (
                "export class Pricing {\n"
                "  rate(x) { return x * 2; }\n"
                "}\n"
            ),
            "src/a.js": (
                "import { Pricing } from './pricing';\n"
                "export function run(p) {\n"
                "  const svc = p ?? new Pricing();\n"
                "  return svc?.rate(1);\n"
                "}\n"
            ),
            "src/b.js": (
                "import { Pricing } from './pricing';\n"
                "export function run2(p) {\n"
                "  const svc = p ? p : new Pricing();\n"
                "  return svc.rate(1);\n"
                "}\n"
            ),
            "src/bad.js": (
                "import { Pricing } from './pricing';\n"
                "export function runBad(p) {\n"
                "  const svc = p ?? new Other();\n"
                "  return svc.rate(1);\n"
                "}\n"
            ),
        })
        refs = GenericIntelligenceService(ctx).find_references(
            "rate", definition_file="src/pricing.js", owner="Pricing",
        )
        self.assertEqual(sorted(r["file"] for r in refs["references"]), ["src/a.js", "src/b.js"])


if __name__ == "__main__":
    unittest.main()
