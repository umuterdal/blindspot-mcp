"""Regression tests for remaining Python strategy gaps."""

import os
import sqlite3
import tempfile
import unittest


def _parse(content, path="x.py"):
    from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

    return PythonParsingStrategy().parse_file(path, content)


def _pending(info):
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(info, "pending_calls", None) or [])
    }


def _build_refs(files):
    """Index a temporary project with SQLiteIndexManager and return (symbols, refs)."""
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    with tempfile.TemporaryDirectory() as tmp:
        for rel_path, content in files.items():
            full = os.path.join(tmp, rel_path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as handle:
                handle.write(content)
        manager = SQLiteIndexManager()
        manager.set_project_path(tmp)
        if not manager.build_index(force_rebuild=True):
            raise AssertionError("index build failed")
        with sqlite3.connect(manager.index_path) as conn:
            symbols = {
                row[0]: {"short_name": row[1], "line": row[2], "type": row[3]}
                for row in conn.execute(
                    "SELECT symbol_id, short_name, line, type FROM symbols"
                )
            }
            refs = {
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                )
            }
    return symbols, refs


class ConditionalClassMethodTests(unittest.TestCase):
    def test_methods_inside_class_body_control_flow_are_registered(self):
        content = (
            "class C:\n"
            "    if True:\n"
            "        def m(self):\n"
            "            helper()\n"
            "    try:\n"
            "        def t(self):\n"
            "            helper()\n"
            "    except Exception:\n"
            "        pass\n"
            "    if TYPE_CHECKING:\n"
            "        def u(self):\n"
            "            helper()\n"
            "    @property\n"
            "    def x(self):\n"
            "        return 1\n"
        )
        symbols, info = _parse(content)
        for name in ("C.m", "C.t", "C.u", "C.x"):
            self.assertIn(f"x.py::{name}", symbols)
            self.assertEqual(symbols[f"x.py::{name}"].type, "method")
        self.assertEqual(symbols["x.py::C.m"].line, 3)
        self.assertEqual(symbols["x.py::C.x"].line, 13)
        pending = _pending(info)
        self.assertIn(("C.m", "helper"), pending)
        self.assertIn(("C.t", "helper"), pending)
        self.assertIn(("C.u", "helper"), pending)
        self.assertEqual(symbols["x.py::C.m"].called_by, [])

    def test_normal_class_body_methods_not_duplicated(self):
        content = (
            "class C:\n"
            "    def normal(self):\n"
            "        helper()\n"
            "    if True:\n"
            "        def cond(self):\n"
            "            helper()\n"
        )
        symbols, info = _parse(content)
        self.assertIn("x.py::C.normal", symbols)
        self.assertIn("x.py::C.cond", symbols)
        self.assertEqual(symbols["x.py::C.normal"].called_by, [])
        pending = _pending(info)
        self.assertEqual(pending, {("C.normal", "helper"), ("C.cond", "helper")})


class NestedFunctionTests(unittest.TestCase):
    def test_nested_module_functions_have_distinct_qualified_symbols(self):
        content = (
            "def a():\n"
            "    def helper():\n"
            "        return 1\n"
            "    helper()\n"
            "def b():\n"
            "    def helper():\n"
            "        return 2\n"
            "    helper()\n"
        )
        symbols, info = _parse(content)
        self.assertIn("x.py::a.helper", symbols)
        self.assertIn("x.py::b.helper", symbols)
        self.assertEqual(symbols["x.py::a.helper"].line, 2)
        self.assertEqual(symbols["x.py::b.helper"].line, 6)
        self.assertEqual(symbols["x.py::a.helper"].called_by, ["x.py::a"])
        self.assertEqual(symbols["x.py::b.helper"].called_by, ["x.py::b"])
        pending = _pending(info)
        self.assertIn(("a", "a.helper"), pending)
        self.assertIn(("b", "b.helper"), pending)
        self.assertNotIn(("a", "helper"), pending)
        self.assertNotIn(("b", "helper"), pending)

    def test_forward_and_inner_nested_calls_resolve_per_enclosing_function(self):
        content = (
            "def a():\n"
            "    helper()\n"
            "    def helper():\n"
            "        inner()\n"
            "def b():\n"
            "    helper()\n"
            "    def helper():\n"
            "        inner()\n"
        )
        symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("a", "a.helper"), pending)
        self.assertIn(("b", "b.helper"), pending)
        self.assertIn(("a.helper", "inner"), pending)
        self.assertIn(("b.helper", "inner"), pending)
        self.assertEqual(symbols["x.py::a.helper"].called_by, ["x.py::a"])
        self.assertEqual(symbols["x.py::b.helper"].called_by, ["x.py::b"])

    def test_nested_function_inside_method_is_qualified_under_method(self):
        content = (
            "class C:\n"
            "    def m(self):\n"
            "        def inner():\n"
            "            helper()\n"
            "        inner()\n"
        )
        symbols, info = _parse(content)
        self.assertIn("x.py::C.m.inner", symbols)
        self.assertEqual(symbols["x.py::C.m.inner"].type, "function")
        self.assertEqual(symbols["x.py::C.m.inner"].line, 3)
        self.assertEqual(symbols["x.py::C.m.inner"].called_by, ["x.py::C.m"])
        pending = _pending(info)
        self.assertIn(("C.m.inner", "helper"), pending)
        self.assertIn(("C.m", "C.m.inner"), pending)


class ModuleImportResolutionTests(unittest.TestCase):
    def test_import_pkg_attribute_chain_emits_pending_call(self):
        content = "import pkg\ndef run():\n    pkg.mod.func()\n"
        _symbols, info = _parse(content)
        self.assertIn(("run", "pkg.mod.func"), _pending(info))

    def test_import_pkg_mod_and_from_import_module(self):
        cases = [
            "import pkg.mod\ndef run():\n    pkg.mod.func()\n",
            "import pkg.mod as pm\ndef run():\n    pm.func()\n",
            "from pkg import mod\ndef run():\n    mod.func()\n",
        ]
        for content in cases:
            with self.subTest(content=content.splitlines()[0]):
                _symbols, info = _parse(content)
                self.assertIn(("run", "pkg.mod.func"), _pending(info))


class ClassSignatureTests(unittest.TestCase):
    def test_class_symbols_have_signatures(self):
        content = (
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class User:\n"
            "    name: str\n"
            "class Child(Base, Mixin):\n"
            "    pass\n"
            "class Generic(GenericBase[int]):\n"
            "    pass\n"
            "class Meta(Base, metaclass=Meta):\n"
            "    pass\n"
        )
        symbols, _info = _parse(content)
        self.assertEqual(symbols["x.py::User"].signature, "class User:")
        self.assertEqual(symbols["x.py::Child"].signature, "class Child(Base, Mixin):")
        self.assertEqual(
            symbols["x.py::Generic"].signature, "class Generic(GenericBase[int]):"
        )
        self.assertEqual(
            symbols["x.py::Meta"].signature, "class Meta(Base, metaclass=Meta):"
        )


class BuilderCrossFileEdgeTests(unittest.TestCase):
    def test_import_pkg_submodule_call_resolves_cross_file(self):
        symbols, refs = _build_refs({
            "pkg/__init__.py": "",
            "pkg/mod.py": "def func():\n    return 1\n",
            "main.py": "import pkg\ndef run():\n    return pkg.mod.func()\n",
        })
        self.assertIn("pkg/mod.py::func", symbols)
        self.assertIn(
            ("main.py::run", "pkg/mod.py::func"),
            refs,
        )

    def test_nested_function_collision_edges_resolve_per_enclosing_function(self):
        symbols, refs = _build_refs({
            "util.py": "def compute():\n    return 1\n",
            "svc.py": (
                "from util import compute\n"
                "def a():\n"
                "    def helper():\n"
                "        return compute()\n"
                "    helper()\n"
                "def b():\n"
                "    def helper():\n"
                "        return compute()\n"
                "    helper()\n"
            ),
        })
        self.assertIn("svc.py::a.helper", symbols)
        self.assertIn("svc.py::b.helper", symbols)
        self.assertEqual(symbols["svc.py::a.helper"]["line"], 3)
        self.assertEqual(symbols["svc.py::b.helper"]["line"], 7)
        self.assertEqual(symbols["svc.py::a.helper"]["short_name"], "a.helper")
        self.assertEqual(symbols["svc.py::b.helper"]["short_name"], "b.helper")
        self.assertIn(("svc.py::a", "svc.py::a.helper"), refs)
        self.assertIn(("svc.py::b", "svc.py::b.helper"), refs)
        self.assertIn(("svc.py::a.helper", "util.py::compute"), refs)
        self.assertIn(("svc.py::b.helper", "util.py::compute"), refs)
        self.assertNotIn(("svc.py::b", "svc.py::a.helper"), refs)

    def test_conditional_class_method_resolves_cross_file(self):
        symbols, refs = _build_refs({
            "util.py": "def compute():\n    return 1\n",
            "models.py": (
                "from util import compute\n"
                "class Order:\n"
                "    if True:\n"
                "        def total(self):\n"
                "            return compute()\n"
            ),
        })
        self.assertIn("models.py::Order.total", symbols)
        self.assertEqual(symbols["models.py::Order.total"]["short_name"], "Order.total")
        self.assertEqual(symbols["models.py::Order.total"]["line"], 4)
        self.assertIn(("models.py::Order.total", "util.py::compute"), refs)


if __name__ == "__main__":
    unittest.main()
