"""Regression tests for index integrity / reindex bugs and Python adapters.

Covers findings A-F:
A. Failed reindex must not delete the previously indexed file.
B. Reindex must preserve cross-file refs of OTHER files into the reindexed file.
C. Large Python files are not truncated before AST parsing.
D. .pyi stub files are indexed.
E. Python class hierarchy is AST-based and includes same-file subclasses.
F. Python usage classification / declaration regex fixes.
"""

import os
import shutil
import tempfile
import unittest

from blindspot.indexing.sqlite_index_builder import SQLiteIndexBuilder
from blindspot.indexing.sqlite_store import SQLiteIndexStore
from blindspot.indexing.json_index_builder import JSONIndexBuilder
from blindspot.adapters.symbol_resolver import SymbolResolver
from blindspot.adapters.project_structure import get_project_structure
from blindspot.adapters.language_syntax import get_syntax_for_file


class _TempProjectMixin:
    def make_project(self, files):
        tmp = tempfile.mkdtemp(prefix="blindspot_integrity_")
        self.addCleanup(shutil.rmtree, tmp, True)
        for rel, content in files.items():
            full = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
        return tmp


class ReindexFailurePreservesOldFileTests(_TempProjectMixin, unittest.TestCase):
    """Finding A."""

    def test_failed_parse_does_not_delete_indexed_file(self):
        proj = self.make_project({"good.py": "def foo():\n    return 1\n"})
        store = SQLiteIndexStore(os.path.join(proj, "index.db"))
        builder = SQLiteIndexBuilder(proj, store)
        builder.build_index(parallel=False)

        good = os.path.join(proj, "good.py")
        with open(good, "w", encoding="utf-8") as f:
            f.write("def foo(:\n    return ???\n")

        self.assertFalse(builder.reindex_file("good.py", good))

        with store.connect() as conn:
            files = [r["path"] for r in conn.execute("SELECT path FROM files")]
            symbols = [r["symbol_id"] for r in conn.execute("SELECT symbol_id FROM symbols")]
        self.assertIn("good.py", files)
        self.assertIn("good.py::foo", symbols)


class ReindexPreservesCrossFileRefsTests(_TempProjectMixin, unittest.TestCase):
    """Finding B."""

    def test_reindex_callee_keeps_caller_edge(self):
        proj = self.make_project(
            {
                "app/orders.py": (
                    "class OrderService:\n"
                    "    def total_for(self, subtotal: float) -> float:\n"
                    "        return subtotal\n"
                ),
                "app/api.py": (
                    "from app.orders import OrderService\n"
                    "def quote_total(subtotal: float) -> float:\n"
                    "    service = OrderService()\n"
                    "    return service.total_for(subtotal)\n"
                ),
            }
        )
        store = SQLiteIndexStore(os.path.join(proj, "index.db"))
        builder = SQLiteIndexBuilder(proj, store)
        builder.build_index(parallel=False)

        self.assertTrue(
            builder.reindex_file("app/orders.py", os.path.join(proj, "app/orders.py"))
        )

        with store.connect() as conn:
            refs = [
                (r["caller_symbol_id"], r["called_symbol_id"])
                for r in conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                )
            ]
        self.assertIn(
            ("app/api.py::quote_total", "app/orders.py::OrderService.total_for"),
            refs,
        )


class LargePythonFileTests(_TempProjectMixin, unittest.TestCase):
    """Finding C."""

    def test_1200_line_python_file_parsed_with_late_function(self):
        lines = ["def first():\n    return 0\n"]
        for i in range(1, 1200):
            lines.append(f"def f{i}():\n    return {i}\n")
        lines.append("def late_func():\n    return 42\n")
        proj = self.make_project({"large.py": "\n".join(lines)})

        builder = JSONIndexBuilder(proj)
        result = builder._process_file(
            os.path.join(proj, "large.py"),
            set(builder.strategy_factory.get_specialized_extensions()),
        )
        self.assertIsNotNone(result)
        symbols, _file_info, language, _specialized = result
        self.assertEqual(language, "python")
        self.assertIn("large.py::first", symbols)
        self.assertIn("large.py::late_func", symbols)

    def test_over_10k_line_python_file_not_truncated(self):
        lines = []
        for i in range(10500):
            lines.append(f"def f{i}():\n    return {i}\n")
        lines.append("def late_func():\n    return 42\n")
        proj = self.make_project({"huge.py": "\n".join(lines)})

        builder = JSONIndexBuilder(proj)
        result = builder._process_file(
            os.path.join(proj, "huge.py"),
            set(builder.strategy_factory.get_specialized_extensions()),
        )
        self.assertIsNotNone(result)
        symbols, _file_info, _language, _specialized = result
        self.assertIn("huge.py::late_func", symbols)


class PyiStubIndexingTests(_TempProjectMixin, unittest.TestCase):
    """Finding D."""

    def test_pyi_stub_is_indexed(self):
        proj = self.make_project(
            {
                "stub.pyi": (
                    "class Stub:\n"
                    "    def meth(self, x: int) -> str: ...\n"
                    "\n"
                    "def helper(y: str) -> None: ...\n"
                )
            }
        )
        structure = get_project_structure(proj)
        self.assertIn(".pyi", structure.source_extensions)
        self.assertEqual(structure.language, "python")

        store = SQLiteIndexStore(os.path.join(proj, "index.db"))
        builder = SQLiteIndexBuilder(proj, store)
        stats = builder.build_index(parallel=False)
        self.assertGreaterEqual(stats["files"], 1)

        with store.connect() as conn:
            files = {r["path"]: r["language"] for r in conn.execute("SELECT path, language FROM files")}
            symbols = {r["symbol_id"] for r in conn.execute("SELECT symbol_id FROM symbols")}
        self.assertEqual(files.get("stub.pyi"), "python")
        self.assertIn("stub.pyi::Stub", symbols)
        self.assertIn("stub.pyi::Stub.meth", symbols)
        self.assertIn("stub.pyi::helper", symbols)


class PythonClassHierarchyTests(_TempProjectMixin, unittest.TestCase):
    """Finding E."""

    def test_same_file_subclass_and_ast_bases(self):
        proj = self.make_project(
            {
                "h.py": (
                    '# class Junk(Base):\n'
                    '"""\n'
                    'class DocFake(Base):\n'
                    '"""\n'
                    "class Base:\n"
                    "    pass\n"
                    "class Child(Base):\n"
                    "    pass\n"
                    "class Midi(\n"
                    "    Base,\n"
                    "    Mixin,\n"
                    "):\n"
                    "    pass\n"
                    "class MetaChild(Base, metaclass=Meta):\n"
                    "    pass\n"
                    "class GenericBase:\n"
                    "    pass\n"
                    "class Sub(GenericBase[int]):\n"
                    "    pass\n"
                )
            }
        )
        resolver = SymbolResolver(proj, get_project_structure(proj))

        base = resolver.get_class_hierarchy("Base")
        child_names = {e["class"] for e in base["extended_by"]}
        self.assertEqual(child_names, {"Child", "Midi", "MetaChild"})
        self.assertNotIn("Junk", child_names)
        self.assertNotIn("DocFake", child_names)

        generic = resolver.get_class_hierarchy("GenericBase")
        self.assertIn("Sub", {e["class"] for e in generic["extended_by"]})

        midi = resolver.get_class_hierarchy("Midi")
        self.assertEqual(midi["extends"], "Base")
        self.assertEqual(midi["mixins"], ["Mixin"])

        meta = resolver.get_class_hierarchy("MetaChild")
        self.assertEqual(meta["extends"], "Base")
        self.assertEqual(meta["mixins"], [])
        self.assertNotIn("metaclass=Meta", meta["mixins"])


class PythonLanguageSyntaxTests(unittest.TestCase):
    """Finding F."""

    def test_bare_python_references_not_classified_as_extends(self):
        py = get_syntax_for_file("x.py")
        self.assertEqual(py.classify_usage("return foo", "foo"), "reference")
        self.assertEqual(py.classify_usage("def foo():", "foo"), "reference")
        self.assertEqual(py.classify_usage("for foo in items:", "foo"), "reference")
        self.assertEqual(py.classify_usage("foo()", "foo"), "function_call")
        self.assertIsNone(py.classify_usage("# foo()", "foo"))

    def test_python_declarations_ignore_comments_and_docstrings(self):
        py = get_syntax_for_file("x.py")
        content = (
            "# class Fake(Base):\n"
            '"""\n'
            "class DocFake(Base):\n"
            "def doc_fake():\n"
            '"""\n'
            "class Real:\n"
            "    pass\n"
            "def real():\n"
            "    pass\n"
        )
        classes = [c["name"] for c in py.find_class_declarations(content)]
        functions = [f["name"] for f in py.find_function_declarations(content)]
        self.assertEqual(classes, ["Real"])
        self.assertEqual(functions, ["real"])


if __name__ == "__main__":
    unittest.main()
