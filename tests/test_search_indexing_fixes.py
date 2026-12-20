"""Regression tests for BM25 tokenization, glob semantics, file filtering,
and embedding backend caching (search audit fixes)."""

import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class TokenizationTests(unittest.TestCase):
    def test_unicode_camel_case_is_split(self):
        from blindspot.indexing.search_index import tokenize

        self.assertEqual(tokenize("SiparişController"), ["sipariş", "controller"])
        self.assertEqual(tokenize("ÖdemeService"), ["ödeme", "service"])
        self.assertEqual(tokenize("ödemeAl"), ["ödeme", "al"])
        self.assertEqual(tokenize("Günlükçü"), ["günlükçü"])
        self.assertEqual(tokenize("HTTPServer"), ["http", "server"])

    def test_stopword_only_query_falls_back(self):
        from blindspot.indexing.search_index import tokenize

        self.assertEqual(tokenize("get"), ["get"])
        self.assertEqual(tokenize("init"), ["init"])
        # Mixed query still drops stopwords when real terms exist.
        self.assertEqual(tokenize("get user"), ["user"])

    def test_embedded_unicode_camel_query_matches(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            with open(os.path.join(tmp, "siparis.py"), "w", encoding="utf-8") as f:
                f.write(
                    "class SiparişController:\n"
                    "    def get(self, siparis_id):\n"
                    "        return siparis_id\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))

            hits = mgr.search_symbols("sipariş controller", limit=10)
            self.assertTrue(hits, "Unicode camelCase class query returned no hits")
            self.assertTrue(
                any("SiparişController" in (h.get("short_name") or "") for h in hits),
                hits,
            )

            hits = mgr.search_symbols("get", limit=10)
            self.assertTrue(
                any((h.get("short_name") or "").split(".")[-1] == "get" for h in hits),
                "stopword-named method 'get' not findable",
            )

    def test_path_tokens_all_indexed(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: python\n")
            os.makedirs(os.path.join(tmp, "app"))
            with open(os.path.join(tmp, "app", "user_service.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def alpha():\n"
                    "    return 1\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            hits = mgr.search_symbols("user", limit=10)
            self.assertTrue(hits, "path token 'user' in app/user_service.py not indexed")
            self.assertTrue(
                any(h.get("file") == "app/user_service.py" for h in hits), hits
            )


class GlobSemanticsTests(unittest.TestCase):
    FILES = [
        "main.py",
        "src/app.py",
        "src/sub/deep.py",
        "src/README.md",
        "other/app.py",
        "file_1.py",
        "FileA.py",
    ]

    def test_glob_utils_patterns(self):
        from blindspot.indexing.glob_utils import match_paths

        self.assertEqual(match_paths(self.FILES, "*"), self.FILES)
        self.assertEqual(
            match_paths(self.FILES, "*.py"),
            ["main.py", "src/app.py", "src/sub/deep.py", "other/app.py", "file_1.py", "FileA.py"],
        )
        self.assertEqual(match_paths(self.FILES, "src/*.py"), ["src/app.py"])
        self.assertEqual(
            match_paths(self.FILES, "**/*.py"),
            ["main.py", "src/app.py", "src/sub/deep.py", "other/app.py", "file_1.py", "FileA.py"],
        )
        self.assertEqual(match_paths(self.FILES, "./src/*.py"), ["src/app.py"])
        self.assertEqual(match_paths(self.FILES, "src/**/*.py"), ["src/app.py", "src/sub/deep.py"])
        self.assertEqual(match_paths(self.FILES, "file_[0-9].py"), ["file_1.py"])
        self.assertEqual(match_paths(self.FILES, "**/src/*.py"), ["src/app.py"])
        self.assertEqual(match_paths(self.FILES, "src/*.{py,md}"), ["src/app.py", "src/README.md"])
        self.assertEqual(match_paths(self.FILES, "*.md"), ["src/README.md"])
        # Case-insensitive fallback when no exact match exists.
        self.assertEqual(match_paths(self.FILES, "filea.py"), ["FileA.py"])

    def test_case_class_on_basename(self):
        from blindspot.indexing.glob_utils import match_paths

        # Exact match on FileA.py via class; root-only lowercase 'f'... no,
        # class [A-Z]*.py matches FileA.py and case-fallback only if empty.
        hits = match_paths(self.FILES, "[A-Z]*.py")
        self.assertIn("FileA.py", hits)

    def test_shallow_and_sqlite_managers_agree(self):
        from blindspot.indexing.shallow_index_manager import ShallowIndexManager
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        shallow = ShallowIndexManager()
        shallow._file_list = list(self.FILES)

        sqlite = SQLiteIndexManager()
        sqlite._shallow_file_list = list(self.FILES)

        for pattern in (
            "*", "*.py", "src/*.py", "**/*.py", "./src/*.py",
            "[A-Z]*.py", "file_[0-9].py", "src/**/*.py",
        ):
            a = shallow.find_files(pattern)
            b = sqlite.find_files(pattern)
            self.assertEqual(a, b, f"managers differ for {pattern!r}: {a} vs {b}")
            self.assertEqual(a, self._expected(pattern), f"pattern {pattern!r}")

    @classmethod
    def _expected(cls, pattern):
        from blindspot.indexing.glob_utils import match_paths
        return match_paths(cls.FILES, pattern)


class FileFilterTests(unittest.TestCase):
    def test_directory_patterns_fnmatch(self):
        from blindspot.utils.file_filter import FileFilter

        ff = FileFilter(["*.egg-info", "build-*", "src/generated"])
        self.assertTrue(ff.should_exclude_directory("pkg.egg-info"))
        self.assertTrue(ff.should_exclude_directory("build-linux"))
        self.assertTrue(ff.should_exclude_directory("generated", "src/generated"))
        self.assertTrue(ff.should_exclude_directory("generated", "a/src/generated"))
        self.assertFalse(ff.should_exclude_directory("generated", "other/generated"))
        self.assertFalse(ff.should_exclude_directory("src"))
        self.assertTrue(ff.should_exclude_directory(".hidden"))
        self.assertFalse(ff.should_exclude_directory("src", "src"))

    def test_symlink_escape_excluded(self):
        from blindspot.utils.file_filter import FileFilter

        with tempfile.TemporaryDirectory() as project, tempfile.TemporaryDirectory() as outside:
            outside_file = os.path.join(outside, "secret.py")
            with open(outside_file, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            link = os.path.join(project, "link.py")
            try:
                os.symlink(outside_file, link)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")

            ff = FileFilter()
            base = Path(project)
            self.assertFalse(ff.should_process_path(Path(link), base))
            inside = os.path.join(project, "ok.py")
            with open(inside, "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            self.assertTrue(ff.should_process_path(Path(inside), base))


class EmbeddingCacheTests(unittest.TestCase):
    def _fake_fastembed(self, instances):
        class FakeEmbedding:
            def __init__(self, model_name=None):
                instances.append(model_name)

            def embed(self, texts):
                for _ in texts:
                    yield [1.0, 0.0]

        mod = types.ModuleType("fastembed")
        mod.TextEmbedding = FakeEmbedding
        return mod

    def setUp(self):
        import sys
        from blindspot.indexing import embedding_index as ei

        ei._reset_backend_cache()
        self._saved = {
            k: sys.modules.get(k) for k in ("fastembed",)
        }
        self._env = os.environ.get("BLINDSPOT_ENABLE_EMBEDDINGS")
        os.environ["BLINDSPOT_ENABLE_EMBEDDINGS"] = "1"
        self.ei = ei

    def tearDown(self):
        import sys
        self.ei._reset_backend_cache()
        for k, v in self._saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        if self._env is None:
            os.environ.pop("BLINDSPOT_ENABLE_EMBEDDINGS", None)
        else:
            os.environ["BLINDSPOT_ENABLE_EMBEDDINGS"] = self._env

    def test_backend_cached_across_calls(self):
        import sys

        instances = []
        with patch.dict(sys.modules, {"fastembed": self._fake_fastembed(instances)}):
            self.assertTrue(self.ei.embeddings_enabled())
            b1 = self.ei._load_backend()
            b2 = self.ei._load_backend()
            self.assertTrue(self.ei.embeddings_enabled())
        self.assertEqual(len(instances), 1)
        self.assertIs(b1, b2)

    def test_query_embeddings_skips_backend_when_table_empty(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "idx.db")
            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            conn.execute(
                "CREATE TABLE embeddings (symbol_id TEXT PRIMARY KEY, file_id INTEGER, "
                "model TEXT, dim INTEGER, vector BLOB)"
            )
            with patch.object(self.ei, "_load_backend") as loader:
                self.assertEqual(self.ei.query_embeddings(conn, "anything"), [])
                loader.assert_not_called()
            conn.close()

    def test_query_embeddings_loads_backend_once(self):
        import sqlite3
        import struct
        import sys

        instances = []
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, "idx.db"))
            conn.row_factory = sqlite3.Row
            conn.execute(
                "CREATE TABLE embeddings (symbol_id TEXT PRIMARY KEY, file_id INTEGER, "
                "model TEXT, dim INTEGER, vector BLOB)"
            )
            blob = struct.pack("2f", 1.0, 0.0)
            conn.execute(
                "INSERT INTO embeddings VALUES('a', 1, 'm', 2, ?)", (blob,)
            )
            with patch.dict(sys.modules, {"fastembed": self._fake_fastembed(instances)}):
                r1 = self.ei.query_embeddings(conn, "q")
                r2 = self.ei.query_embeddings(conn, "q")
            conn.close()
        self.assertEqual(len(instances), 1)
        self.assertEqual(r1[0][0], "a")
        self.assertAlmostEqual(r1[0][1], 1.0, places=5)
        self.assertEqual(r2, r1)


if __name__ == "__main__":
    unittest.main()
