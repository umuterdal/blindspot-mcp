"""Focused regression tests for Python strategy receiver-resolution and parsing safety."""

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


class PythonStrategyEdgeTests(unittest.TestCase):
    def test_syntax_error_raises_instead_of_unbound_local(self):
        with self.assertRaises(SyntaxError):
            _parse("def broken(:\n    return ???\n")

    def test_syntax_error_reindex_preserves_previous_rows(self):
        from blindspot.indexing.sqlite_index_builder import SQLiteIndexBuilder
        from blindspot.indexing.sqlite_store import SQLiteIndexStore

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "good.py")
            with open(target, "w", encoding="utf-8") as f:
                f.write("def foo():\n    return 1\n")
            store = SQLiteIndexStore(os.path.join(tmp, "index.db"))
            builder = SQLiteIndexBuilder(tmp, store)
            builder.build_index(parallel=False)

            with open(target, "w", encoding="utf-8") as f:
                f.write("def foo(:\n    return ???\n")
            self.assertFalse(builder.reindex_file("good.py", target))

            with store.connect() as conn:
                files = [r["path"] for r in conn.execute("SELECT path FROM files")]
                symbols = [r["symbol_id"] for r in conn.execute("SELECT symbol_id FROM symbols")]
            self.assertIn("good.py", files)
            self.assertIn("good.py::foo", symbols)

    def test_self_method_resolves_to_own_class_not_same_named_method(self):
        content = (
            "class Order:\n"
            "    def save(self): pass\n"
            "class User:\n"
            "    def save(self): pass\n"
            "    def run(self):\n"
            "        return self.save()\n"
        )
        symbols, info = _parse(content)
        self.assertIn(("User.run", "User.save"), _pending(info))
        self.assertEqual(symbols["x.py::User.save"].called_by, ["x.py::User.run"])
        self.assertEqual(symbols["x.py::Order.save"].called_by, [])

    def test_unknown_receiver_produces_no_edge(self):
        content = (
            "def run(mystery):\n"
            "    mystery.save()\n"
            "    mystery.inner.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertEqual(_pending(info), set())

    def test_super_call_targets_base_method_without_super_name(self):
        content = (
            "class Base:\n"
            "    def run(self): pass\n"
            "class Child(Base):\n"
            "    def run(self):\n"
            "        return super().run()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("Child.run", "Base.run"), pending)
        self.assertFalse(any(called == "super" for _, called in pending))

    def test_annotated_param_and_attribute_resolve(self):
        content = (
            "from typing import Optional\n"
            "from models import User\n"
            "class Svc:\n"
            "    user: User\n"
            "    def run(self, u: Optional[User]):\n"
            "        u.save()\n"
            "        self.user.delete()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("Svc.run", "User.save"), pending)
        self.assertIn(("Svc.run", "User.delete"), pending)

    def test_annotated_module_variable_resolves(self):
        content = (
            "from models import User\n"
            "user: User = get_user()\n"
            "user.save()\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("__file_scope__", "User.save"), _pending(info))

    def test_aliased_import_resolves(self):
        content = (
            "from pkg.svc import Service as Svc\n"
            "import pkg.mod as pm\n"
            "from .mod import thing as t\n"
            "def run():\n"
            "    Svc()\n"
            "    pm.func()\n"
            "    t()\n"
        )
        symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("run", "Service.__init__"), pending)
        self.assertIn(("run", "pkg.mod.func"), pending)
        self.assertIn(("run", "thing"), pending)
        self.assertIn("pkg.svc.Service", info.imports)
        self.assertIn(".mod.thing", info.imports)
        self.assertNotIn("pkg.mod", [k.split("::")[-1] for k in symbols if "func" in k])

    def test_property_getter_survives_setter(self):
        content = (
            "class C:\n"
            "    @property\n"
            "    def value(self):\n"
            "        return 1\n"
            "    @value.setter\n"
            "    def value(self, v):\n"
            "        pass\n"
        )
        symbols, _info = _parse(content)
        info = symbols["x.py::C.value"]
        self.assertEqual(info.signature.strip(), "def value(self):")
        self.assertEqual(info.line, 2)

    def test_decorator_call_not_attributed_to_function_body(self):
        content = (
            "from route import route\n"
            "@route('/home')\n"
            "def view():\n"
            "    helper()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("__file_scope__", "route"), pending)
        self.assertIn(("view", "helper"), pending)
        self.assertNotIn(("view", "route"), pending)

    def test_module_level_call_recorded_with_file_scope_caller(self):
        content = (
            "def main(): pass\n"
            "if __name__ == '__main__':\n"
            "    main()\n"
        )
        symbols, info = _parse(content)
        pending = _pending(info)
        self.assertIn(("__file_scope__", "main"), pending)
        self.assertIn("x.py::__file_scope__", symbols)

    def test_dataclass_and_plain_class_constructor_edge(self):
        content = (
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class User:\n"
            "    name: str\n"
            "def make():\n"
            "    return User('a')\n"
        )
        _symbols, info = _parse(content)
        self.assertIn(("make", "User"), _pending(info))

    def test_dataclass_constructor_resolves_in_builder(self):
        from blindspot.indexing.sqlite_index_builder import SQLiteIndexBuilder
        from blindspot.indexing.sqlite_store import SQLiteIndexStore

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "models.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from dataclasses import dataclass\n"
                    "@dataclass\n"
                    "class User:\n"
                    "    name: str\n"
                )
            with open(os.path.join(tmp, "svc.py"), "w", encoding="utf-8") as f:
                f.write(
                    "from models import User\n"
                    "def make():\n"
                    "    return User('a')\n"
                )
            store = SQLiteIndexStore(os.path.join(tmp, "index.db"))
            SQLiteIndexBuilder(tmp, store).build_index(parallel=False)
            with store.connect() as conn:
                rows = conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                ).fetchall()
        pairs = {(r[0], r[1]) for r in rows}
        self.assertIn(("svc.py::make", "models.py::User"), pairs)

    def test_large_and_truncated_file_does_not_crash(self):
        big = "\n".join(f"def f{i}():\n    return {i}\n" for i in range(300))
        symbols, info = _parse(big, "big.py")
        self.assertIn("big.py::f299", symbols)
        self.assertEqual(info.line_count, len(big.splitlines()))

        # Truncated content (mid-block) must fail cleanly, not crash with
        # UnboundLocalError.
        with self.assertRaises(SyntaxError):
            _parse("def broken():\n    if True:\n", "trunc.py")

    def test_non_ascii_constructor_and_self_attr_resolve(self):
        content = (
            "from src.ödeme import ÖdemeService\n"
            "class SiparişController:\n"
            "    def __init__(self):\n"
            "        self.ödeme = ÖdemeService()\n"
            "    def işle(self, tutar: int):\n"
            "        return self.ödeme.ödemeAl(tutar)\n"
        )
        _symbols, info = _parse(content, "src/sipariş.py")
        pending = _pending(info)
        self.assertIn(("SiparişController.__init__", "ÖdemeService.__init__"), pending)
        self.assertIn(("SiparişController.işle", "ÖdemeService.ödemeAl"), pending)

    def test_factory_call_does_not_infer_class(self):
        content = (
            "def run(container):\n"
            "    svc = container.resolve()\n"
            "    svc.save()\n"
            "    x = get_user()\n"
            "    x.delete()\n"
        )
        _symbols, info = _parse(content)
        pending = _pending(info)
        self.assertNotIn(("run", "resolve.save"), pending)
        self.assertNotIn(("run", "get_user.delete"), pending)
        self.assertFalse(any("save" in called or "delete" in called for _, called in pending))


if __name__ == "__main__":
    unittest.main()
