import os
import tempfile
import unittest
from unittest.mock import patch


class ScaledRRFBlendTests(unittest.TestCase):
    """Fused BM25+embedding scores must stay on the BM25 magnitude scale."""

    def test_blend_preserves_bm25_scale_and_ranks(self):
        from blindspot.indexing.sqlite_index_manager import _rrf_blend

        bm25 = [("a", 1.5), ("b", 1.0), ("c", 0.8)]
        emb = [("b", 0.9), ("a", 0.85), ("d", 0.7)]
        out = _rrf_blend(bm25, emb, limit=10)
        scores = dict(out)
        # Order: strong lexical+embedding hits first, embedding-only last.
        self.assertEqual(out[0][0], "a")
        self.assertEqual(out[1][0], "b")
        # Scale must remain near BM25 magnitudes (not ~0.02 like raw RRF).
        self.assertAlmostEqual(scores["a"], 1.85, places=2)
        self.assertGreater(scores["a"], 0.5)
        self.assertEqual(out[-1][0], "d")

    def test_embeddings_enabled_query_still_resolves_target(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService
        from blindspot.indexing import get_index_manager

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
            with open(os.path.join(tmp, "orders.py"), "w", encoding="utf-8") as f:
                f.write(
                    "class OrderService:\n"
                    "    def total_for(self, order_id):\n"
                    "        return 0\n"
                )
            ctx = _C(tmp)
            ProjectManagementService(ctx).initialize_project(tmp)
            IndexManagementService(ctx).rebuild_deep_index()
            mgr = get_index_manager()
            fake_emb = [("orders.py::OrderService.total_for", 0.95)]
            with patch(
                "blindspot.indexing.embedding_index.query_embeddings",
                return_value=fake_emb,
            ):
                resolved = ContextEngineService(ctx)._resolve_query_to_target("total_for")
        self.assertIsNotNone(resolved, "Embedding-enabled query must not fall through to needs_target")
        self.assertEqual(resolved["target"], "orders.py")
        self.assertEqual(resolved["symbol"], "total_for")


if __name__ == "__main__":
    unittest.main()
