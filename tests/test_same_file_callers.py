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


class SameFileCallersTests(unittest.TestCase):
    """Same-file callers are excluded from direct_callers but must stay visible."""

    def _setup(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = os.path.join(tmp.name, "src")
        os.makedirs(src)
        with open(os.path.join(src, "pricing.py"), "w", encoding="utf-8") as f:
            f.write(
                "class Pricing:\n"
                "    def rate(self, x):\n"
                "        return x * 2\n"
                "    def total(self, x):\n"
                "        return self.rate(x)\n"
                "    def both(self, x):\n"
                "        return self.rate(x) + self.total(x)\n"
            )
        with open(os.path.join(src, "checkout.py"), "w", encoding="utf-8") as f:
            f.write(
                "from src.pricing import Pricing\n"
                "def run():\n"
                "    return Pricing().rate(3)\n"
            )
        ctx = _Ctx._C(tmp.name)
        ProjectManagementService(ctx).initialize_project(tmp.name)
        IndexManagementService(ctx).rebuild_deep_index()
        return ctx

    def test_same_file_callers_surfaced_in_symbol_context(self):
        from blindspot.services.context_engine_service import ContextEngineService

        result = ContextEngineService(self._setup()).get_context(
            target="src/pricing.py", intent="before_edit", symbol="rate",
            owner="Pricing", include_source=False,
        )
        sc = result["symbol_context"]
        self.assertEqual(sc["same_file_callers"], ["Pricing.both", "Pricing.total"])
        self.assertEqual(sc["same_file_callers_total"], 2)
        self.assertIn("src/pricing.py::Pricing.total", sc["called_by"])
        # Cross-file direct_callers stay scoped to other files.
        self.assertEqual([c["file"] for c in result["direct_callers"]], ["src/checkout.py"])

    def test_same_file_callers_absent_when_none(self):
        from blindspot.services.context_engine_service import ContextEngineService

        result = ContextEngineService(self._setup()).get_context(
            target="src/checkout.py", intent="before_edit", symbol="run",
            include_source=False,
        )
        self.assertNotIn("same_file_callers", result["symbol_context"])

    def test_compact_envelope_preserves_same_file_callers(self):
        from blindspot.server import _compact_response

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        payload = {
            "status": "success",
            "symbol_context": {
                "found": True,
                "symbol": "rate",
                "called_by": ["src/pricing.py::Pricing.total"],
                "same_file_callers": ["Pricing.total"],
                "same_file_callers_total": 1,
            },
            "padding": "x" * 4000,
        }
        compact = _compact_response("get_context", payload, _Ctx._C(tmp.name))
        self.assertIn("detail_file", compact)
        self.assertEqual(compact["symbol_context"]["same_file_callers"], ["Pricing.total"])
        self.assertEqual(compact["symbol_context"]["same_file_callers_total"], 1)

    def test_rename_plan_mentions_same_file_callers(self):
        from blindspot.services.context_engine_service import ContextEngineService

        result = ContextEngineService(self._setup()).get_context(
            target="src/pricing.py", intent="before_edit", symbol="rate",
            owner="Pricing", change_type="rename", include_source=False,
        )
        steps = " ".join(result["edit_plan"]["steps"])
        self.assertIn("same-file callers", steps.lower())
        self.assertIn("Pricing.total", steps)

    def test_modify_plan_does_not_add_same_file_step(self):
        from blindspot.services.context_engine_service import ContextEngineService

        result = ContextEngineService(self._setup()).get_context(
            target="src/pricing.py", intent="before_edit", symbol="rate",
            owner="Pricing", change_type="modify", include_source=False,
        )
        steps = " ".join(result["edit_plan"]["steps"])
        self.assertNotIn("same-file callers", steps.lower())


if __name__ == "__main__":
    unittest.main()
