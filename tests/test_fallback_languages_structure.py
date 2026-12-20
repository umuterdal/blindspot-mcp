import os
import tempfile
import unittest


def _write(root, rel, content):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(content)


class FallbackLanguageStructureTests(unittest.TestCase):
    def test_lua_project_detected_and_walked(self):
        from blindspot.adapters.project_structure import get_project_structure

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, "lua/pricing.lua", "function rate()\n  return 1\nend\n")
        _write(tmp.name, "lua/order.lua", "function total()\n  return 2\nend\n")

        structure = get_project_structure(tmp.name)
        self.assertEqual(structure.language, "lua")
        self.assertIn(".lua", structure.source_extensions)
        walked = {os.path.basename(p) for p, _ in structure.walk_source_files()}
        self.assertEqual(walked, {"pricing.lua", "order.lua"})

    def test_haskell_project_detected_and_walked(self):
        from blindspot.adapters.project_structure import get_project_structure

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(tmp.name, "src/Pricing.hs", "rate :: Int\nrate = 1\n")
        _write(tmp.name, "src/Order.hs", "total :: Int\ntotal = 2\n")

        structure = get_project_structure(tmp.name)
        self.assertEqual(structure.language, "haskell")
        self.assertIn(".hs", structure.source_extensions)
        walked = {os.path.basename(p) for p, _ in structure.walk_source_files()}
        self.assertEqual(walked, {"Pricing.hs", "Order.hs"})

    def test_scala_project_detected_and_walked(self):
        from blindspot.adapters.project_structure import get_project_structure

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _write(
            tmp.name,
            "src/Pricing.scala",
            "object Pricing {\n  def rate(): Int = 1\n}\n",
        )

        structure = get_project_structure(tmp.name)
        self.assertEqual(structure.language, "scala")
        self.assertIn(".scala", structure.source_extensions)
        walked = {os.path.basename(p) for p, _ in structure.walk_source_files()}
        self.assertEqual(walked, {"Pricing.scala"})


if __name__ == "__main__":
    unittest.main()
