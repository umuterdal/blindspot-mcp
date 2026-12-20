import json
import os
import tempfile
import unittest


class SearchCompactTruncationTests(unittest.TestCase):
    """Compact search results must say how many entries were omitted."""

    def _ctx(self, base):
        class _L:
            def __init__(self):
                self.base_path = base
                self.settings = None
                self.file_count = 0
                self.index_manager = None

        class _R:
            def __init__(self):
                self.lifespan_context = _L()

        class _C:
            def __init__(self):
                self.request_context = _R()

        return _C()

    def test_compact_search_marks_truncated_results(self):
        from blindspot.server import _compact_response

        payload = {
            "status": "success",
            "results": [
                {
                    "file": f"src/module_{i}.py",
                    "line": i + 1,
                    "text": "def handler_" + str(i) + "():" + " " * 400,
                    "is_match": True,
                    "context": [],
                }
                for i in range(12)
            ],
            "pagination": {"total_matches": 12, "returned": 12, "has_more": False},
        }
        with tempfile.TemporaryDirectory() as tmp:
            compact = _compact_response("search_code", payload, self._ctx(tmp))
        self.assertIn("detail_file", compact)
        self.assertEqual(len(compact["results"]), 5)
        self.assertEqual(compact["results_shown"], 5)
        self.assertEqual(compact["results_total"], 12)
        self.assertTrue(compact.get("results_truncated"))


if __name__ == "__main__":
    unittest.main()
