import os
import tempfile
import unittest


class FallbackParsingStrategyTests(unittest.TestCase):
    """Regex symbol extraction for adapter-less fallback languages."""

    def test_swift_symbols_imports_and_edges(self):
        from blindspot.indexing.strategies.fallback_strategy import (
            FallbackParsingStrategy,
        )

        content = (
            "import Foundation\n"
            "\n"
            "class PricingService {\n"
            "    struct Tier {\n"
            "        let name: String\n"
            "    }\n"
            "    init() {\n"
            "    }\n"
            "    func rateFor(tier: Int) -> Double {\n"
            "        return helper(tier)\n"
            "    }\n"
            "}\n"
            "\n"
            "func total() -> Double {\n"
            "    return 1.0\n"
            "}\n"
        )
        symbols, file_info = FallbackParsingStrategy("swift").parse_file(
            "Sources/Svc.swift", content
        )
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}

        self.assertEqual(by_name["PricingService"].type, "class")
        self.assertEqual(by_name["PricingService"].line, 3)
        self.assertEqual(by_name["PricingService"].end_line, 12)
        self.assertEqual(by_name["Tier"].type, "struct")
        self.assertEqual(by_name["Tier"].line, 4)
        self.assertEqual(by_name["Tier"].end_line, 6)
        self.assertEqual(by_name["PricingService.init"].type, "constructor")
        self.assertEqual(by_name["PricingService.init"].line, 7)
        self.assertEqual(by_name["PricingService.init"].end_line, 8)
        self.assertEqual(by_name["PricingService.rateFor"].type, "method")
        self.assertEqual(by_name["PricingService.rateFor"].line, 9)
        self.assertEqual(by_name["PricingService.rateFor"].end_line, 11)
        self.assertIn("func rateFor", by_name["PricingService.rateFor"].signature)
        self.assertEqual(by_name["total"].type, "function")
        self.assertEqual(by_name["total"].line, 14)
        self.assertEqual(by_name["total"].end_line, 16)

        self.assertIn("Foundation", file_info.imports)
        self.assertEqual(file_info.symbols["classes"], ["PricingService", "Tier"])
        self.assertIn("PricingService.rateFor", file_info.symbols["methods"])
        self.assertIn("total", file_info.symbols["functions"])

        pending = {(c.split("::")[-1], t) for c, t in file_info.pending_calls}
        self.assertIn(("PricingService.rateFor", "helper"), pending)

    def test_lua_symbols_imports_and_edges(self):
        from blindspot.indexing.strategies.fallback_strategy import (
            FallbackParsingStrategy,
        )

        content = (
            'local json = require("json")\n'
            "local M = {}\n"
            "function M.rate(x)\n"
            "    return x * 2\n"
            "end\n"
            "local function helper(y)\n"
            "    return y + 1\n"
            "end\n"
            "M.compute = function(z)\n"
            "    return M.rate(z) + helper(z)\n"
            "end\n"
        )
        symbols, file_info = FallbackParsingStrategy("lua").parse_file(
            "lua/pricing.lua", content
        )
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}

        self.assertEqual(by_name["M.rate"].type, "method")
        self.assertEqual(by_name["M.rate"].line, 3)
        self.assertEqual(by_name["M.rate"].end_line, 5)
        self.assertEqual(by_name["helper"].type, "function")
        self.assertEqual(by_name["helper"].line, 6)
        self.assertEqual(by_name["helper"].end_line, 8)
        self.assertEqual(by_name["M.compute"].type, "method")
        self.assertEqual(by_name["M.compute"].line, 9)
        self.assertEqual(by_name["M.compute"].end_line, 11)

        self.assertIn("json", file_info.imports)
        self.assertIn("M.rate", file_info.symbols["methods"])
        self.assertIn("helper", file_info.symbols["functions"])

        pending = {(c.split("::")[-1], t) for c, t in file_info.pending_calls}
        self.assertIn(("M.compute", "rate"), pending)
        self.assertIn(("M.compute", "helper"), pending)

    def test_scala_symbols_and_methods(self):
        from blindspot.indexing.strategies.fallback_strategy import (
            FallbackParsingStrategy,
        )

        content = (
            "import scala.collection.mutable\n"
            "\n"
            "class PricingService {\n"
            "  def rateFor(tier: Int): Double = {\n"
            "    val base = tier * 1.5\n"
            "    helper(base)\n"
            "  }\n"
            "}\n"
            "\n"
            "object Utils {\n"
            "  def clamp(x: Int): Int = x\n"
            "}\n"
        )
        symbols, file_info = FallbackParsingStrategy("scala").parse_file(
            "src/PricingService.scala", content
        )
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}

        self.assertEqual(by_name["PricingService"].type, "class")
        self.assertEqual(by_name["PricingService"].line, 3)
        self.assertEqual(by_name["PricingService"].end_line, 8)
        self.assertEqual(by_name["PricingService.rateFor"].type, "method")
        self.assertEqual(by_name["PricingService.rateFor"].line, 4)
        self.assertEqual(by_name["PricingService.rateFor"].end_line, 7)
        self.assertEqual(by_name["Utils"].type, "class")
        self.assertEqual(by_name["Utils.clamp"].type, "method")
        self.assertEqual(by_name["Utils.clamp"].line, 11)

        self.assertIn("scala.collection.mutable", file_info.imports)
        pending = {(c.split("::")[-1], t) for c, t in file_info.pending_calls}
        self.assertIn(("PricingService.rateFor", "helper"), pending)

    def test_haskell_module_data_and_functions(self):
        from blindspot.indexing.strategies.fallback_strategy import (
            FallbackParsingStrategy,
        )

        content = (
            "module Pricing.Service where\n"
            "\n"
            "import Data.List\n"
            "\n"
            "data Tier = Basic | Premium\n"
            "\n"
            "foo :: Int -> Int\n"
            "foo x = helper x + 1\n"
            "\n"
            "bar y = y * 2\n"
        )
        symbols, file_info = FallbackParsingStrategy("haskell").parse_file(
            "src/Pricing.hs", content
        )
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}

        self.assertEqual(by_name["Pricing.Service"].type, "module")
        self.assertEqual(by_name["Pricing.Service"].line, 1)
        self.assertEqual(by_name["Tier"].type, "class")
        self.assertEqual(by_name["Tier"].line, 5)
        self.assertEqual(by_name["foo"].type, "function")
        self.assertEqual(by_name["foo"].line, 7)
        self.assertEqual(by_name["foo"].end_line, 8)
        self.assertEqual(by_name["bar"].type, "function")
        self.assertEqual(by_name["bar"].line, 10)

        self.assertIn("Data.List", file_info.imports)
        self.assertIn("foo", file_info.symbols["functions"])
        self.assertIn("bar", file_info.symbols["functions"])

    def test_unknown_language_returns_empty_symbols(self):
        from blindspot.indexing.strategies.fallback_strategy import (
            FallbackParsingStrategy,
        )

        symbols, file_info = FallbackParsingStrategy("unknown").parse_file(
            "notes/data.xyz", "alpha\nbeta\n"
        )
        self.assertEqual(symbols, {})
        self.assertEqual(file_info.language, "unknown")
        self.assertEqual(file_info.line_count, 2)
        self.assertEqual(file_info.symbols["functions"], [])
        self.assertEqual(file_info.symbols["classes"], [])
        self.assertEqual(file_info.symbols["methods"], [])

    def test_swift_project_builds_index_symbols(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: swift\n")
            os.makedirs(os.path.join(tmp, "Sources"), exist_ok=True)
            with open(
                os.path.join(tmp, "Sources", "Svc.swift"), "w", encoding="utf-8"
            ) as f:
                f.write(
                    "import Foundation\n"
                    "class PricingService {\n"
                    "    func rateFor(tier: Int) -> Double {\n"
                    "        return 1.0\n"
                    "    }\n"
                    "}\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            stats = mgr.get_index_stats()
        self.assertGreater(stats["total_symbols"], 0)
        self.assertIn("swift", stats["languages"])


if __name__ == "__main__":
    unittest.main()
