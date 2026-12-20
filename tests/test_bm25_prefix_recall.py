import os
import shutil
import tempfile
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "python_ambiguous_method"


class BM25PrefixRecallTests(unittest.TestCase):
    """Inflected/truncated query terms should still recall indexed symbols."""

    def _service(self):
        from blindspot.services.project_management_service import ProjectManagementService
        from blindspot.services.index_management_service import IndexManagementService
        from blindspot.services.context_engine_service import ContextEngineService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = os.path.join(tmp.name, "repo")
        shutil.copytree(FIXTURE, repo)

        class _L:
            base_path = ""
            settings = None
            file_count = 0
            index_manager = None

        class _R:
            lifespan_context = _L()

        class _C:
            request_context = _R()

        ctx = _C()
        ProjectManagementService(ctx).initialize_project(repo)
        IndexManagementService(ctx).rebuild_deep_index()
        return ContextEngineService(ctx)

    def test_plural_and_inflected_terms_recall(self):
        svc = self._service()
        for query, expected in (
            ("orders", "place_order"),
            ("registered", "register_user"),
            ("placeorders", "place_order"),
        ):
            with self.subTest(query=query):
                hits = svc._list_query_candidates(query)
                self.assertTrue(hits, query)
                names = [h["short_name"] for h in hits[:5]]
                self.assertTrue(
                    any(expected in name for name in names), (query, names)
                )

    def test_exact_matches_keep_their_lead(self):
        svc = self._service()
        hits = svc._list_query_candidates("save")
        self.assertEqual({h["short_name"] for h in hits[:2]}, {"User.save", "Order.save"})

    def test_nonsense_query_still_returns_nothing(self):
        svc = self._service()
        self.assertEqual(svc._list_query_candidates("zzzzqqq"), [])


if __name__ == "__main__":
    unittest.main()
