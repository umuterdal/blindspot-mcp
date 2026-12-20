"""Regression tests for Vue/Svelte single-file component script indexing."""

import os
import sqlite3
import tempfile
import unittest


def _build_index(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            symbols = conn.execute(
                "SELECT symbol_id, type, line, end_line FROM symbols"
            ).fetchall()
            edges = conn.execute(
                """
                SELECT sc.symbol_id, cl.symbol_id
                FROM refs r
                JOIN symbols sc ON sc.symbol_id = r.caller_symbol_id
                JOIN symbols cl ON cl.symbol_id = r.called_symbol_id
                """
            ).fetchall()
            files_rows = conn.execute(
                "SELECT path, language FROM files"
            ).fetchall()
        return symbols, edges, files_rows
    finally:
        tmp.cleanup()


class VueSvelteScriptIndexingTests(unittest.TestCase):
    def test_vue_script_setup_ts_symbols_and_lines(self):
        content = (
            "<template>\n"
            '  <button @click="go()">Pay</button>\n'
            "  <div>function fake() {}</div>\n"
            "</template>\n"
            "\n"
            '<script setup lang="ts">\n'
            "import { Wallet } from './wallet'\n"
            "const w: Wallet = new Wallet()\n"
            "w.pay()\n"
            "function go() { make().pay() }\n"
            "</script>\n"
        )
        symbols, _edges, _files = _build_index({
            "src/App.vue": content,
            "src/wallet.ts": (
                "export class Wallet { pay() {} }\n"
                "export function make(): Wallet { return new Wallet() }\n"
            ),
        })
        by_id = {row[0]: row for row in symbols}
        self.assertIn("src/App.vue::go", by_id)
        self.assertEqual(by_id["src/App.vue::go"][1], "function")
        # Line numbers refer to the original file, not the script body.
        self.assertEqual(by_id["src/App.vue::go"][2], 10)
        self.assertEqual(by_id["src/App.vue::go"][3], 10)
        # Template text must not produce bogus symbols.
        self.assertNotIn("src/App.vue::fake", by_id)
        self.assertFalse(any("fake" in row[0] for row in symbols))

    def test_vue_plain_script_javascript(self):
        symbols, _edges, _files = _build_index({
            "src/Plain.vue": (
                "<template><p>hi</p></template>\n"
                "<script>\n"
                "function plain() {}\n"
                "const f = () => plain()\n"
                "</script>\n"
            ),
        })
        by_id = {row[0]: row for row in symbols}
        self.assertIn("src/Plain.vue::plain", by_id)
        self.assertEqual(by_id["src/Plain.vue::plain"][2], 3)

    def test_svelte_script_ts_symbols(self):
        symbols, _edges, _files = _build_index({
            "src/Card.svelte": (
                '<script lang="ts">\n'
                "import { Wallet } from './wallet'\n"
                "let w: Wallet = new Wallet()\n"
                "function pay() { w.pay() }\n"
                "</script>\n"
                "<button on:click={pay}>Pay</button>\n"
            ),
            "src/wallet.ts": "export class Wallet { pay() {} }\n",
        })
        by_id = {row[0]: row for row in symbols}
        self.assertIn("src/Card.svelte::pay", by_id)
        self.assertEqual(by_id["src/Card.svelte::pay"][2], 4)
        self.assertNotIn("src/Card.svelte::on", by_id)

    def test_vue_no_script_block_produces_no_symbols(self):
        symbols, _edges, files = _build_index({
            "src/No.vue": "<template>\n<p>function nope() {}</p>\n</template>\n",
        })
        self.assertEqual(symbols, [])
        self.assertEqual(
            [(path, language) for path, language in files],
            [("src/No.vue", "vue")],
        )

    def test_vue_to_ts_cross_file_wallet_pay_edge(self):
        _symbols, edges, _files = _build_index({
            "src/App.vue": (
                "<template><p>Pay</p></template>\n"
                '<script setup lang="ts">\n'
                "import { Wallet } from './wallet'\n"
                "const w: Wallet = new Wallet()\n"
                "w.pay()\n"
                "function go() { make().pay() }\n"
                "</script>\n"
            ),
            "src/wallet.ts": (
                "export class Wallet { pay() {} }\n"
                "export function make(): Wallet { return new Wallet() }\n"
            ),
        })
        self.assertIn(
            ("src/App.vue::go", "src/wallet.ts::Wallet.pay"),
            set(edges),
        )

    def test_vue_dual_script_blocks_and_external_src(self):
        symbols, _edges, _files = _build_index({
            "src/Dual.vue": (
                '<script src="./external.ts"></script>\n'
                '<script context="module">\n'
                "function moduleFn() {}\n"
                "</script>\n"
                "<script>\n"
                "function setupFn() {}\n"
                "</script>\n"
            ),
        })
        by_id = {row[0]: row for row in symbols}
        self.assertIn("src/Dual.vue::moduleFn", by_id)
        self.assertIn("src/Dual.vue::setupFn", by_id)
        self.assertEqual(by_id["src/Dual.vue::setupFn"][2], 6)

    def test_factory_routes_vue_svelte_to_sfc_strategy(self):
        from blindspot.indexing.strategies.strategy_factory import StrategyFactory
        from blindspot.indexing.strategies.sfc_strategy import SfcParsingStrategy

        factory = StrategyFactory()
        vue = factory.get_strategy(".vue", file_path="src/App.vue")
        svelte = factory.get_strategy(".svelte", file_path="src/App.svelte")
        self.assertIsInstance(vue, SfcParsingStrategy)
        self.assertIsInstance(svelte, SfcParsingStrategy)
        self.assertIn(".vue", factory.get_specialized_extensions())
        self.assertIn(".svelte", factory.get_specialized_extensions())
        self.assertNotIn(".vue", factory.get_fallback_extensions())


if __name__ == "__main__":
    unittest.main()
