import os
import tempfile
import time
import unittest


class ConfigCacheTests(unittest.TestCase):
    """Edited .blindspot.yaml must be picked up without clearing the cache."""

    def test_get_config_reloads_when_file_changes(self):
        from blindspot.config import get_config

        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, ".blindspot.yaml")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write("language: python\n")
            first = get_config(tmp)
            self.assertEqual(first.language, "python")

            with open(cfg, "w", encoding="utf-8") as f:
                f.write("language: php\nexclude_dirs:\n  - vendor\n")
            # Force a distinct mtime even on coarse filesystems.
            stat = os.stat(cfg)
            os.utime(cfg, (stat.st_atime, stat.st_mtime + 5))

            second = get_config(tmp)
            self.assertEqual(second.language, "php")
            self.assertIn("vendor", second.exclude_dirs)

    def test_get_config_cached_when_unchanged(self):
        from blindspot.config import get_config

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: go\n")
            self.assertIs(get_config(tmp), get_config(tmp))


class RequestScopedSettingsTests(unittest.TestCase):
    """A Mcp-Project-Path header project must get its own settings object."""

    def test_settings_follow_request_project_path(self):
        from blindspot.request_context import RequestContextManager
        from blindspot.services.base_service import BaseService

        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "a")
            b = os.path.join(tmp, "b")
            os.makedirs(a)
            os.makedirs(b)

            class _L:
                base_path = a
                settings = None
                file_count = 0
                index_manager = None

            class _R:
                lifespan_context = _L()

            class _C:
                request_context = _R()

            class _Svc(BaseService):
                pass

            svc = _Svc(_C())
            self.assertIsNone(svc.settings)
            with RequestContextManager(b):
                self.assertEqual(svc.base_path, b)
                settings_a = svc.settings
                settings_a2 = svc.settings
                self.assertIs(settings_a, settings_a2)
                self.assertEqual(settings_a.base_path, b)


class BuiltEpochFreshnessTests(unittest.TestCase):
    """A precise built_epoch must detect same-second edits (no +1s slack)."""

    def test_same_second_edit_marked_stale(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            project = os.path.join(tmp, "proj")
            os.makedirs(project)
            with open(os.path.join(project, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            src = os.path.join(project, "service.py")
            with open(src, "w", encoding="utf-8") as f:
                f.write("def helper():\n    return 1\n")
            mgr = SQLiteIndexManager()
            mgr.set_project_path(project)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            mgr._is_loaded = True

            # Simulate an edit landing a fraction of a second after build.
            build_epoch = os.path.getmtime(src) - 0.25
            with mgr.store.connect() as conn:
                meta = mgr.store.get_metadata(conn, "index_metadata")
                meta["built_epoch"] = build_epoch
                mgr.store.set_metadata(conn, "index_metadata", meta)
            mgr._freshness_cache = None

            result = mgr.get_index_freshness(focus_files=["service.py"])
            self.assertEqual(result["status"], "stale")
            self.assertIn("service.py", result["examples"])


if __name__ == "__main__":
    unittest.main()
