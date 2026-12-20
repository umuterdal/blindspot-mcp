"""Regression tests for Python receiver-type inference.

Covers return-annotation locals (same-file and imported factories), direct
calls on function-call results, string/Optional/union annotations, chained
attribute receivers, and false-positive guards for unknown receivers.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _parse(content, path="x.py"):
    from blindspot.indexing.strategies.python_strategy import PythonParsingStrategy

    return PythonParsingStrategy().parse_file(path, content)


def _pending(info):
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(info, "pending_calls", None) or [])
    }


def _build_edges(files):
    """Build an index for ``files`` and return (symbols, edges)."""
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(textwrap.dedent(content).lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            symbols = {
                row[0]
                for row in conn.execute("SELECT symbol_id FROM symbols")
            }
            edges = {
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                )
            }
        return symbols, edges
    finally:
        tmp.cleanup()


class PythonReturnTypeInferenceTests(unittest.TestCase):
    def test_same_file_function_return_annotation_types_local(self):
        content = (
            "class Svc:\n"
            "    def save(self): pass\n"
            "class C:\n"
            "    def run(self):\n"
            "        s = get_svc()\n"
            "        s.save()\n"
            "def get_svc() -> Svc:\n"
            "    return Svc()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("C.run", "Svc.save"), _pending(info))

    def test_direct_call_on_function_result_resolves(self):
        content = (
            "class Svc:\n"
            "    def save(self): pass\n"
            "def run() -> Svc:\n"
            "    return Svc()\n"
            "def use():\n"
            "    run().save()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("use", "Svc.save"), _pending(info))

    def test_forward_reference_return_annotation_works(self):
        content = (
            "class C:\n"
            "    def run(self):\n"
            "        s = get_svc()\n"
            "        s.save()\n"
            "def get_svc() -> 'Svc':\n"
            "    return Svc()\n"
            "class Svc:\n"
            "    def save(self): pass\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("C.run", "Svc.save"), _pending(info))

    def test_wrapped_return_annotation_is_not_treated_as_instance(self):
        content = (
            "from typing import Iterator\n"
            "class Svc:\n"
            "    def save(self): pass\n"
            "def get_many() -> Iterator[Svc]:\n"
            "    yield Svc()\n"
            "def use():\n"
            "    s = get_many()\n"
            "    s.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertNotIn(("use", "Svc.save"), _pending(info))

    def test_unannotated_factory_creates_no_edge(self):
        content = (
            "class Svc:\n"
            "    def save(self): pass\n"
            "def get_svc():\n"
            "    return Svc()\n"
            "def use():\n"
            "    s = get_svc()\n"
            "    s.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertNotIn(("use", "Svc.save"), _pending(info))
        self.assertNotIn(("use", "save"), _pending(info))


class PythonAnnotationFormTests(unittest.TestCase):
    def test_string_annotation_resolves(self):
        content = (
            "class Svc:\n"
            "    def save(self): pass\n"
            "def f(svc: 'Svc'):\n"
            "    svc.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("f", "Svc.save"), _pending(info))

    def test_optional_and_union_annotations_resolve(self):
        content = (
            "from typing import Optional, Union\n"
            "class Svc:\n"
            "    def save(self): pass\n"
            "def plain(svc: Optional[Svc]):\n"
            "    svc.save()\n"
            "def typing_union(svc: Union[Svc, None]):\n"
            "    svc.save()\n"
            "def pep604(svc: Svc | None):\n"
            "    svc.save()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("plain", "Svc.save"), pending)
        self.assertIn(("typing_union", "Svc.save"), pending)
        self.assertIn(("pep604", "Svc.save"), pending)


class PythonChainedAttributeTests(unittest.TestCase):
    def test_chained_attribute_on_typed_parameter(self):
        content = (
            "class Order:\n"
            "    def save(self): pass\n"
            "class User:\n"
            "    order: Order\n"
            "def f(user: User):\n"
            "    user.order.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("f", "Order.save"), _pending(info))

    def test_chained_method_result_with_return_annotation(self):
        content = (
            "class Order:\n"
            "    def save(self): pass\n"
            "class User:\n"
            "    def get_order(self) -> Order:\n"
            "        return Order()\n"
            "def f(user: User):\n"
            "    user.get_order().save()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("f", "Order.save"), _pending(info))

    def test_self_chained_attribute(self):
        content = (
            "class Order:\n"
            "    def save(self): pass\n"
            "class User:\n"
            "    order: Order\n"
            "class C:\n"
            "    user: User\n"
            "    def run(self):\n"
            "        self.user.order.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("C.run", "Order.save"), _pending(info))


class PythonCrossFileFactoryTests(unittest.TestCase):
    def test_builder_imported_factory_return_annotation(self):
        symbols, edges = _build_edges({
            "m.py": (
                "class Svc:\n"
                "    def save(self): pass\n"
                "def make() -> Svc:\n"
                "    return Svc()\n"
            ),
            "c.py": (
                "from m import make\n"
                "class C:\n"
                "    def run(self):\n"
                "        s = make()\n"
                "        s.save()\n"
            ),
        })
        self.assertIn("m.py::Svc.save", symbols)
        self.assertIn(("c.py::C.run", "m.py::make"), edges)
        self.assertIn(("c.py::C.run", "m.py::Svc.save"), edges)

    def test_builder_aliased_import_and_package_module(self):
        _symbols, edges = _build_edges({
            "models.py": "class Svc:\n    def save(self): pass\n",
            "m.py": (
                "from models import Svc as S\n"
                "def make() -> S:\n"
                "    return S()\n"
            ),
            "pkg/__init__.py": "",
            "pkg/factory.py": (
                "class Repo:\n"
                "    def write(self): pass\n"
                "def build() -> Repo:\n"
                "    return Repo()\n"
            ),
            "c.py": (
                "from m import make as mk\n"
                "from pkg.factory import build\n"
                "def run():\n"
                "    s = mk()\n"
                "    s.save()\n"
                "    r = build()\n"
                "    r.write()\n"
            ),
        })
        self.assertIn(("c.py::run", "m.py::make"), edges)
        self.assertIn(("c.py::run", "models.py::Svc.save"), edges)
        self.assertIn(("c.py::run", "pkg/factory.py::build"), edges)
        self.assertIn(("c.py::run", "pkg/factory.py::Repo.write"), edges)

    def test_builder_module_attribute_factory_call(self):
        _symbols, edges = _build_edges({
            "m.py": (
                "class Svc:\n"
                "    def save(self): pass\n"
                "def make() -> Svc:\n"
                "    return Svc()\n"
            ),
            "c.py": (
                "import m\n"
                "def run():\n"
                "    s = m.make()\n"
                "    s.save()\n"
            ),
        })
        self.assertIn(("c.py::run", "m.py::make"), edges)
        self.assertIn(("c.py::run", "m.py::Svc.save"), edges)

    def test_unknown_imported_factory_creates_no_edge(self):
        _symbols, edges = _build_edges({
            "factory.py": "def get_svc():\n    return None\n",
            "x.py": (
                "class A:\n"
                "    def save(self): pass\n"
                "class B:\n"
                "    def save(self): pass\n"
            ),
            "a.py": (
                "from factory import get_svc\n"
                "def run():\n"
                "    s = get_svc()\n"
                "    s.save()\n"
            ),
        })
        self.assertFalse(
            [e for e in edges if e[0] == "a.py::run" and e[1].endswith(".save")],
            f"Unexpected save edge: {edges}",
        )


if __name__ == "__main__":
    unittest.main()
