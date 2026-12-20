import json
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


class CompactEnvelopeSizingTests(unittest.TestCase):
    """Oversized get_context responses must shrink, not just set detail_file."""

    def _compact(self, payload):
        from blindspot.server import _compact_response

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return _compact_response("get_context", payload, _Ctx._C(tmp.name))

    def _payload(self, **overrides):
        payload = {
            "status": "success",
            "intent": "before_edit",
            "change_type": "modify",
            "target": {"file_path": "a.py", "symbol": "run", "canonical_symbol": "C.run"},
            "overview": "x" * 800,
            "direct_callers": [{"file": f"f{i}.py", "count": i} for i in range(40)],
            "indirect_dependents": [{"file": f"d{i}.py"} for i in range(30)],
            "related_files": [f"r{i}.py" for i in range(50)],
            "related_file_reasons": [{"file": f"r{i}.py", "role": "direct_caller"} for i in range(50)],
            "relationship_buckets": {
                "certain": [f"c{i}.py" for i in range(50)],
                "probable": [],
                "inferred": [],
            },
            "edit_plan": {"steps": ["s"], "touch_files": [f"t{i}.py" for i in range(30)]},
            "symbol_context": {
                "found": True,
                "symbol": "run",
                "callers": [{"file": f"sc{i}.py", "count": 1} for i in range(12)],
            },
            "missing_context": [],
        }
        payload.update(overrides)
        return payload

    def test_large_collections_are_bounded_with_totals(self):
        payload = self._payload()
        compact = self._compact(payload)
        self.assertIn("detail_file", compact)
        self.assertLess(len(json.dumps(compact)), len(json.dumps(payload)))
        self.assertEqual(len(compact["direct_callers"]), 5)
        self.assertEqual(compact["direct_callers_total"], 40)
        self.assertTrue(compact["direct_callers_truncated"])
        self.assertEqual(len(compact["indirect_dependents"]), 5)
        self.assertEqual(compact["indirect_dependents_total"], 30)
        self.assertEqual(len(compact["related_files"]), 20)
        self.assertEqual(compact["related_files_total"], 50)
        self.assertEqual(len(compact["related_file_reasons"]), 10)
        self.assertEqual(compact["related_file_reasons_total"], 50)
        self.assertEqual(len(compact["relationship_buckets"]["certain"]), 20)
        self.assertTrue(compact["relationship_buckets_truncated"])
        self.assertEqual(len(compact["edit_plan"]["touch_files"]), 10)
        self.assertEqual(compact["edit_plan"]["touch_files_total"], 30)
        self.assertEqual(len(compact["symbol_context"]["callers"]), 5)
        self.assertEqual(compact["symbol_context"]["callers_total"], 12)
        self.assertTrue(compact["symbol_context"]["callers_truncated"])

    def test_small_collections_are_untouched(self):
        payload = self._payload(
            direct_callers=[{"file": "a.py"}],
            indirect_dependents=[],
            related_files=["a.py"],
            related_file_reasons=[{"file": "a.py"}],
            relationship_buckets={"certain": ["a.py"], "probable": [], "inferred": []},
            edit_plan={"steps": ["s"], "touch_files": ["a.py"]},
        )
        compact = self._compact(payload)
        self.assertEqual(compact["direct_callers"], [{"file": "a.py"}])
        self.assertNotIn("direct_callers_total", compact)
        self.assertNotIn("relationship_buckets_truncated", compact)
        self.assertEqual(compact["edit_plan"]["touch_files"], ["a.py"])

    def test_needs_target_candidates_are_bounded(self):
        payload = {
            "status": "needs_target",
            "message": "No indexed symbol matched",
            "query": "x" * 4000,
            "query_candidates": [
                {"symbol_id": f"s{i}", "file": f"f{i}.py", "short_name": f"sym{i}", "score": 1.0}
                for i in range(20)
            ],
        }
        compact = self._compact(payload)
        self.assertIn("detail_file", compact)
        self.assertEqual(len(compact["query_candidates"]), 5)
        self.assertEqual(compact["query_candidates_total"], 20)
        self.assertTrue(compact["query_candidates_truncated"])
        self.assertLess(len(json.dumps(compact)), len(json.dumps(payload)))

    def test_long_preview_lines_are_clipped(self):
        from blindspot.server import _compact_response

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        payload = {
            "status": "success",
            "symbol_name": "run",
            "code": "x" * 5000 + "\ny = 2",
            "docstring": "d" * 4000,
        }
        compact = _compact_response("get_symbol_body", payload, _Ctx._C(tmp.name))
        self.assertTrue(compact.get("truncated"))
        self.assertTrue(compact["code_lines_preview"][0].endswith("..."))
        self.assertLess(len(compact["docstring"]), 700)
        self.assertTrue(compact.get("docstring_truncated"))
        self.assertLess(len(json.dumps(compact)), len(json.dumps(payload)))


if __name__ == "__main__":
    unittest.main()
