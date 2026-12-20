"""Regression tests for TS/JS import-qualified call resolution.

Same-named symbols in different modules must not receive false-positive
caller edges: ``import { charge } from './a'`` resolves only to
``src/a.ts`` even when ``src/b.ts`` also exports ``charge``. Covers
named/aliased/default imports, namespace imports, barrel re-exports,
dotted module filenames, local-definition shadowing and JS parity.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


def _build_edges(files):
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
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


class TypeScriptImportResolutionTests(unittest.TestCase):
    def test_same_named_import_links_only_to_imported_module(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x * 0.1; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 0.2; }\n",
            "src/main.ts": (
                "import { charge } from './a';\n"
                "export function run() { return charge(5); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_aliased_import_links_to_original_module(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "import { charge as pay } from './a';\n"
                "export function run() { return pay(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_relative_subdirectory_specifier_resolves(self):
        edges = _build_edges({
            "src/pricing/service.ts": "export function charge(x: number) { return x; }\n",
            "src/other/service.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/app/main.ts": (
                "import { charge } from '../pricing/service';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/app/main.ts", "run", "src/pricing/service.ts", "charge"), edges)
        self.assertNotIn(("src/app/main.ts", "run", "src/other/service.ts", "charge"), edges)

    def test_namespace_import_qualifies_member_call(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "import * as pricing from './a';\n"
                "export function run() { return pricing.charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_default_import_class_and_method_resolve(self):
        edges = _build_edges({
            "src/a.ts": "export default class Widget { paint() {} }\n",
            "src/b.ts": "export default class Widget { paint() {} }\n",
            "src/main.ts": (
                "import W from './a';\n"
                "export function run() { const w = new W(); w.paint(); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "Widget"), edges)
        self.assertIn(("src/main.ts", "run", "src/a.ts", "Widget.paint"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "Widget"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "Widget.paint"), edges)

    def test_named_class_alias_resolves_receiver_type(self):
        edges = _build_edges({
            "src/a.ts": "export class Repo { save() {} }\n",
            "src/b.ts": "export class Repo { save() {} }\n",
            "src/main.ts": (
                "import { Repo as R } from './a';\n"
                "export function run() { const r = new R(); r.save(); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "Repo.save"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "Repo.save"), edges)

    def test_typed_parameter_receiver_links_only_to_imported_class(self):
        edges = _build_edges({
            "src/a.ts": "export class Svc { save() {} }\n",
            "src/b.ts": "export class Svc { save() {} }\n",
            "src/main.ts": (
                "import { Svc } from './a';\n"
                "export function run(s: Svc) { s.save(); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "Svc.save"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "Svc.save"), edges)

    def test_barrel_reexport_resolves_to_defining_module(self):
        edges = _build_edges({
            "src/pricing/service.ts": "export function charge(x: number) { return x; }\n",
            "src/pricing/index.ts": "export { charge } from './service';\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "import { charge } from './pricing';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/pricing/service.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_dotted_module_filename_resolves(self):
        edges = _build_edges({
            "src/payment.service.ts": "export function charge(x: number) { return x; }\n",
            "src/other.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "import { charge } from './payment.service';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/payment.service.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/other.ts", "charge"), edges)

    def test_local_declaration_shadows_import(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "import { charge } from './a';\n"
                "function charge(x: number) { return x * 3; }\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/main.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_js_ts_interop_import_specifier_without_extension(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.js": (
                "import { charge } from './a';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.ts", "charge"), edges)


class JavaScriptImportResolutionTests(unittest.TestCase):
    def test_same_named_import_links_only_to_imported_module(self):
        edges = _build_edges({
            "src/a.js": "export function charge(x) { return x; }\n",
            "src/b.js": "export function charge(x) { return x * 2; }\n",
            "src/main.js": (
                "import { charge } from './a';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_default_and_namespace_imports_resolve(self):
        edges = _build_edges({
            "src/a.js": "export default class Widget { paint() {} }\n",
            "src/b.js": "export default class Widget { paint() {} }\n",
            "src/ns1.js": "export function charge(x) { return x; }\n",
            "src/ns2.js": "export function charge(x) { return x * 2; }\n",
            "src/main.js": (
                "import W from './a';\n"
                "import * as pricing from './ns1';\n"
                "export function run() {\n"
                "  const w = new W();\n"
                "  w.paint();\n"
                "  return pricing.charge(1);\n"
                "}\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "Widget.paint"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "Widget.paint"), edges)
        self.assertIn(("src/main.js", "run", "src/ns1.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/ns2.js", "charge"), edges)

    def test_barrel_reexport_resolves_to_defining_module(self):
        edges = _build_edges({
            "src/pricing/service.js": "export function charge(x) { return x; }\n",
            "src/pricing/index.js": "export { charge } from './service';\n",
            "src/b.js": "export function charge(x) { return x * 2; }\n",
            "src/main.js": (
                "import { charge } from './pricing';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/pricing/service.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_commonjs_require_destructuring_resolves(self):
        edges = _build_edges({
            "src/a.js": "function charge(x) { return x; }\nmodule.exports = { charge };\n",
            "src/b.js": "function charge(x) { return x * 2; }\nmodule.exports = { charge };\n",
            "src/main.js": (
                "const { charge } = require('./a');\n"
                "function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_commonjs_require_namespace_member_resolves(self):
        edges = _build_edges({
            "src/a.js": "module.exports = { charge(x) { return x; } };\n",
            "src/b.js": "module.exports = { charge(x) { return x * 2; } };\n",
            "src/main.js": (
                "const svc = require('./a');\n"
                "function run() { return svc.charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_commonjs_default_function_export_resolves(self):
        edges = _build_edges({
            "src/a.js": "module.exports = function charge(x) { return x; };\n",
            "src/b.js": "module.exports = function charge(x) { return x * 2; };\n",
            "src/main.js": (
                "const charge = require('./a');\n"
                "function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_commonjs_exports_member_assignment_resolves(self):
        edges = _build_edges({
            "src/a.js": "exports.charge = function (x) { return x; };\n",
            "src/b.js": "exports.charge = function (x) { return x * 2; };\n",
            "src/main.js": (
                "const { charge } = require('./a');\n"
                "function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)


class NamespaceReexportAndDefaultExportTests(unittest.TestCase):
    def test_export_star_as_namespace_ts(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/barrel.ts": "export * as ns from './a';\n",
            "src/main.ts": (
                "import { ns } from './barrel';\n"
                "export function run() { return ns.charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_export_star_as_namespace_js(self):
        edges = _build_edges({
            "src/a.js": "export function charge(x) { return x; }\n",
            "src/b.js": "export function charge(x) { return x * 2; }\n",
            "src/barrel.js": "export * as ns from './a';\n",
            "src/main.js": (
                "import { ns } from './barrel';\n"
                "export function run() { return ns.charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_anonymous_default_export_class_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export default class { paint() {} }\n",
            "src/b.ts": "export default class { paint() {} }\n",
            "src/main.ts": (
                "import W from './a';\n"
                "export function run() { const w = new W(); w.paint(); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "default.paint"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "default.paint"), edges)

    def test_anonymous_default_export_function_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export default function () { return 1; }\n",
            "src/b.ts": "export default function () { return 2; }\n",
            "src/main.ts": (
                "import fn from './a';\n"
                "export function run() { return fn(); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "default"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "default"), edges)

    def test_export_star_ambiguous_name_does_not_guess(self):
        edges = _build_edges({
            "src/x.ts": "export function charge(x: number) { return x; }\n",
            "src/y.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/barrel.ts": "export * from './x';\nexport * from './y';\n",
            "src/main.ts": (
                "import { charge } from './barrel';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        targets = {e[2] for e in edges if e[1] == "run"}
        self.assertNotIn("src/x.ts", targets)
        self.assertNotIn("src/y.ts", targets)

    def test_export_star_unique_name_still_resolves(self):
        edges = _build_edges({
            "src/x.ts": "export function charge(x: number) { return x; }\n",
            "src/y.ts": "export function other(x: number) { return x * 2; }\n",
            "src/barrel.ts": "export * from './x';\nexport * from './y';\n",
            "src/main.ts": (
                "import { charge } from './barrel';\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/x.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/y.ts", "other"), edges)

    def test_ts_require_destructuring_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "const { charge } = require('./a');\n"
                "export function run() { return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_ts_require_aliased_destructuring_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "const { charge: pay } = require('./a');\n"
                "export function run() { return pay(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_ts_import_equals_require_namespace_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "import svc = require('./a');\n"
                "export function run() { return svc.charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)

    def test_ts_require_namespace_member_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "const svc = require('./a');\n"
                "export function run() { return svc.charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), edges)


class CommonJSObjectExportClassTests(unittest.TestCase):
    def test_cjs_object_member_class_new_resolves(self):
        edges = _build_edges({
            "src/a.js": "module.exports = { Widget: class { paint() {} } };\n",
            "src/b.js": "module.exports = { Widget: class { paint() {} } };\n",
            "src/main.js": (
                "const svc = require('./a');\n"
                "function run() { const w = new svc.Widget(); w.paint(); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "Widget"), edges)
        self.assertIn(("src/main.js", "run", "src/a.js", "Widget.paint"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "Widget"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "Widget.paint"), edges)

    def test_ts_namespace_new_class_resolves(self):
        edges = _build_edges({
            "src/a.ts": "export class Widget { paint() {} }\n",
            "src/b.ts": "export class Widget { paint() {} }\n",
            "src/main.ts": (
                "import * as ns from './a';\n"
                "export function run() { const w = new ns.Widget(); w.paint(); }\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "Widget"), edges)
        self.assertIn(("src/main.ts", "run", "src/a.ts", "Widget.paint"), edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "Widget.paint"), edges)

    def test_cjs_barrel_named_and_namespace_resolve(self):
        edges = _build_edges({
            "src/pricing/service.js": "function charge(x) { return x; }\nmodule.exports = { charge };\n",
            "src/pricing/index.js": "module.exports = require('./service');\n",
            "src/other.js": "module.exports = { charge(x) { return x * 2; } };\n",
            "src/main.js": (
                "const { charge } = require('./pricing');\n"
                "const pricing = require('./pricing');\n"
                "function run() { pricing.charge(1); return charge(1); }\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/pricing/service.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/other.js", "charge"), edges)

    def test_direct_require_member_call_resolves(self):
        edges = _build_edges({
            "src/a.js": "function charge(x) { return x; }\nmodule.exports = { charge };\n",
            "src/b.js": "function charge(x) { return x * 2; }\nmodule.exports = { charge };\n",
            "src/main.js": "function run() { return require('./a').charge(1); }\n",
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), edges)

    def test_dynamic_import_destructuring_resolves_js_and_ts(self):
        js_edges = _build_edges({
            "src/a.js": "export function charge(x) { return x; }\n",
            "src/b.js": "export function charge(x) { return x * 2; }\n",
            "src/main.js": (
                "async function run() {\n"
                "  const { charge } = await import('./a');\n"
                "  return charge(1);\n"
                "}\n"
            ),
        })
        self.assertIn(("src/main.js", "run", "src/a.js", "charge"), js_edges)
        self.assertNotIn(("src/main.js", "run", "src/b.js", "charge"), js_edges)
        ts_edges = _build_edges({
            "src/a.ts": "export function charge(x: number) { return x; }\n",
            "src/b.ts": "export function charge(x: number) { return x * 2; }\n",
            "src/main.ts": (
                "export async function run() {\n"
                "  const { charge } = await import('./a');\n"
                "  return charge(1);\n"
                "}\n"
            ),
        })
        self.assertIn(("src/main.ts", "run", "src/a.ts", "charge"), ts_edges)
        self.assertNotIn(("src/main.ts", "run", "src/b.ts", "charge"), ts_edges)


if __name__ == "__main__":
    unittest.main()
