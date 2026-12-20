"""Regression tests for TS/JS receiver-type inference.

Covers typed function/arrow parameters, optional chaining and non-null
receivers, typed-parameter locals, return-annotation locals (same-file and
imported factories), and false-positive guards for untyped receivers.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
    """Build an index for ``files`` ({rel_path: content}) and return
    (symbols, edges) where edges is a set of
    (caller_file, caller_short, called_file, called_short)."""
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
            rows = conn.execute(
                """
                SELECT sc.path, s_caller.short_name,
                       cl.path, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                JOIN files sc ON sc.id = s_caller.file_id
                JOIN files cl ON cl.id = s_called.file_id
                """
            ).fetchall()
            symbols = conn.execute(
                "SELECT short_name, type FROM symbols"
            ).fetchall()
        return set(symbols), {
            (r[0], r[1], r[2], r[3]) for r in rows
        }
    finally:
        tmp.cleanup()


class TypeScriptReceiverInferenceTests(unittest.TestCase):
    def test_typed_function_parameter_resolves_cross_file(self):
        _syms, edges = _build_edges({
            "svc.ts": "export class Svc { save() {} }\n",
            "a.ts": (
                "import { Svc } from './svc';\n"
                "export function run(s: Svc) { s.save(); }\n"
            ),
        })
        self.assertIn(("a.ts", "run", "svc.ts", "Svc"), edges)
        self.assertIn(("a.ts", "run", "svc.ts", "Svc.save"), edges)

    def test_optional_chaining_and_non_null_receivers_resolve(self):
        _syms, edges = _build_edges({
            "svc.ts": "export class Svc { save() {} }\n",
            "opt.ts": (
                "import { Svc } from './svc';\n"
                "export function run(s?: Svc) { s?.save(); }\n"
            ),
            "nn.ts": (
                "import { Svc } from './svc';\n"
                "export function run(s: Svc) { s!.save(); }\n"
            ),
        })
        self.assertIn(("opt.ts", "run", "svc.ts", "Svc.save"), edges)
        self.assertIn(("nn.ts", "run", "svc.ts", "Svc.save"), edges)

    def test_local_from_same_file_return_annotation(self):
        _syms, edges = _build_edges({
            "svc.ts": "export class Svc { save() {} }\n",
            "a.ts": (
                "import { Svc } from './svc';\n"
                "export function getSvc(): Svc { return new Svc(); }\n"
                "export function run() { const s = getSvc(); s.save(); }\n"
            ),
        })
        self.assertIn(("a.ts", "run", "svc.ts", "Svc.save"), edges)

    def test_local_from_imported_factory_return_annotation(self):
        _syms, edges = _build_edges({
            "svc.ts": "export class Svc { save() {} }\n",
            "factory.ts": (
                "import { Svc } from './svc';\n"
                "export function getSvc(): Svc { return new Svc(); }\n"
            ),
            "a.ts": (
                "import { getSvc } from './factory';\n"
                "export function run() { const s = getSvc(); s.save(); }\n"
            ),
        })
        self.assertIn(("a.ts", "run", "factory.ts", "getSvc"), edges)
        self.assertIn(("a.ts", "run", "svc.ts", "Svc.save"), edges)

    def test_const_arrow_parameter_forms(self):
        _syms, edges = _build_edges({
            "svc.ts": "export class Svc { save() {} }\n",
            "a.ts": (
                "import { Svc } from './svc';\n"
                "export const runExpr = (s: Svc) => s.save();\n"
                "export const runBlock = (s: Svc): void => { s.save(); };\n"
            ),
        })
        self.assertIn(("a.ts", "runExpr", "svc.ts", "Svc.save"), edges)
        self.assertIn(("a.ts", "runBlock", "svc.ts", "Svc.save"), edges)

    def test_ambiguous_bare_method_does_not_link(self):
        _syms, edges = _build_edges({
            "factory.ts": "export function getSvc() { return null; }\n",
            "x.ts": "export class A { save() {} }\nexport class B { save() {} }\n",
            "a.ts": (
                "import { getSvc } from './factory';\n"
                "export function run() { const s = getSvc(); s.save(); }\n"
            ),
        })
        targets = {e[3] for e in edges if e[1] == "run"}
        self.assertNotIn("save", targets)

    def test_untyped_parameter_creates_no_save_edge(self):
        _syms, edges = _build_edges({
            "a.ts": "export function f(x) { x.save(); }\n",
            "b.ts": "export class Svc { save() {} }\n",
        })
        self.assertFalse(
            [e for e in edges if e[3].endswith("save")],
            f"Unexpected save edge for untyped receiver: {edges}",
        )

    def test_this_field_and_new_expression_still_resolve(self):
        _syms, edges = _build_edges({
            "svc.ts": "export class Svc { save() {} }\n",
            "a.ts": (
                "import { Svc } from './svc';\n"
                "export class Repo {\n"
                "  private svc: Svc;\n"
                "  constructor() { this.svc = new Svc(); }\n"
                "  go() { this.svc.save(); }\n"
                "  make() { const s = new Svc(); s.save(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("a.ts", "Repo.go", "svc.ts", "Svc.save"), edges)
        self.assertIn(("a.ts", "Repo.make", "svc.ts", "Svc.save"), edges)


class JavaScriptReceiverInferenceTests(unittest.TestCase):
    def test_parenthesized_new_and_optional_chaining(self):
        _syms, edges = _build_edges({
            "svc.js": "export class Svc { save() {} }\n",
            "a.js": (
                "import { Svc } from './svc';\n"
                "export function run() { const s = (new Svc()); s?.save?.(); }\n"
            ),
        })
        self.assertIn(("a.js", "run", "svc.js", "Svc.save"), edges)

    def test_this_field_optional_chaining(self):
        _syms, edges = _build_edges({
            "svc.js": "export class Svc { save() {} }\n",
            "a.js": (
                "export class Repo {\n"
                "  constructor() { this.svc = new Svc(); }\n"
                "  go() { this.svc?.save(); }\n"
                "}\n"
            ),
        })
        self.assertIn(("a.js", "Repo.go", "svc.js", "Svc.save"), edges)

    def test_untyped_parameter_creates_no_save_edge(self):
        _syms, edges = _build_edges({
            "a.js": "export function f(x) { x.save(); }\n",
            "b.js": "export class Svc { save() {} }\n",
        })
        self.assertFalse(
            [e for e in edges if e[3].endswith("save")],
            f"Unexpected save edge for untyped receiver: {edges}",
        )

    def test_imported_factory_local_bare_fallback(self):
        _syms, edges = _build_edges({
            "svc.js": "export class Svc { save() {} }\n",
            "factory.js": (
                "import { Svc } from './svc';\n"
                "export function getSvc() { return new Svc(); }\n"
            ),
            "a.js": (
                "import { getSvc } from './factory';\n"
                "export function run() { const s = getSvc(); s.save(); }\n"
            ),
        })
        self.assertIn(("a.js", "run", "factory.js", "getSvc"), edges)
        self.assertIn(("a.js", "run", "svc.js", "Svc.save"), edges)


if __name__ == "__main__":
    unittest.main()
