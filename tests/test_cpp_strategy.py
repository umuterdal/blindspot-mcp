import os
import sqlite3
import tempfile
import unittest


class CParsingStrategyTests(unittest.TestCase):
    """C/C++ parsing brings C/C++ repos to parity with other strategies."""

    def test_cpp_symbols_and_call_edges(self):
        from blindspot.indexing.strategies.cpp_strategy import CParsingStrategy

        strategy = CParsingStrategy()
        content = (
            "#include \"pricing.hpp\"\n"
            "#include <vector>\n"
            "struct Node { int v; };\n"
            "enum Color { RED, BLUE };\n"
            "int calc(int x) { return helper(x) + x; }\n"
            "class PricingService {\n"
            "public:\n"
            "    double rateFor(int tier) const {\n"
            "        return helper(tier);\n"
            "    }\n"
            "    void reset() { rateFor(0); }\n"
            "};\n"
            "double PricingService::other(int x) {\n"
            "    PricingService p;\n"
            "    return p.rateFor(x);\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("svc.cpp", content)
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}

        self.assertEqual(by_name["PricingService"].type, "class")
        self.assertEqual(by_name["PricingService.rateFor"].type, "method")
        self.assertEqual(by_name["PricingService.reset"].type, "method")
        self.assertEqual(by_name["PricingService.other"].type, "method")
        self.assertIsNotNone(by_name["PricingService.rateFor"].end_line)
        self.assertGreater(by_name["PricingService.rateFor"].end_line, by_name["PricingService.rateFor"].line)
        self.assertEqual(by_name["calc"].type, "function")
        self.assertIn("pricing.hpp", file_info.imports)

        pending = {(c.split("::")[-1], t) for c, t in file_info.pending_calls}
        self.assertIn(("PricingService.reset", "PricingService.rateFor"), pending)
        self.assertIn(("PricingService.other", "PricingService.rateFor"), pending)
        self.assertIn(("calc", "helper"), pending)

    def test_cross_file_cpp_refs(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: cpp\n")
            with open(os.path.join(tmp, "pricing.hpp"), "w", encoding="utf-8") as f:
                f.write(
                    "class PricingService {\n"
                    "public:\n"
                    "    double rateFor(int tier) const;\n"
                    "};\n"
                )
            with open(os.path.join(tmp, "pricing.cpp"), "w", encoding="utf-8") as f:
                f.write(
                    "#include \"pricing.hpp\"\n"
                    "double PricingService::rateFor(int tier) const { return tier * 1.5; }\n"
                )
            with open(os.path.join(tmp, "checkout.cpp"), "w", encoding="utf-8") as f:
                f.write(
                    "#include \"pricing.hpp\"\n"
                    "double total() { PricingService p; return p.rateFor(2); }\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                refs = conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                ).fetchall()
        pairs = {(r[0].split("::")[-1], r[1].split("::")[-1]) for r in refs}
        self.assertIn(("total", "PricingService.rateFor"), pairs)
        self.assertTrue(
            any(caller.endswith("total") and called.endswith("rateFor") for caller, called in pairs),
            pairs,
        )

    def test_c_header_prototype_and_definition(self):
        from blindspot.indexing.strategies.cpp_strategy import CParsingStrategy

        symbols, file_info = CParsingStrategy().parse_file(
            "util.h",
            "#ifndef UTIL_H\n#define UTIL_H\nint sum(int a, int b);\nchar *name_of(int id);\n#endif\n",
        )
        names = {k.split("::")[-1] for k in symbols}
        self.assertIn("sum", names)
        self.assertIn("name_of", names)

    def test_c_project_detected_without_manifest(self):
        from blindspot.adapters.project_structure import get_project_structure

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "main.c"), "w", encoding="utf-8") as f:
                f.write("int calc(int x) { return x + 1; }\n")
            with open(os.path.join(tmp, "util.h"), "w", encoding="utf-8") as f:
                f.write("int calc(int x);\n")
            structure = get_project_structure(tmp)
            source_names = {os.path.basename(p) for p, _ in structure.walk_source_files()}
        self.assertEqual(structure.language, "c")
        self.assertIn("main.c", source_names)
        self.assertIn("util.h", source_names)


if __name__ == "__main__":
    unittest.main()
