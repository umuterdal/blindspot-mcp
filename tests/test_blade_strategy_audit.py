import tempfile
import unittest
from pathlib import Path

from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager
from blindspot.indexing.strategies.blade_strategy import BladeParsingStrategy


class BladeStrategyAuditTests(unittest.TestCase):
    def setUp(self):
        self.strategy = BladeParsingStrategy()

    def _parse(self, content, path="resources/views/home.blade.php"):
        return self.strategy.parse_file(path, content)

    # ── Regex fixes ──────────────────────────────────────────────

    def test_include_directives_with_conditional_and_placeholder_arguments(self):
        content = (
            "@include('partials.header')\n"
            "@includeIf('partials.maybe')\n"
            "@includeWhen($c, 'partials.x')\n"
            "@includeUnless($c, 'partials.y')\n"
            "@includeFirst(['partials.first', 'partials.second'])\n"
            "@each('partials.row', $rows, 'row')\n"
        )
        _symbols, file_info = self._parse(content)
        self.assertIn("include:partials.header", file_info.imports)
        self.assertIn("include:partials.maybe", file_info.imports)
        self.assertIn("include:partials.x", file_info.imports)
        self.assertIn("include:partials.y", file_info.imports)
        self.assertIn("include:partials.first", file_info.imports)
        self.assertIn("include:partials.row", file_info.imports)

    def test_section_and_yield_with_second_argument(self):
        content = (
            "@section('title', 'Page')\n"
            "@section('content')\n"
            "@yield('title', 'Default')\n"
        )
        symbols, file_info = self._parse(content)
        self.assertEqual(file_info.symbols["sections"], ["title", "content"])
        self.assertEqual(file_info.symbols["yields"], ["title"])
        self.assertIn("resources/views/home.blade.php::section.title", symbols)

    def test_slot_with_extra_attributes_and_colon_syntax(self):
        content = (
            '<x-slot name="header" class="x">h</x-slot>\n'
            '<x-slot:footer>f</x-slot:footer>\n'
        )
        symbols, _file_info = self._parse(content)
        self.assertIn("resources/views/home.blade.php::slot.header", symbols)
        self.assertIn("resources/views/home.blade.php::slot.footer", symbols)
        # <x-slot> must not be parsed as a component.
        self.assertEqual(symbols["resources/views/home.blade.php::slot.header"].type, "slot")

    def test_namespaced_component_and_slot_not_component(self):
        content = (
            '<x-mail::message>hi</x-mail::message>\n'
            '<x-slot name="header">h</x-slot>\n'
            '<x-alert type="error" :message="$msg"/>\n'
        )
        symbols, file_info = self._parse(content)
        self.assertIn("mail::message", file_info.symbols["components"])
        self.assertIn("alert", file_info.symbols["components"])
        self.assertNotIn("slot", file_info.symbols["components"])
        self.assertNotIn("mail", file_info.symbols["components"])
        self.assertEqual(
            symbols["resources/views/home.blade.php::component.mail.message"].type,
            "component",
        )

    def test_props_with_nested_comma_arguments(self):
        content = (
            "@props(['label' => __('common.name', ['name' => $name]), 'color'])\n"
        )
        symbols, file_info = self._parse(content)
        self.assertEqual(sorted(file_info.symbols["props"]), ["color", "label"])
        self.assertIn("resources/views/home.blade.php::prop.label", symbols)
        self.assertIn("resources/views/home.blade.php::prop.color", symbols)
        self.assertNotIn("resources/views/home.blade.php::prop.name", symbols)

    def test_route_with_parameters(self):
        content = "{{ route('orders.show', ['order' => $order]) }}\n"
        symbols, file_info = self._parse(content)
        self.assertEqual(file_info.symbols["routes"], ["orders.show"])
        self.assertIn("resources/views/home.blade.php::route.orders.show", symbols)

    def test_alpine_events_ignore_emails_and_directive_modifiers(self):
        content = (
            '<a href="mailto:test@example.com">test@example.com</a>\n'
            '<button @click.prevent.stop="open = true">x</button>\n'
            '<input x-on:keyup.enter="save()" @custom-not-an-event="x()">\n'
            '<span x-on:custom-event="y()" @submit="done()">s</span>\n'
        )
        _symbols, file_info = self._parse(content)
        events = file_info.symbols["alpine_events"]
        self.assertIn("click", events)
        self.assertIn("keyup", events)
        self.assertIn("submit", events)
        self.assertIn("custom-event", events)
        self.assertNotIn("example", events)
        self.assertNotIn("custom-not-an-event", events)
        self.assertNotIn("click.prevent.stop", events)

    def test_inline_xdata_first_key_captured(self):
        content = '<div x-data="{ open: false, close() { this.open = false }, label: 1 }"></div>\n'
        _symbols, file_info = self._parse(content)
        inline = file_info.symbols["alpine_inline_data"]
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0]["properties"], ["open", "close", "label"])

    def test_push_once_prepend_livewire_extracted(self):
        content = (
            "@push('scripts')@endpush\n"
            "@pushOnce('scripts')@endpush\n"
            "@prepend('scripts')@endpush\n"
            "@livewire('counter')\n"
            "<livewire:other-counter />\n"
        )
        symbols, file_info = self._parse(content)
        self.assertEqual(file_info.imports.count("push:scripts"), 3)
        self.assertIn("counter", file_info.symbols["livewire"])
        self.assertIn("other-counter", file_info.symbols["livewire"])
        self.assertIn("resources/views/home.blade.php::livewire.counter", symbols)
        self.assertIn("resources/views/home.blade.php::livewire.other_counter", symbols)

    # ── Artifact persistence ─────────────────────────────────────

    def test_artifacts_are_valid_symbols_with_own_types(self):
        content = (
            "@section('content')\n"
            "<x-alert/>\n"
            "<x-mail::message>hi</x-mail::message>\n"
            "@props(['label', 'color'])\n"
            "@livewire('counter')\n"
            "@yield('title')\n"
            '@click="open = true"' + "\n"
            "{{ route('orders.show', ['order' => $order]) }}\n"
            "@endSection\n"
        )
        symbols, _file_info = self._parse(content)
        expected = {
            "resources/views/home.blade.php::section.content": "section",
            "resources/views/home.blade.php::component.alert": "component",
            "resources/views/home.blade.php::component.mail.message": "component",
            "resources/views/home.blade.php::prop.label": "prop",
            "resources/views/home.blade.php::prop.color": "prop",
            "resources/views/home.blade.php::livewire.counter": "livewire",
            "resources/views/home.blade.php::alpine.event.click": "alpine_event",
            "resources/views/home.blade.php::route.orders.show": "route",
        }
        for symbol_id, symbol_type in expected.items():
            self.assertIn(symbol_id, symbols)
            self.assertEqual(symbols[symbol_id].type, symbol_type)

    def test_get_file_summary_returns_blade_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "resources/views").mkdir(parents=True)
            (root / "resources/views/home.blade.php").write_text(
                "@extends('layouts.app')\n"
                "@section('content')\n"
                "  @include('partials.header')\n"
                '  <x-alert type="error"/>\n'
                "  <x-mail::message>hi</x-mail::message>\n"
                "  @props(['label' => __('common.name', ['name' => $name]), 'color'])\n"
                '  <button @click="open = true" x-data="{ open: false }">x</button>\n'
                "  @livewire('counter')\n"
                "  {{ route('orders.show', ['order' => $order]) }}\n"
                "@endSection\n",
                encoding="utf-8",
            )
            manager = SQLiteIndexManager()
            manager.set_project_path(tmp)
            stats = manager.index_builder.build_index(parallel=False)
            manager._is_loaded = True
            summary = manager.get_file_summary("resources/views/home.blade.php")

        self.assertGreaterEqual(stats["symbols"], 8)
        self.assertEqual(summary["language"], "blade")
        names = {item["name"]: item["type"] for item in summary["functions"]}
        self.assertEqual(names.get("section.content"), "section")
        self.assertEqual(names.get("component.alert"), "component")
        self.assertEqual(names.get("component.mail.message"), "component")
        self.assertEqual(names.get("prop.label"), "prop")
        self.assertEqual(names.get("prop.color"), "prop")
        self.assertEqual(names.get("livewire.counter"), "livewire")
        self.assertEqual(names.get("alpine.event.click"), "alpine_event")
        self.assertEqual(names.get("route.orders.show"), "route")
        self.assertNotIn("prop.name", names)
        self.assertEqual(summary["symbol_count"], len(summary["functions"]))


if __name__ == "__main__":
    unittest.main()
