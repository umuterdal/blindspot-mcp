"""
Laravel Blade template parsing strategy.
Extracts sections, components, slots, Alpine.js data, and Blade directives.
"""

import re
import logging
from typing import Dict, List, Tuple, Optional
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo

logger = logging.getLogger(__name__)


class BladeParsingStrategy(ParsingStrategy):
    """Laravel Blade template parsing strategy using regex patterns."""

    # Blade directive patterns
    SECTION_PATTERN = re.compile(r"@section\(\s*['\"]([^'\"]+)['\"]\s*(?:,[^)]*)?\)")
    YIELD_PATTERN = re.compile(r"@yield\(\s*['\"]([^'\"]+)['\"]\s*(?:,[^)]*)?\)")
    EXTENDS_PATTERN = re.compile(r"@extends\(\s*['\"]([^'\"]+)['\"]")
    INCLUDE_PATTERN = re.compile(r"@include(?:If)?\(\s*['\"]([^'\"]+)['\"]")
    INCLUDE_CONDITIONAL_PATTERN = re.compile(
        r"@include(?:When|Unless)\([^\n]*,\s*['\"]([^'\"]+)['\"]\s*(?=[,)])"
    )
    INCLUDE_FIRST_PATTERN = re.compile(
        r"@includeFirst\(\s*(?:\[\s*|[^\n'\"\[]*)['\"]([^'\"]+)['\"]"
    )
    EACH_PATTERN = re.compile(r"@each\(\s*['\"]([^'\"]+)['\"]")
    # Namespaced components (<x-mail::message>); <x-slot> is handled separately.
    COMPONENT_PATTERN = re.compile(r'<x-([\w.-]+(?:::[\w.-]+)?)([^>]*?)/?>', re.DOTALL)
    PUSH_PATTERN = re.compile(r"@(?:push|pushOnce|prepend)\(['\"]([^'\"]+)['\"]\)")
    STACK_PATTERN = re.compile(r"@stack\(['\"]([^'\"]+)['\"]\)")
    LIVEWIRE_PATTERN = re.compile(r"@livewire\(\s*['\"]([^'\"]+)['\"]")
    LIVEWIRE_TAG_PATTERN = re.compile(r"<livewire:([\w.-]+)")
    SLOT_PATTERN = re.compile(
        r"<x-slot\b[^>]*?\bname=['\"]([^'\"]+)['\"][^>]*>|<x-slot:([\w-]+)"
    )

    # Alpine.js patterns
    ALPINE_COMPONENT_PATTERN = re.compile(r"""x-data=["']([a-zA-Z_]\w*)\(""")
    ALPINE_GLOBAL_DATA_PATTERN = re.compile(r"Alpine\.data\(['\"](\w+)['\"]")
    ALPINE_STORE_PATTERN = re.compile(r"Alpine\.store\(['\"](\w+)['\"]")

    # Alpine.js directive patterns
    ALPINE_EVENT_NAMES = frozenset({
        "click", "submit", "keyup", "keydown", "input", "change", "blur",
        "focus", "mouseover", "mouseenter", "mouseleave", "scroll", "load",
        "dblclick", "contextmenu", "wheel", "touchstart", "touchend", "drop",
        "dragover", "dragleave", "dragstart", "dragend", "keypress", "reset",
        "toggle",
    })
    ALPINE_EVENT_PATTERN = re.compile(
        r'(x-on:|(?<![\w.%+-])@)([a-zA-Z][a-zA-Z0-9_-]*)'
        r'(?:\.[a-zA-Z0-9_-]+)*\s*='
    )
    ALPINE_MODEL_PATTERN = re.compile(r'x-model(?:\.[\w.]+)?="([^"]+)"')
    ALPINE_REF_PATTERN = re.compile(r'x-ref="([^"]+)"')
    ALPINE_REFS_USAGE_PATTERN = re.compile(r'\$refs\.(\w+)')
    ALPINE_STORE_USAGE_PATTERN = re.compile(r'\$store\.(\w+)')
    ALPINE_TELEPORT_PATTERN = re.compile(r'x-teleport="([^"]+)"')

    # Blade component patterns
    PROPS_PATTERN = re.compile(r"@props\s*\(\s*\[")
    SLOT_USAGE_PATTERN = re.compile(r"\{\{\s*\$slot\s*\}\}")
    DISPATCH_PATTERN = re.compile(r"\$dispatch\(['\"]([^'\"]+)['\"]")

    # Route reference pattern (handles optional parameter array)
    ROUTE_PATTERN = re.compile(r"route\(\s*['\"]([^'\"]+)['\"]\s*(?:,[^)]*)?\)")

    @staticmethod
    def _extract_xdata_objects(content: str) -> List[dict]:
        """
        Extract x-data inline objects using brace counting to handle
        multi-line, nested objects, and methods.
        Returns list of dicts with 'start', 'end', 'line', 'body'.
        """
        results = []
        # Find x-data=" or x-data=' followed by {
        pattern = re.compile(r"""x-data\s*=\s*(["'])""")
        for m in pattern.finditer(content):
            quote = m.group(1)
            start_pos = m.end()  # position after the opening quote
            # Check if next non-space char is {
            rest = content[start_pos:]
            stripped = rest.lstrip()
            if not stripped.startswith('{'):
                continue  # named component like x-data="componentName()", skip
            brace_start = start_pos + (len(rest) - len(stripped))
            # Count braces
            depth = 0
            i = brace_start
            in_string = None
            escape_next = False
            while i < len(content):
                ch = content[i]
                if escape_next:
                    escape_next = False
                    i += 1
                    continue
                if ch == '\\':
                    escape_next = True
                    i += 1
                    continue
                if in_string:
                    if ch == in_string:
                        in_string = None
                elif ch in ("'", '"', '`'):
                    # Don't enter string mode for the outer quote delimiter
                    # if we encounter the outer quote AND depth==0, that's end
                    if ch == quote and depth == 0:
                        break
                    in_string = ch
                elif ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        body = content[brace_start:i + 1]
                        line = content[:m.start()].count('\n') + 1
                        results.append({
                            'start': m.start(),
                            'end': i + 1,
                            'line': line,
                            'body': body,
                        })
                        break
                i += 1
        return results

    @staticmethod
    def _split_top_level(arguments: str) -> List[str]:
        """Split a PHP argument list on top-level commas only."""
        parts: List[str] = []
        buf: List[str] = []
        depth = 0
        quote: Optional[str] = None
        i = 0
        while i < len(arguments):
            ch = arguments[i]
            if quote:
                buf.append(ch)
                if ch == '\\' and i + 1 < len(arguments):
                    buf.append(arguments[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch in "([{":
                depth += 1
                buf.append(ch)
            elif ch in ")]}":
                depth -= 1
                buf.append(ch)
            elif ch == ',' and depth == 0:
                parts.append(''.join(buf).strip())
                buf = []
            else:
                buf.append(ch)
            i += 1
        if buf:
            parts.append(''.join(buf).strip())
        return [part for part in parts if part]

    def _extract_props_arrays(self, content: str) -> List[Tuple[str, int]]:
        """Return ``(inner, line)`` for each balanced ``@props([ ... ])``."""
        results: List[Tuple[str, int]] = []
        for match in self.PROPS_PATTERN.finditer(content):
            start = match.end() - 1  # index of the opening '['
            depth = 0
            quote: Optional[str] = None
            i = start
            while i < len(content):
                ch = content[i]
                if quote:
                    if ch == '\\':
                        i += 2
                        continue
                    if ch == quote:
                        quote = None
                elif ch in ("'", '"'):
                    quote = ch
                elif ch == '[':
                    depth += 1
                elif ch == ']':
                    depth -= 1
                    if depth == 0:
                        line = content[:match.start()].count('\n') + 1
                        results.append((content[start + 1:i], line))
                        break
                i += 1
        return results

    @staticmethod
    def _identifier_name(raw_name: str) -> str:
        """Convert a Blade artifact name into a valid dotted symbol name."""
        cleaned = raw_name.replace("::", ".")
        segments: List[str] = []
        for segment in cleaned.split("."):
            segment = re.sub(r"[^\w]", "_", segment)
            if not segment:
                continue
            if segment[0].isdigit():
                segment = f"_{segment}"
            segments.append(segment)
        return ".".join(segments)

    def _add_artifact_symbol(
        self,
        symbols: Dict[str, SymbolInfo],
        file_path: str,
        raw_name: str,
        symbol_type: str,
        line: int,
        signature: str,
        artifact_names: Optional[List[str]] = None,
    ) -> None:
        """Register an artifact as a normal SymbolInfo with an identifier name."""
        name = self._identifier_name(raw_name)
        if not name:
            return
        if artifact_names is not None and name not in artifact_names:
            artifact_names.append(name)
        symbol_id = self._create_symbol_id(file_path, name)
        if symbol_id not in symbols:
            symbols[symbol_id] = SymbolInfo(
                type=symbol_type,
                file=file_path,
                line=line,
                signature=signature,
            )

    def get_language_name(self) -> str:
        return "blade"

    def get_supported_extensions(self) -> List[str]:
        return []  # Registered manually for .blade.php

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Blade template and extract structural information."""
        symbols = {}
        artifact_names: List[str] = []
        sections = []
        components = []
        imports = []  # extends, includes
        yields = []
        alpine_components = []
        alpine_inline_data = []
        alpine_stores = []
        alpine_global_components = []
        alpine_events = []
        alpine_refs = []
        alpine_models = []
        alpine_teleports = []
        alpine_store_usages = []
        routes = []
        props = []
        dispatched_events = []
        stacks = []
        livewire_components = []
        has_slot = False

        lines = content.split('\n')

        # Extract parent layout
        for match in self.EXTENDS_PATTERN.finditer(content):
            imports.append(f"extends:{match.group(1)}")

        # Extract includes
        for match in self.INCLUDE_PATTERN.finditer(content):
            imports.append(f"include:{match.group(1)}")
        for match in self.INCLUDE_CONDITIONAL_PATTERN.finditer(content):
            imports.append(f"include:{match.group(1)}")
        for match in self.INCLUDE_FIRST_PATTERN.finditer(content):
            imports.append(f"include:{match.group(1)}")
        for match in self.EACH_PATTERN.finditer(content):
            imports.append(f"include:{match.group(1)}")

        # Extract sections
        for match in self.SECTION_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            sections.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"section.{name}", "section", line,
                f"@section('{name}')", artifact_names,
            )

        # Extract yields
        for match in self.YIELD_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            yields.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"yield.{name}", "yield", line,
                f"@yield('{name}')", artifact_names,
            )

        # Extract Blade components (<x-...>) with attributes
        component_attributes = {}
        attr_re = re.compile(r'(:?)([\w._-]+)\s*=\s*["\']')
        for match in self.COMPONENT_PATTERN.finditer(content):
            name = match.group(1)
            if name == "slot":
                continue  # slots are extracted by SLOT_PATTERN
            attrs_str = match.group(2)
            line = content[:match.start()].count('\n') + 1
            if name not in components:
                components.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"component.{name}", "component", line,
                f"<x-{name}>", artifact_names,
            )
            # Extract attributes
            if attrs_str.strip():
                if name not in component_attributes:
                    component_attributes[name] = []
                existing_names = {a["name"] for a in component_attributes[name]}
                for am in attr_re.finditer(attrs_str):
                    bound = am.group(1) == ':'
                    attr_name = am.group(2)
                    if attr_name not in existing_names:
                        component_attributes[name].append({"name": attr_name, "bound": bound})
                        existing_names.add(attr_name)

        # Extract push/pushOnce/prepend and stack
        for match in self.PUSH_PATTERN.finditer(content):
            imports.append(f"push:{match.group(1)}")

        # Extract Livewire components
        for match in self.LIVEWIRE_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            if name not in livewire_components:
                livewire_components.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"livewire.{name}", "livewire", line,
                f"@livewire('{name}')", artifact_names,
            )
        for match in self.LIVEWIRE_TAG_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            if name not in livewire_components:
                livewire_components.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"livewire.{name}", "livewire", line,
                f"<livewire:{name}>", artifact_names,
            )

        # Extract Alpine.js components
        for match in self.ALPINE_COMPONENT_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            alpine_components.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"alpine.component.{name}", "alpine_component",
                line, f'x-data="{name}()"', artifact_names,
            )

        # Extract Alpine.js inline x-data objects using brace-counting (multi-line safe)
        for xdata in self._extract_xdata_objects(content):
            obj_str = xdata['body']
            line = xdata['line']
            # Extract top-level property/method names from the object
            # Match "name:" at the start or after '{', comma or newline
            prop_names = re.findall(
                r'(?:^|[{,\n])\s*(\w+)\s*(?::|(?:\([^)]*\)\s*\{))', obj_str
            )
            label = ', '.join(prop_names[:5])
            if len(prop_names) > 5:
                label += ', ...'
            alpine_inline_data.append({"line": line, "properties": prop_names, "label": label})
            self._add_artifact_symbol(
                symbols, file_path, f"alpine.inline.line{line}", "alpine_inline",
                line, f'x-data="{{ {label} }}"', artifact_names,
            )

        # Extract Alpine.data() global component definitions
        for match in self.ALPINE_GLOBAL_DATA_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            alpine_global_components.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"alpine.global.{name}",
                "alpine_global_component", line,
                f"Alpine.data('{name}')", artifact_names,
            )

        # Extract Alpine.store() definitions
        for match in self.ALPINE_STORE_PATTERN.finditer(content):
            name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            alpine_stores.append(name)
            self._add_artifact_symbol(
                symbols, file_path, f"alpine.store.{name}", "alpine_store",
                line, f"Alpine.store('{name}')", artifact_names,
            )

        # Extract @props (component interface)
        for props_str, line in self._extract_props_arrays(content):
            indexed_props: List[str] = []
            assoc_props: List[str] = []
            for entry in self._split_top_level(props_str):
                assoc = re.match(r"^['\"](\w+)['\"]\s*=>", entry)
                if assoc:
                    assoc_props.append(assoc.group(1))
                    continue
                indexed = re.match(r"^['\"](\w+)['\"]$", entry)
                if indexed:
                    indexed_props.append(indexed.group(1))
            for prop_name in indexed_props + assoc_props:
                if prop_name not in props:
                    props.append(prop_name)
                self._add_artifact_symbol(
                    symbols, file_path, f"prop.{prop_name}", "prop", line,
                    f"@props(['{prop_name}'])", artifact_names,
                )

        # Extract @stack declarations
        for match in self.STACK_PATTERN.finditer(content):
            name = match.group(1)
            stacks.append(name)

        # Extract $dispatch events
        for match in self.DISPATCH_PATTERN.finditer(content):
            event = match.group(1)
            if event not in dispatched_events:
                dispatched_events.append(event)

        # Extract Alpine event handlers (x-on: and @click/@submit etc)
        for match in self.ALPINE_EVENT_PATTERN.finditer(content):
            prefix, event = match.group(1), match.group(2)
            if prefix != "x-on:" and event not in self.ALPINE_EVENT_NAMES:
                continue
            line = content[:match.start()].count('\n') + 1
            if event not in alpine_events:
                alpine_events.append(event)
            self._add_artifact_symbol(
                symbols, file_path, f"alpine.event.{event}", "alpine_event",
                line, f"@{event}", artifact_names,
            )

        # Extract x-model bindings
        for match in self.ALPINE_MODEL_PATTERN.finditer(content):
            model = match.group(1)
            if model not in alpine_models:
                alpine_models.append(model)

        # Extract x-ref definitions and $refs usages
        for match in self.ALPINE_REF_PATTERN.finditer(content):
            ref = match.group(1)
            if ref not in alpine_refs:
                alpine_refs.append(ref)
        for match in self.ALPINE_REFS_USAGE_PATTERN.finditer(content):
            ref = match.group(1)
            if ref not in alpine_refs:
                alpine_refs.append(ref)

        # Extract $store usages
        for match in self.ALPINE_STORE_USAGE_PATTERN.finditer(content):
            store = match.group(1)
            if store not in alpine_store_usages:
                alpine_store_usages.append(store)

        # Extract x-teleport targets
        for match in self.ALPINE_TELEPORT_PATTERN.finditer(content):
            target = match.group(1)
            if target not in alpine_teleports:
                alpine_teleports.append(target)

        # Check for {{ $slot }} usage
        if self.SLOT_USAGE_PATTERN.search(content):
            has_slot = True

        # Extract route references
        for match in self.ROUTE_PATTERN.finditer(content):
            route_name = match.group(1)
            line = content[:match.start()].count('\n') + 1
            if route_name not in routes:
                routes.append(route_name)
            self._add_artifact_symbol(
                symbols, file_path, f"route.{route_name}", "route", line,
                f"route('{route_name}')", artifact_names,
            )

        # Extract slots
        for match in self.SLOT_PATTERN.finditer(content):
            name = match.group(1) or match.group(2)
            if name:
                line = content[:match.start()].count('\n') + 1
                self._add_artifact_symbol(
                    symbols, file_path, f"slot.{name}", "slot", line,
                    f"<x-slot:{name}>", artifact_names,
                )

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(lines),
            symbols={
                "sections": sections,
                "components": components,
                "component_attributes": component_attributes,
                "yields": yields,
                "alpine_components": alpine_components,
                "alpine_inline_data": alpine_inline_data,
                "alpine_global_components": alpine_global_components,
                "alpine_stores": alpine_stores,
                "alpine_events": alpine_events,
                "alpine_refs": alpine_refs,
                "alpine_models": alpine_models,
                "alpine_teleports": alpine_teleports,
                "alpine_store_usages": alpine_store_usages,
                "routes": routes,
                "props": props,
                "dispatched_events": dispatched_events,
                "stacks": stacks,
                "livewire": livewire_components,
                "has_slot": has_slot,
                # Full identifier names of extracted artifacts so the file
                # summary's symbol pools can expose them.
                "functions": artifact_names,
            },
            imports=imports,
        )

        return symbols, file_info
