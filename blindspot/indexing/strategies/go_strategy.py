"""
Go parsing strategy using regex patterns.
"""

import re
from typing import Dict, List, Set, Tuple, Optional
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo


# Go language keywords and common built-ins that syntactically look like calls
# but must never be treated as cross-file references.
# Call-site candidates: identifier followed by `(` or optional type args `[..](`.
_GO_CALL_SITE_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\(")

_GO_CALL_BLACKLIST: Set[str] = {
    "if", "for", "switch", "return", "defer", "go", "select",
    "append", "cap", "close", "copy", "delete", "len", "make",
    "new", "panic", "print", "println", "recover", "range",
}

# `switch x := v.(type) {` — binds x inside each single-type case.
_GO_TYPE_SWITCH_RE = re.compile(
    r'\bswitch\s+([A-Za-z_]\w*)\s*:=\s*[^;{}]+?\.\s*\(\s*type\s*\)\s*\{'
)

# `if w, ok := v.(*Wallet); ok {` — w has type Wallet in the if body.
_GO_IF_TYPE_ASSERT_RE = re.compile(
    r'\bif\s+([A-Za-z_]\w*)\s*(?:,\s*[A-Za-z_]\w*\s*)?:=\s*'
    r'[^;{}]+?\.\s*\(\s*\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\s*\)\s*;'
)

# `w := v.(*Wallet)` / `w, ok := v.(*Wallet)` — single type assertion
# assignment. Skips ``switch x := v.(type)`` and `if` forms (handled by
# their dedicated patterns) since those need block-scoped restore.
_GO_TYPE_ASSERT_ASSIGN_RE = re.compile(
    r'(?:^\s*|[;{]\s*)([A-Za-z_]\w*)\s*(?:,\s*[A-Za-z_]\w*\s*)?:=\s*'
    r'(?!switch\b)[^;{}\n]+?\.\s*\(\s*\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\s*\)'
    r'\s*(?:;|$)'
)

_GO_CASE_CLAUSE_RE = re.compile(r'^(case\b([^:]*):|default\s*:)')
_GO_CASE_TYPE_RE = re.compile(
    r'^(?:\[\])?\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)$'
)

# `for _, w := range ws {` — the value variable takes the collection's
# element type (a single variable is an index/key, never the element).
_GO_RANGE_RE = re.compile(
    r'\bfor\s+([^;{}\n]+?)\s*(?::=|=)\s*range\s+'
    r'([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*(?=\{)'
)

# `w := <-ch` / `w, ok := <-ch` / `w := <-h.Ch` — the received value takes
# the channel's element type. The negative lookbehinds keep `ok` in
# `w, ok :=` from being treated as the received variable.
_GO_CHAN_RECV_RE = re.compile(
    r'(?<![,])(?<!,\s)\b([A-Za-z_]\w*)\s*(?:,\s*[A-Za-z_]\w*\s*)?:=\s*'
    r'<-\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\b'
)

# Predeclared / untyped Go types that carry no concrete receiver type.
_GO_UNKNOWN_ELEM_TYPES: Set[str] = {
    "any", "bool", "byte", "chan", "comparable", "complex64", "complex128",
    "error", "float32", "float64", "func", "int", "int8", "int16", "int32",
    "int64", "interface", "map", "rune", "string", "struct", "uint", "uint8",
    "uint16", "uint32", "uint64", "uintptr",
}

# Marks a container entry whose element is received via a channel (`<-ch`)
# rather than indexed/iterated (`for _, w := range`). Kept internal to the
# strategy so `for w := range ch` can bind the element while `for i := range
# ws` still binds only the key/index.
_GO_CHAN_MARKER = "__chan__:"


class GoParsingStrategy(ParsingStrategy):
    """Go-specific parsing strategy using regex patterns."""

    def get_language_name(self) -> str:
        return "go"

    def get_supported_extensions(self) -> List[str]:
        return ['.go']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Go file using regex patterns."""
        symbols = {}
        functions = []
        lines = content.splitlines()
        # Mask comments and string contents so commented-out declarations are
        # not indexed and `//` inside literals cannot corrupt parsing.
        masked_lines = self._mask_go_source(lines)
        classes = []  # Go doesn't have classes, but we'll track structs/interfaces
        imports = self._extract_go_imports(lines)
        package = None

        for i, line in enumerate(masked_lines):
            line = line.strip()

            # Package declaration
            if line.startswith('package '):
                package = line.split('package ')[1].strip()

            # Function declarations
            elif line.startswith('func '):
                func_match = re.match(r'func\s+(\w+)\s*(?:\[[^\]]*\])?\s*\(', line)
                if func_match:
                    func_name = func_match.group(1)
                    docstring = self._extract_go_comment(lines, i)
                    symbol_id = self._create_symbol_id(file_path, func_name)
                    symbols[symbol_id] = SymbolInfo(
                        type="function",
                        file=file_path,
                        line=i + 1,
                        end_line=self._estimate_go_block_end(lines, i),
                        signature=line,
                        docstring=docstring
                    )
                    functions.append(func_name)

                # Method declarations (func (receiver) methodName): qualify
                # with the receiver type so methods named Start/Close on
                # different receivers do not overwrite each other.
                receiver_match = re.match(
                    r'func\s*\(\s*(\w+)?\s*\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*(\w+)\s*(?:\[[^\]]*\])?\s*\(',
                    line,
                )
                if receiver_match:
                    receiver_type = receiver_match.group(2)
                    method_name = receiver_match.group(3)
                    qualified_name = f"{receiver_type}.{method_name}"
                    docstring = self._extract_go_comment(lines, i)
                    symbol_id = self._create_symbol_id(file_path, qualified_name)
                    symbols[symbol_id] = SymbolInfo(
                        type="method",
                        file=file_path,
                        line=i + 1,
                        end_line=self._estimate_go_block_end(lines, i),
                        signature=line,
                        docstring=docstring
                    )
                    functions.append(qualified_name)

            # Struct declarations
            elif re.match(r'type\s+\w+(?:\[[^\]]*\])?\s+struct\s*\{', line):
                struct_match = re.match(r'type\s+(\w+)(?:\[[^\]]*\])?\s+struct', line)
                if struct_match:
                    struct_name = struct_match.group(1)
                    docstring = self._extract_go_comment(lines, i)
                    symbol_id = self._create_symbol_id(file_path, struct_name)
                    symbols[symbol_id] = SymbolInfo(
                        type="struct",
                        file=file_path,
                        line=i + 1,
                        docstring=docstring
                    )
                    classes.append(struct_name)

            # Interface declarations
            elif re.match(r'type\s+\w+(?:\[[^\]]*\])?\s+interface\s*\{', line):
                interface_match = re.match(r'type\s+(\w+)(?:\[[^\]]*\])?\s+interface', line)
                if interface_match:
                    interface_name = interface_match.group(1)
                    docstring = self._extract_go_comment(lines, i)
                    symbol_id = self._create_symbol_id(file_path, interface_name)
                    symbols[symbol_id] = SymbolInfo(
                        type="interface",
                        file=file_path,
                        line=i + 1,
                        docstring=docstring
                    )
                    classes.append(interface_name)
                    # Index method signatures in the interface body (single-line
                    # ``interface{ Charge(int) int }`` and multi-line forms).
                    self._collect_go_interface_methods(
                        masked_lines, lines, i, file_path,
                        interface_name, symbols, functions,
                    )

        # Grouped declarations: `type (...)`, `const (...)`, `var (...)`.
        self._collect_grouped_go_declarations(
            masked_lines, lines, file_path, symbols, classes, functions,
        )

        # Phase 2: collect pending_calls so cross-file references land in the
        # deep index (refs table) during the build phase.
        pending_calls = self._collect_go_pending_calls(lines, file_path)

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(lines),
            symbols={"functions": functions, "classes": classes},
            imports=imports,
            package=package
        )
        if pending_calls:
            file_info.pending_calls = pending_calls

        return symbols, file_info

    def _collect_grouped_go_declarations(
        self,
        masked_lines: List[str],
        lines: List[str],
        file_path: str,
        symbols: Dict,
        classes: List[str],
        functions: List[str],
    ) -> None:
        """Index grouped `type ( ... )`, `const ( ... )`, `var ( ... )` blocks.

        Go code routinely groups related types/constants in parenthesised
        blocks; the single-line regex pass in parse_file only sees the first
        line (`type (`), so entries inside the block were dropped.
        """
        block_kind: Optional[str] = None
        block_depth = 0
        for idx, masked in enumerate(masked_lines):
            stripped = masked.strip()
            if block_kind is None:
                match = re.match(r'^(type|const|var)\s*\(\s*$', stripped)
                if match:
                    block_kind = match.group(1)
                    block_depth = stripped.count("(") - stripped.count(")")
                continue

            block_depth += stripped.count("(") - stripped.count(")")
            if block_depth <= 0:
                block_kind = None
                continue
            if not stripped or stripped.startswith(")"):
                continue

            if block_kind == "type":
                t_match = re.match(
                    r'^(\w+)(?:\[[^\]]*\])?\s+(struct|interface)\b', stripped
                )
                if t_match:
                    name, kind = t_match.group(1), t_match.group(2)
                    symbol_id = self._create_symbol_id(file_path, name)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type=kind,
                            file=file_path,
                            line=idx + 1,
                            docstring=self._extract_go_comment(lines, idx),
                        )
                        classes.append(name)
                    if kind == "interface":
                        self._collect_go_interface_methods(
                            masked_lines, lines, idx, file_path, name, symbols, functions
                        )
            else:
                c_match = re.match(r'^(\w+)\s*(?:[\w*\[\]{}., ]+)?=', stripped)
                if c_match:
                    name = c_match.group(1)
                    symbol_id = self._create_symbol_id(file_path, name)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type=block_kind,
                            file=file_path,
                            line=idx + 1,
                        )

    def _collect_go_interface_methods(
        self,
        masked_lines: List[str],
        lines: List[str],
        interface_line_index: int,
        file_path: str,
        interface_name: str,
        symbols: Dict,
        functions: List[str],
    ) -> None:
        """Index method signatures declared inside an interface body."""
        start = None
        for idx in range(interface_line_index, len(masked_lines)):
            if "{" in masked_lines[idx]:
                start = idx
                break
        if start is None:
            return
        depth = 0
        for idx in range(start, len(masked_lines)):
            clean = masked_lines[idx]
            depth += clean.count("{") - clean.count("}")
            if idx == start:
                body = clean.split("{", 1)[1]
            else:
                body = clean
            body = body.rsplit("}", 1)[0] if "}" in body else body
            for m in re.finditer(r'^\s*(\w+)\s*\(', body):
                method_name = m.group(1)
                qualified = f"{interface_name}.{method_name}"
                symbol_id = self._create_symbol_id(file_path, qualified)
                if symbol_id not in symbols:
                    symbols[symbol_id] = SymbolInfo(
                        type="method",
                        file=file_path,
                        line=idx + 1,
                        signature=body.strip(),
                    )
                    functions.append(qualified)
                # Single-line body: scan the same line for further signatures
                # too (`interface{ Charge(int) int; Refund(int) int }`).
            if idx == start and "}" in clean:
                for m in re.finditer(r'(?:^|[;{])\s*(\w+)\s*\(', body):
                    method_name = m.group(1)
                    if method_name in ("type", "interface", "struct", "func", "return"):
                        continue
                    qualified = f"{interface_name}.{method_name}"
                    symbol_id = self._create_symbol_id(file_path, qualified)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type="method",
                            file=file_path,
                            line=idx + 1,
                            signature=body.strip(),
                        )
                        functions.append(qualified)
            if depth <= 0:
                break

    def _collect_go_pending_calls(
        self,
        lines: List[str],
        file_path: str,
    ) -> List[Tuple[str, str]]:
        """Emit (caller_symbol_id, called_short_name) pairs via brace tracking.

        Works on comment/string-masked lines so `{`/`}` inside comments,
        raw strings or literals never corrupt depth, and handles one-line
        functions (`func f() { g() }`) by scanning the body on the
        declaration line and resetting the caller immediately.
        """
        pending: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()
        masked = self._mask_go_source(lines)
        imports = self._extract_go_imports(lines)
        import_aliases = self._go_import_aliases(masked, imports)
        local_types: Set[str] = set()
        # Also scan non-masked lines: `{` in a return type like `*Service {`
        # is intact there; masking strips strings only, so use raw lines for
        # declarations and masked lines for brace tracking.
        package_types = self._go_package_type_names(masked)
        type_aliases = self._go_type_aliases(masked, package_types)
        func_returns = self._go_function_return_types(
            masked, type_aliases, package_types
        )
        named_chan_types = self._go_named_channel_types(masked)
        struct_fields = self._go_struct_field_types(masked)
        struct_container_fields = self._go_struct_container_fields(
            masked, named_chan_types
        )
        type_methods = self._go_type_methods(masked)
        interface_methods, interface_embeds, interface_returns = (
            self._go_interface_structure(masked, type_aliases, package_types)
        )
        func_field_returns = self._go_func_field_returns(
            masked, type_aliases, package_types
        )

        current_caller: Optional[str] = None
        current_owner: Optional[str] = None
        var_types: Dict[str, str] = {}
        container_vars: Dict[str, str] = {}
        range_stack: List[Dict] = []
        type_switch_stack: List[Dict] = []
        assertion_stack: List[Dict] = []
        sig_buffer: List[str] = []
        in_signature = False
        depth = 0
        entered_body = False

        def _scan_calls(scope: str, text: str, owner: Optional[str]) -> None:
            for match in _GO_CALL_SITE_RE.finditer(text):
                prefix = text[:match.start()]
                called = self._resolve_go_call(
                    prefix, match.group(1), owner, var_types, import_aliases,
                    local_types, struct_fields, type_methods, func_returns,
                    func_field_returns,
                )
                if not called:
                    continue
                # Embedded in-file interface promotion: `Sub.Pay` ->
                # `Base.Pay` when `Pay` is declared on an embedded interface.
                if "." in called:
                    owner_part, method_part = called.rsplit(".", 1)
                    promoted = self._resolve_go_interface_embedded(
                        owner_part, method_part, interface_methods,
                        interface_embeds, type_aliases,
                    )
                    if promoted:
                        called = promoted
                key = (scope, called)
                if key not in seen:
                    seen.add(key)
                    pending.append(key)

        for clean in masked:
            stripped = clean.strip()

            if current_caller is None:
                if not stripped:
                    if not in_signature:
                        sig_buffer = []
                    continue
                if not in_signature and not stripped.startswith("func "):
                    sig_buffer = []
                    continue
                in_signature = True
                sig_buffer.append(stripped)
                buf_text = " ".join(sig_buffer)
                func_name, owner, param_types = self._parse_go_signature(buf_text)
                last_open = clean.rfind("{")
                body_on_line = (
                    last_open != -1 and "}" in clean[last_open:]
                ) or stripped.endswith("{")
                if func_name and last_open != -1 and body_on_line:
                    sig_buffer = []
                    in_signature = False
                    current_caller = self._create_symbol_id(file_path, func_name)
                    current_owner = owner
                    var_types = dict(param_types)
                    if type_aliases:
                        for pname, ptype in list(var_types.items()):
                            canonical = self._canonical_go_type(
                                ptype, type_aliases
                            )
                            if canonical:
                                var_types[pname] = canonical
                    container_vars = self._go_container_params(
                        buf_text, named_chan_types
                    )
                    range_stack = []
                    type_switch_stack = []
                    assertion_stack = []
                    brace_index = clean.find("{")
                    opened = clean[brace_index:]
                    entered_body = True
                    depth = opened.count("{") - opened.count("}")
                    self._record_go_local_types(
                        opened[1:], var_types, local_types, func_returns,
                        import_aliases, package_types, struct_fields,
                    )
                    # Embedded struct promotion: unresolved owner-qualified
                    # call may live on an embedded type (`Pricing{Base}` ->
                    # `p.Save()` is `Base.Save`); complete in a second pass.
                    container_vars.update(
                        self._go_local_containers(
                            opened[1:], named_chan_types
                        )
                    )
                    self._update_go_type_bindings(
                        opened[1:], var_types, type_switch_stack,
                        assertion_stack, 0, range_stack, container_vars,
                        struct_fields, struct_container_fields,
                    )
                    _scan_calls(current_caller, opened[1:], owner)
                    self._close_go_type_bindings(
                        depth, var_types, type_switch_stack, assertion_stack,
                        range_stack,
                    )
                    if depth <= 0:
                        current_caller = None
                        current_owner = None
                        var_types = {}
                        container_vars = {}
                        range_stack = []
                        type_switch_stack = []
                        assertion_stack = []
                        depth = 0
                        entered_body = False
                    continue
                if func_name is None and "{" in clean:
                    sig_buffer = []
                    in_signature = False
                continue

            # Waiting for the body to open (multiline signature) or inside it.
            if not entered_body:
                brace_index = clean.find("{")
                if brace_index == -1:
                    continue
                entered_body = True
                opened = clean[brace_index:]
                depth += opened.count("{") - opened.count("}")
                _scan_calls(current_caller, opened[1:], current_owner)
            else:
                self._record_go_local_types(
                    clean, var_types, local_types, func_returns, import_aliases,
                    package_types, struct_fields,
                )
                depth_before = depth
                depth += clean.count("{") - clean.count("}")
                container_vars.update(
                    self._go_local_containers(clean, named_chan_types)
                )
                self._update_go_type_bindings(
                    clean, var_types, type_switch_stack, assertion_stack,
                    depth_before, range_stack, container_vars,
                    struct_fields, struct_container_fields,
                )
                _scan_calls(current_caller, clean, current_owner)
                self._close_go_type_bindings(
                    depth, var_types, type_switch_stack, assertion_stack,
                    range_stack,
                )

            if entered_body and depth <= 0:
                current_caller = None
                current_owner = None
                var_types = {}
                container_vars = {}
                range_stack = []
                type_switch_stack = []
                assertion_stack = []
                depth = 0
                entered_body = False

        return pending

    @staticmethod
    def _update_go_type_bindings(
        line: str,
        var_types: Dict[str, str],
        type_switch_stack: List[Dict],
        assertion_stack: List[Dict],
        depth_before: int,
        range_stack: Optional[List[Dict]] = None,
        container_vars: Optional[Dict[str, str]] = None,
        struct_fields: Optional[Dict[str, Dict[str, str]]] = None,
        struct_container_fields: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> None:
        """Bind variables introduced by ``switch x := v.(type)``,
        ``if w, ok := v.(*Wallet); ok`` and range loops on the current line.

        Type-switch case clauses update the stack's top entry: a single-type
        case binds ``x`` to the type (pointer ``*`` stripped); a multi-type
        case (``case *A, *B:``) or ``default:`` clears the binding so no
        type is guessed. Previous bindings are restored by
        ``_close_go_type_bindings`` when the owning block closes.

        ``for _, w := range ws`` binds ``w`` to ``ws``'s element type; a
        single-variable loop (``for w := range ws``) iterates the index/key
        only and never binds the element type.
        """
        range_stack = range_stack if range_stack is not None else []
        container_vars = container_vars if container_vars is not None else {}
        struct_fields = struct_fields or {}
        struct_container_fields = struct_container_fields or {}
        for match in _GO_RANGE_RE.finditer(line):
            names = [n.strip() for n in match.group(1).split(",")]
            collection = match.group(2)
            raw = container_vars.get(collection)
            if not raw and "." in collection and struct_container_fields:
                # `for _, w := range h.Ws`: struct field container element.
                parts = collection.split(".")
                owner = var_types.get(parts[0])
                if not owner and parts[0][:1].isupper():
                    owner = parts[0]
                if owner:
                    current_owner: Optional[str] = owner
                    for field_name in parts[1:-1]:
                        current_owner = (
                            struct_fields.get(current_owner or "") or {}
                        ).get(field_name)
                        if not current_owner:
                            break
                    if current_owner:
                        raw = (
                            struct_container_fields.get(current_owner) or {}
                        ).get(parts[-1])
            elem = None
            is_chan = False
            if raw and raw.startswith(_GO_CHAN_MARKER):
                is_chan = True
                elem = raw[len(_GO_CHAN_MARKER):]
            elif raw:
                elem = raw
            if len(names) == 2:
                key_var, value_var = names
                # The key (or separator `_`) is never the element type.
                if key_var != "_":
                    range_stack.append({
                        "var": key_var,
                        "prev": var_types.get(key_var),
                        "base_depth": depth_before,
                    })
                    var_types.pop(key_var, None)
                if value_var != "_":
                    range_stack.append({
                        "var": value_var,
                        "prev": var_types.get(value_var),
                        "base_depth": depth_before,
                    })
                    if elem:
                        var_types[value_var] = elem
                    else:
                        var_types.pop(value_var, None)
            elif len(names) == 1 and names[0] != "_":
                # `for i := range ws` iterates the index/key only; do not
                # bind the element type (and shadow any previous binding).
                # A channel yields only elements, so `for w := range ch`
                # binds the channel element type.
                range_stack.append({
                    "var": names[0],
                    "prev": var_types.get(names[0]),
                    "base_depth": depth_before,
                })
                if is_chan and elem:
                    var_types[names[0]] = elem
                else:
                    var_types.pop(names[0], None)

        # `w := <-ch` / `w, ok := <-ch` / `w := <-h.Ch`: bind the received
        # value to the channel's known element type; unknown channels clear
        # any stale binding instead of guessing.
        for match in _GO_CHAN_RECV_RE.finditer(line):
            if match.group(1) == "_":
                continue
            target = match.group(2)
            raw = None
            if "." in target:
                parts = target.split(".")
                owner = var_types.get(parts[0])
                if not owner and parts[0][:1].isupper():
                    owner = parts[0]
                if owner:
                    current_owner = owner
                    for field_name in parts[1:-1]:
                        current_owner = (
                            struct_fields.get(current_owner) or {}
                        ).get(field_name)
                        if not current_owner:
                            break
                    if current_owner:
                        raw = (
                            struct_container_fields.get(current_owner) or {}
                        ).get(parts[-1])
            else:
                raw = container_vars.get(target)
            if raw and raw.startswith(_GO_CHAN_MARKER):
                var_types[match.group(1)] = raw[len(_GO_CHAN_MARKER):]
            else:
                var_types.pop(match.group(1), None)

        if type_switch_stack:
            entry = type_switch_stack[-1]
            if entry["base_depth"] is None:
                if "{" in line:
                    entry["base_depth"] = depth_before
            elif depth_before == entry["base_depth"] + 1:
                clause = _GO_CASE_CLAUSE_RE.match(line.strip())
                if clause:
                    GoParsingStrategy._apply_type_switch_clause(
                        clause, entry["var"], var_types
                    )

        for match in _GO_IF_TYPE_ASSERT_RE.finditer(line):
            assertion_stack.append({
                "var": match.group(1),
                "type": match.group(2),
                "prev": var_types.get(match.group(1)),
                "base_depth": depth_before,
            })
            var_types[match.group(1)] = match.group(2)

        for match in _GO_TYPE_ASSERT_ASSIGN_RE.finditer(line):
            var_types[match.group(1)] = match.group(2)

        for match in _GO_TYPE_SWITCH_RE.finditer(line):
            entry = {
                "var": match.group(1),
                "prev": var_types.get(match.group(1)),
                "base_depth": depth_before if "{" in line else None,
            }
            type_switch_stack.append(entry)
            # Single-line form: `switch x := v.(type) { case *Wallet: ...`
            tail = line[match.end():]
            if tail:
                clause = _GO_CASE_CLAUSE_RE.match(tail.strip())
                if clause:
                    GoParsingStrategy._apply_type_switch_clause(
                        clause, entry["var"], var_types
                    )

    @staticmethod
    def _apply_type_switch_clause(
        clause,
        var_name: str,
        var_types: Dict[str, str],
    ) -> None:
        if clause.group(1).startswith("default"):
            var_types.pop(var_name, None)
            return
        types = [
            part.strip() for part in clause.group(2).split(",")
            if part.strip()
        ]
        matched = [
            _GO_CASE_TYPE_RE.match(part.split("//", 1)[0].strip())
            for part in types
        ]
        if len(types) == 1 and matched[0]:
            var_types[var_name] = matched[0].group(1)
        else:
            var_types.pop(var_name, None)

    @staticmethod
    def _close_go_type_bindings(
        depth_after: int,
        var_types: Dict[str, str],
        type_switch_stack: List[Dict],
        assertion_stack: List[Dict],
        range_stack: Optional[List[Dict]] = None,
    ) -> None:
        """Restore shadowed bindings once their owning block has closed."""
        range_stack = range_stack if range_stack is not None else []
        while range_stack:
            entry = range_stack[-1]
            if depth_after > entry["base_depth"]:
                break
            range_stack.pop()
            if entry["prev"] is not None:
                var_types[entry["var"]] = entry["prev"]
            else:
                var_types.pop(entry["var"], None)
        while type_switch_stack:
            entry = type_switch_stack[-1]
            if entry["base_depth"] is None:
                # Only opened via `{` detection in _update; if still unseen
                # treat as a single-line switch closed on its own line.
                type_switch_stack.pop()
                continue
            if depth_after > entry["base_depth"]:
                break
            type_switch_stack.pop()
            if entry["prev"] is not None:
                var_types[entry["var"]] = entry["prev"]
            else:
                var_types.pop(entry["var"], None)
        while assertion_stack:
            entry = assertion_stack[-1]
            if depth_after > entry["base_depth"]:
                break
            assertion_stack.pop()
            if entry["prev"] is not None:
                var_types[entry["var"]] = entry["prev"]
            else:
                var_types.pop(entry["var"], None)

    def _go_import_aliases(self, masked_lines: List[str], imports: List[str]) -> Dict[str, str]:
        """Map Go package identifiers to their import path basename."""
        aliases: Dict[str, str] = {}
        for raw_line in masked_lines:
            stripped = raw_line.strip()
            if not stripped or "import" not in stripped:
                continue
            # Handle both `import alias "path"` and block `alias "path"`.
            line = stripped
            if line.startswith("import "):
                line = line[len("import "):].strip()
            match = re.search(r'([A-Za-z_]\w*)?\s*"([^"]+)"', line)
            if not match:
                continue
            alias = match.group(1)
            path = match.group(2)
            base = path.rsplit("/", 1)[-1]
            if base and base not in ("v2", "v3", "v4"):
                aliases.setdefault(base, base)
            if alias and alias not in ("import",):
                aliases[alias] = base
        for path in imports:
            base = path.rsplit("/", 1)[-1]
            if base:
                aliases.setdefault(base, base)
        return aliases

    def _parse_go_signature(self, text: str) -> Tuple[Optional[str], Optional[str], Dict[str, str]]:
        """Extract (function qualified name, receiver type, param types)."""
        text = re.sub(r"\s+", " ", text).strip()
        receiver_match = re.match(
            r'func\s*\(\s*(\w+)?\s*\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*(\w+)\s*(?:\[[^\]]*\])?\s*\(([^)]*)\)',
            text,
        )
        if receiver_match:
            recv_name = receiver_match.group(1)
            recv_type = receiver_match.group(2)
            method_name = receiver_match.group(3)
            params_text = receiver_match.group(4)
            param_types = self._parse_go_params(params_text)
            if recv_name and recv_type:
                param_types[recv_name] = recv_type
            return f"{recv_type}.{method_name}", recv_type, param_types
        func_match = re.match(
            r'func\s+(\w+)\s*(?:\[[^\]]*\])?\s*\(([^)]*)\)', text
        )
        if func_match:
            name = func_match.group(1)
            param_types = self._parse_go_params(func_match.group(2))
            return name, None, param_types
        return None, None, {}

    def _parse_go_params(self, params_text: str) -> Dict[str, str]:
        """Map parameter names to receiver/struct short type names.

        Handles both ``a, b *Svc`` (grouped names sharing a trailing type)
        and standard ``x *pkg.Type`` declarations.
        """
        result: Dict[str, str] = {}
        raw_parts = [p.strip() for p in params_text.split(",") if p.strip()]
        pending_names: List[str] = []
        for part in raw_parts:
            # `name map[K]V` / `name chan Type` / `name <-chan Type`: the
            # value/element type wins; unknown elements are left untyped.
            if re.match(r'[A-Za-z_]\w*\s+(?:map\[|(?:<-)?chan\b)', part):
                container_match = re.match(r'([A-Za-z_]\w*)\s+(.+)$', part)
                if not container_match:
                    continue
                names = pending_names + [container_match.group(1)]
                pending_names = []
                elem = self._go_container_element_type(
                    container_match.group(2), set()
                )
                if not elem:
                    continue
                for n in names:
                    if n != "_":
                        result[n] = elem
                continue
            # `name Type`, `name *pkg.Type`, `name []Type`, `name []*pkg.Type`
            match = re.match(
                r'([A-Za-z_]\w*)\s+(?:\[\])?\s*\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)', part
            )
            if match:
                for n in pending_names:
                    result[n] = match.group(2)
                pending_names = []
                result[match.group(1)] = match.group(2)
            else:
                name_only = re.match(r'([A-Za-z_]\w*)$', part)
                if name_only:
                    pending_names.append(name_only.group(1))
        for n in pending_names:
            result.pop(n, None)
        return {k: v for k, v in result.items() if v}

    def _go_local_containers(
        self,
        line: str,
        named_chan_types: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Element types of local slice/array/map/chan variables on a line.

        ``ws := []*Wallet{}`` / ``var ws []*Wallet`` / ``m := map[string]*Wallet{}``
        / ``ws := make([]*Wallet, 0)`` / ``ch := make(chan *Wallet)`` /
        ``var ch chan *Wallet``. Unknown or generic types are omitted.
        Channel entries are prefixed with ``_GO_CHAN_MARKER``.
        """
        result: Dict[str, str] = {}
        container_type = (
            r'(?:map\[[^\]]*\][^\s{;,(]*|'
            r'(?:\[\]|\[\d+\])[^\s{;,(]*|'
            r'(?:<-chan|chan(?:\s*<-)?)\s+\*?[^\s{;,(]*)'
        )
        for match in re.finditer(
            r'\b([A-Za-z_]\w*)\s*:=\s*(?:make\(\s*)?(' + container_type + r')',
            line,
        ):
            raw = match.group(2).rstrip(")")
            elem = self._go_container_element_type(raw, set())
            if elem:
                prefix = _GO_CHAN_MARKER if self._go_is_channel_type(raw) else ""
                result[match.group(1)] = prefix + elem
        for match in re.finditer(
            r'\bvar\s+([A-Za-z_]\w*)\s+(' + container_type + r')',
            line,
        ):
            raw = match.group(2)
            elem = self._go_container_element_type(raw, set())
            if elem:
                prefix = _GO_CHAN_MARKER if self._go_is_channel_type(raw) else ""
                result[match.group(1)] = prefix + elem
        if named_chan_types:
            for match in re.finditer(
                r'\b([A-Za-z_]\w*)\s*:=\s*make\(\s*([A-Za-z_]\w*)\b',
                line,
            ):
                elem = named_chan_types.get(match.group(2))
                if elem:
                    result[match.group(1)] = _GO_CHAN_MARKER + elem
            for match in re.finditer(
                r'\bvar\s+([A-Za-z_]\w*)\s+([A-Za-z_]\w*)\b',
                line,
            ):
                elem = named_chan_types.get(match.group(2))
                if elem:
                    result[match.group(1)] = _GO_CHAN_MARKER + elem
        return result

    def _go_container_params(
        self,
        text: str,
        named_chan_types: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Map container parameters to their known element/value type.

        Only ``[]T``/``[N]T`` slices and arrays and ``map[K]V`` maps with a
        concrete element type qualify; generic type parameters, ``interface{}``,
        ``any`` and predeclared scalar/container types are omitted so range
        loops over them never guess a receiver. Named channel types declared
        at file scope resolve to their element type (prefixed with
        ``_GO_CHAN_MARKER``).
        """
        text = re.sub(r"\s+", " ", text).strip()
        receiver_match = re.match(
            r'func\s*\(\s*\w*\s*\*?\s*\w+(?:\[[^\]]*\])?\s*\)\s*\w+\s*'
            r'(?:\[([^\]]*)\])?\s*\(([^)]*)\)',
            text,
        )
        if receiver_match:
            type_params_text, params_text = receiver_match.group(1), receiver_match.group(2)
        else:
            func_match = re.match(
                r'func\s+\w+\s*(?:\[([^\]]*)\])?\s*\(([^)]*)\)', text
            )
            if not func_match:
                return {}
            type_params_text, params_text = func_match.group(1), func_match.group(2)

        type_params: Set[str] = set()
        if type_params_text:
            for part in type_params_text.split(","):
                name = part.strip().split(" ", 1)[0].strip()
                if name:
                    type_params.add(name)

        result: Dict[str, str] = {}
        pending_names: List[str] = []
        for raw in params_text.split(","):
            part = raw.strip()
            if not part:
                continue
            match = re.match(r'^([A-Za-z_]\w*)\s+(.+)$', part)
            if not match:
                if re.fullmatch(r'[A-Za-z_]\w*', part):
                    pending_names.append(part)
                continue
            names = pending_names + [match.group(1)]
            pending_names = []
            type_text = match.group(2).strip()
            chan_elem = self._go_channel_element_type(
                type_text, named_chan_types, type_params
            )
            if chan_elem is not None:
                elem = _GO_CHAN_MARKER + chan_elem
            else:
                elem = self._go_container_element_type(type_text, type_params)
            if not elem:
                continue
            for name in names:
                if name != "_":
                    result[name] = elem
        return result

    @staticmethod
    def _go_is_channel_type(type_text: str) -> bool:
        t = type_text.strip()
        if t.startswith("<-chan"):
            return True
        return re.match(r'chan(?:\s*<-)?(?:\s|$)', t) is not None

    def _go_channel_element_type(
        self,
        type_text: str,
        named_chan_types: Optional[Dict[str, str]] = None,
        type_params: Optional[Set[str]] = None,
    ) -> Optional[str]:
        t = type_text.strip()
        if named_chan_types and t in named_chan_types:
            return named_chan_types[t]
        if self._go_is_channel_type(t):
            return self._go_container_element_type(t, type_params or set())
        return None

    def _go_named_channel_types(self, masked_lines: List[str]) -> Dict[str, str]:
        """Map file-scope named channel types to their element type.

        ``type Ch chan *Wallet`` / ``<-chan`` / ``chan<-`` -> ``{"Ch": "Wallet"}``.
        Generic or unknown-element declarations are skipped.
        """
        result: Dict[str, str] = {}
        in_block = False

        def _record(name: str, rhs: str) -> None:
            rhs = rhs.strip()
            if rhs.startswith("="):
                rhs = rhs[1:].strip()
            if not self._go_is_channel_type(rhs):
                return
            elem = self._go_container_element_type(rhs, set())
            if elem:
                result[name] = elem

        for line in masked_lines:
            stripped = line.strip()
            if in_block:
                if stripped.startswith(")"):
                    in_block = False
                    continue
                match = re.match(r'^([A-Za-z_]\w*)\s+(.+)$', stripped)
                if match:
                    _record(match.group(1), match.group(2))
                continue
            match = re.match(r'^type\s+([A-Za-z_]\w*)\s+(.+)$', stripped)
            if match:
                _record(match.group(1), match.group(2))
            elif re.match(r'^type\s*\(\s*$', stripped):
                in_block = True
        return result

    @staticmethod
    def _go_container_element_type(
        type_text: str, type_params: Set[str]
    ) -> Optional[str]:
        t = type_text.strip()
        if t.startswith("map["):
            depth = 0
            end = -1
            for idx, ch in enumerate(t):
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        end = idx
                        break
            if end == -1:
                return None
            rest = t[end + 1:].strip()
        elif t.startswith("<-chan"):
            rest = t[len("<-chan"):].strip()
        elif t.startswith("chan"):
            after = t[len("chan"):].lstrip()
            if after.startswith("<-"):
                after = after[2:].lstrip()
            rest = after
        elif t.startswith("..."):
            # Variadic parameter `ws ...*Wallet` behaves like `[]*Wallet`.
            rest = t[3:].strip()
        elif t.startswith("["):
            close = t.find("]")
            if close == -1:
                return None
            length = t[1:close].strip()
            if length and not length.isdigit():
                return None
            rest = t[close + 1:].strip()
        else:
            return None
        rest = rest.lstrip("*").strip()
        if not rest or any(ch in rest for ch in "[]{}() ,"):
            return None
        name = rest.rsplit(".", 1)[-1].strip()
        if not re.fullmatch(r'[A-Za-z_]\w*', name):
            return None
        if name in _GO_UNKNOWN_ELEM_TYPES or name in type_params:
            return None
        return name

    @staticmethod
    def _go_declared_type_names(masked_lines: List[str]) -> Set[str]:
        """Collect type names declared in this file (including `type (...)`)."""
        names: Set[str] = set()
        in_block = False
        for line in masked_lines:
            stripped = line.strip()
            if in_block:
                if stripped.startswith(")"):
                    in_block = False
                    continue
                match = re.match(r'^([A-Za-z_]\w*)(?:\[[^\]]*\])?(?:\s|$)', stripped)
                if match:
                    names.add(match.group(1))
                continue
            if re.match(r'^type\s*\(\s*$', stripped):
                in_block = True
                continue
            match = re.match(r'^type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?(?:\s|$)', stripped)
            if match:
                names.add(match.group(1))
        return names

    @staticmethod
    def _go_type_aliases(
        masked_lines: List[str],
        declared_types: Set[str],
    ) -> Dict[str, str]:
        """Map simple in-file type aliases/defined types to their target.

        Handles ``type W = Wallet`` and ``type W Wallet``. Named container
        types (``type Ch chan *Wallet`` / `map` / slices) and aliases to
        unknown or predeclared types are intentionally left unresolved.
        """
        raw: Dict[str, str] = {}

        def _record(left: str, rhs: str) -> None:
            match = re.fullmatch(
                r'(?:=)?\s*\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)',
                rhs.strip(),
            )
            if not match:
                return
            target = match.group(1)
            if target in _GO_UNKNOWN_ELEM_TYPES or target == left:
                return
            raw[left] = target

        in_block = False
        for line in masked_lines:
            stripped = line.strip()
            if in_block:
                if stripped.startswith(")"):
                    in_block = False
                    continue
                match = re.match(r'^([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*(.*)$', stripped)
                if match:
                    _record(match.group(1), match.group(2))
                continue
            if re.match(r'^type\s*\(\s*$', stripped):
                in_block = True
                continue
            match = re.match(r'^type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+(.*)$', stripped)
            if match:
                _record(match.group(1), match.group(2))

        def _resolve(name: str, seen: Set[str]) -> Optional[str]:
            if name in seen:
                return None
            if name not in raw:
                return name if name in declared_types else None
            resolved = _resolve(raw[name], seen | {name})
            if resolved and resolved in declared_types:
                return resolved
            return None

        aliases: Dict[str, str] = {}
        for name in raw:
            resolved = _resolve(name, set())
            if resolved and resolved != name:
                aliases[name] = resolved
        return aliases

    @staticmethod
    def _canonical_go_type(
        type_name: Optional[str],
        type_aliases: Optional[Dict[str, str]],
    ) -> Optional[str]:
        if not type_name or not type_aliases:
            return type_name
        current = type_name
        seen: Set[str] = set()
        while current in type_aliases and current not in seen:
            seen.add(current)
            current = type_aliases[current]
        return current

    @staticmethod
    def _go_type_param_names(text: Optional[str]) -> Set[str]:
        names: Set[str] = set()
        if not text:
            return names
        for part in text.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            name = tokens[0].strip("*")
            if re.fullmatch(r'[A-Za-z_]\w*', name):
                names.add(name)
        return names

    @staticmethod
    def _go_find_matching_paren(text: str, start: int) -> int:
        depth = 0
        for idx in range(start, len(text)):
            ch = text[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return idx
        return -1

    @staticmethod
    def _go_split_top_level(text: str) -> List[str]:
        parts: List[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(text):
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                parts.append(text[start:idx])
                start = idx + 1
        parts.append(text[start:])
        return parts

    @staticmethod
    def _go_parse_return_part(part: str) -> Optional[str]:
        text = part.strip()
        if not text:
            return None
        first_tok = text.split(None, 1)[0].rstrip("*")
        if first_tok and first_tok in _GO_UNKNOWN_ELEM_TYPES:
            # Reject complex leading keywords like `chan Wallet`.
            return None
        match = re.fullmatch(
            r'(?:[A-Za-z_]\w*\s+)?\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)',
            text,
        )
        if not match:
            return None
        name = match.group(1)
        if name in _GO_UNKNOWN_ELEM_TYPES:
            return None
        return name

    def _go_parse_first_return_type(
        self,
        return_text: str,
        type_params: Optional[Set[str]] = None,
        declared_types: Optional[Set[str]] = None,
        require_declared: bool = False,
        type_aliases: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Extract the first concrete return type from a return specification.

        Parenthesized return lists (``(*Wallet, error)``) yield the first
        return type only; tuples whose first return is ``error``, an
        interface/primitive, an unknown type or a generic type parameter
        yield ``None`` so callers never guess.
        """
        text = return_text.lstrip()
        if not text:
            return None
        first_type: Optional[str] = None
        if text.startswith("("):
            close = self._go_find_matching_paren(text, 0)
            if close == -1:
                return None
            parts = [
                part.strip()
                for part in self._go_split_top_level(text[1:close])
                if part.strip()
            ]
            if not parts:
                return None
            first = parts[0]
            parsed = self._go_parse_return_part(first)
            if (
                len(parts) > 1
                and re.fullmatch(r'[A-Za-z_]\w*', first)
                and not first[:1].isupper()
                and first not in (declared_types or set())
                and re.search(r'\s', parts[1])
            ):
                # Grouped named results: `(a, b *Wallet)`.
                parsed = self._go_parse_return_part(parts[1])
            first_type = parsed
        else:
            head = text.split("{", 1)[0].strip()
            match = re.match(r'^(\*?)\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)', head)
            if not match:
                return None
            after = head[match.end():].lstrip()
            if after.startswith("[") or after.startswith("("):
                return None
            first_type = self._go_parse_return_part(match.group(0).strip())
        if not first_type or first_type in _GO_UNKNOWN_ELEM_TYPES:
            return None
        if first_type in (type_params or set()):
            return None
        canonical = self._canonical_go_type(first_type, type_aliases)
        if require_declared:
            declared = declared_types or set()
            if first_type not in declared and canonical not in declared:
                return None
        return canonical or first_type

    def _go_function_return_types(
        self,
        masked_lines: List[str],
        type_aliases: Optional[Dict[str, str]] = None,
        declared_types: Optional[Set[str]] = None,
    ) -> Dict[str, Optional[str]]:
        # Unknown declaration order matters: callers may pass neither, so
        # derive the in-file type names from the same lines.
        if declared_types is None:
            declared_types = self._go_package_type_names(masked_lines)
        returns: Dict[str, Optional[str]] = {}
        for line in masked_lines:
            stripped = line.strip()
            if not stripped.startswith("func "):
                continue
            recv = re.match(
                r'func\s*\(\s*(?:[A-Za-z_]\w*\s+)?\*?\s*([A-Za-z_]\w*)'
                r'(?:\[([^\]]*)\])?\s*\)\s*([A-Za-z_]\w*)\s*(?:\[([^\]]*)\])?\s*\(',
                stripped,
            )
            if recv:
                recv_type, recv_tparams, name, method_tparams = (
                    recv.group(1), recv.group(2), recv.group(3), recv.group(4)
                )
                open_idx = recv.end() - 1
                type_params = self._go_type_param_names(recv_tparams) | (
                    self._go_type_param_names(method_tparams)
                )
                key = name
            else:
                func = re.match(
                    r'func\s+([A-Za-z_]\w*)\s*(?:\[([^\]]*)\])?\s*\(',
                    stripped,
                )
                if not func:
                    continue
                name, tparams_text = func.group(1), func.group(2)
                open_idx = func.end() - 1
                type_params = self._go_type_param_names(tparams_text)
                key = name
            close = self._go_find_matching_paren(stripped, open_idx)
            if close == -1:
                continue
            rest = stripped[close + 1:]
            ret = self._go_parse_first_return_type(
                rest,
                type_params,
                declared_types,
                require_declared=rest.lstrip().startswith("("),
                type_aliases=type_aliases,
            )
            returns[key] = ret
        return returns

    def _go_method_return_types(
        self,
        masked_lines: List[str],
        type_aliases: Optional[Dict[str, str]] = None,
        declared_types: Optional[Set[str]] = None,
    ) -> Dict[str, Optional[str]]:
        """Map ``Receiver.Method -> first return type`` for in-file methods."""
        result: Dict[str, Optional[str]] = {}
        for line in masked_lines:
            stripped = line.strip()
            if not stripped.startswith("func "):
                continue
            recv = re.match(
                r'func\s*\(\s*(?:[A-Za-z_]\w*\s+)?\*?\s*([A-Za-z_]\w*)'
                r'(?:\[([^\]]*)\])?\s*\)\s*([A-Za-z_]\w*)\s*(?:\[([^\]]*)\])?\s*\(',
                stripped,
            )
            if not recv:
                continue
            recv_type, recv_tparams, method_name, method_tparams = (
                recv.group(1), recv.group(2), recv.group(3), recv.group(4)
            )
            close = self._go_find_matching_paren(stripped, recv.end() - 1)
            if close == -1:
                continue
            rest = stripped[close + 1:]
            type_params = self._go_type_param_names(recv_tparams) | (
                self._go_type_param_names(method_tparams)
            )
            ret = self._go_parse_first_return_type(
                rest,
                type_params,
                declared_types,
                require_declared=rest.lstrip().startswith("("),
                type_aliases=type_aliases,
            )
            qualified = f"{recv_type}.{method_name}"
            if qualified not in result or ret is not None:
                result[qualified] = ret
        return result

    def _go_func_field_returns(
        self,
        masked_lines: List[str],
        type_aliases: Optional[Dict[str, str]] = None,
        declared_types: Optional[Set[str]] = None,
    ) -> Dict[str, Dict[str, Optional[str]]]:
        """Map ``Struct -> {func_field: first return type}`` for in-file
        struct function-typed fields.

        A key mapped to ``None`` marks a known function-typed field whose
        return type is unknown/non-concrete, so callers do not guess.
        """
        result: Dict[str, Dict[str, Optional[str]]] = {}
        current: Optional[str] = None
        depth = 0

        def _add(owner: str, item: str) -> None:
            item = item.strip()
            if not item or item.startswith("//") or "{" in item:
                return
            match = re.match(r'^([A-Za-z_]\w*)\s+func\s*\(', item)
            if not match:
                return
            open_idx = item.find("(", match.end() - 1)
            close = self._go_find_matching_paren(item, open_idx)
            if close == -1:
                return
            rest = item[close + 1:]
            ret = self._go_parse_first_return_type(
                rest,
                set(),
                declared_types,
                require_declared=True,
                type_aliases=type_aliases,
            )
            result.setdefault(owner, {})[match.group(1)] = ret

        for line in masked_lines:
            stripped = line.strip()
            if current is None:
                match = re.match(
                    r'type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+struct\s*\{',
                    stripped,
                )
                if match:
                    if stripped.endswith("}") and stripped.count("{") == 1:
                        inner = stripped[stripped.index("{") + 1:-1]
                        for item in inner.split(";"):
                            _add(match.group(1), item)
                        continue
                    current = match.group(1)
                    result.setdefault(current, {})
                    depth = 1
                continue
            if "}" in stripped and depth == 1:
                current = None
                depth = 0
                continue
            if not stripped or stripped.startswith("//"):
                continue
            if "{" in stripped:
                depth += stripped.count("{") - stripped.count("}")
                continue
            for item in stripped.split(";"):
                _add(current, item)
        return result

    def _go_interface_structure(
        self,
        masked_lines: List[str],
        type_aliases: Optional[Dict[str, str]] = None,
        declared_types: Optional[Set[str]] = None,
    ) -> Tuple[
        Dict[str, Set[str]],
        Dict[str, List[str]],
        Dict[str, Optional[str]],
    ]:
        """Collect in-file interface methods, embedded interfaces and method
        return types: ``(methods, embeds, method_returns)``."""
        methods: Dict[str, Set[str]] = {}
        embeds: Dict[str, List[str]] = {}
        method_returns: Dict[str, Optional[str]] = {}
        depth = 0
        in_type_block = False
        idx = 0
        total = len(masked_lines)
        while idx < total:
            stripped = masked_lines[idx].strip()
            if not stripped:
                idx += 1
                continue
            if in_type_block and stripped.startswith(")"):
                in_type_block = False
                idx += 1
                continue
            if depth == 0 and not in_type_block and re.match(r'^type\s*\(\s*$', stripped):
                in_type_block = True
                idx += 1
                continue
            decl = None
            if depth == 0:
                if in_type_block:
                    decl = re.match(
                        r'^([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+interface\s*\{',
                        stripped,
                    )
                else:
                    decl = re.match(
                        r'^type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+interface\s*\{',
                        stripped,
                    )
            if not decl:
                depth += stripped.count("{") - stripped.count("}")
                idx += 1
                continue

            interface_name = decl.group(1)
            methods.setdefault(interface_name, set())
            embeds.setdefault(interface_name, [])
            body_chars: List[str] = []
            rel_depth = 1
            j = idx
            done = False
            first = True
            while j < total and not done:
                line = masked_lines[j]
                start_k = 0
                if first:
                    brace_idx = line.find("{")
                    if brace_idx == -1:
                        j += 1
                        continue
                    start_k = brace_idx + 1
                    first = False
                for k in range(start_k, len(line)):
                    ch = line[k]
                    if ch == "{":
                        rel_depth += 1
                        body_chars.append(ch)
                    elif ch == "}":
                        rel_depth -= 1
                        if rel_depth == 0:
                            done = True
                            break
                        body_chars.append(ch)
                    elif rel_depth == 1 and ch in ";\n":
                        body_chars.append("\n")
                    elif rel_depth > 1 and ch in ";\n":
                        body_chars.append(" ")
                    else:
                        body_chars.append(ch)
                if not done and rel_depth == 1:
                    body_chars.append("\n")
                j += 1

            body_text = "".join(body_chars)
            for item in body_text.split("\n"):
                item = item.strip()
                if not item:
                    continue
                method_match = re.match(
                    r'^([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(', item
                )
                if method_match:
                    method_name = method_match.group(1)
                    methods[interface_name].add(method_name)
                    open_idx = item.find("(", method_match.end() - 1)
                    close = self._go_find_matching_paren(item, open_idx)
                    rest = item[close + 1:] if close != -1 else ""
                    ret = self._go_parse_first_return_type(
                        rest,
                        set(),
                        declared_types,
                        require_declared=rest.lstrip().startswith("("),
                        type_aliases=type_aliases,
                    )
                    method_returns[f"{interface_name}.{method_name}"] = ret
                    continue
                embed_match = re.match(
                    r'^\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?$',
                    item,
                )
                if embed_match:
                    embedded = embed_match.group(1)
                    if (
                        embedded not in _GO_UNKNOWN_ELEM_TYPES
                        and embedded not in ("interface", "struct", "func", "map", "chan")
                        and embedded not in embeds[interface_name]
                    ):
                        embeds[interface_name].append(embedded)
            # `j` already points past the closing line.
            idx = j
        return methods, embeds, method_returns

    def _resolve_go_interface_embedded(
        self,
        type_name: str,
        method: str,
        interface_methods: Dict[str, Set[str]],
        interface_embeds: Dict[str, List[str]],
        type_aliases: Optional[Dict[str, str]] = None,
        visited: Optional[Set[str]] = None,
    ) -> Optional[str]:
        """Resolve a call to a method promoted from an embedded in-file
        interface (e.g. ``Sub{Base}.Pay`` -> ``Base.Pay``)."""
        target = self._canonical_go_type(type_name, type_aliases) or type_name
        visited = visited if visited is not None else set()
        if target in visited:
            return None
        visited = visited | {target}
        own = interface_methods.get(target) or set()
        if method in own:
            return f"{target}.{method}"
        if target not in interface_methods and target not in interface_embeds:
            return None
        matches: List[str] = []
        for embedded in interface_embeds.get(target, []):
            emb_target = self._canonical_go_type(embedded, type_aliases) or embedded
            if emb_target == target:
                continue
            if emb_target not in interface_methods and emb_target not in interface_embeds:
                continue
            found = self._resolve_go_interface_embedded(
                emb_target, method, interface_methods, interface_embeds,
                type_aliases, visited,
            )
            if found and found not in matches:
                matches.append(found)
        if len(matches) == 1:
            return matches[0]
        return None

    def _go_type_methods(self, masked_lines: List[str]) -> Dict[str, Set[str]]:
        """Map ``ReceiverType -> {method names declared in this file}``.

        Used to resolve promoted methods through embedded structs without
        emitting a wrong owner type.
        """
        result: Dict[str, Set[str]] = {}
        for line in masked_lines:
            match = re.match(
                r'\s*func\s*\(\s*\w*\s*\*?\s*([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\s*([A-Za-z_]\w*)\s*\(?',
                line,
            )
            if match:
                result.setdefault(match.group(1), set()).add(match.group(2))
        return result

    def _go_package_type_names(self, masked_lines: List[str]) -> Set[str]:
        names: Set[str] = set()
        for line in masked_lines:
            match = re.match(r'\s*type\s+([A-Za-z_]\w*)', line)
            if match:
                names.add(match.group(1))
        return names

    def _go_struct_field_types(self, masked_lines: List[str]) -> Dict[str, Dict[str, str]]:
        """Map ``StructName -> {field_name: field_type}`` for field access
        chains and embedded fields (``p.base.Save()`` / promoted
        ``p.Save()``).

        Only single-line field declarations are captured; anonymous embedded
        fields bind their type name as the field name (Go promotion rule).
        """
        result: Dict[str, Dict[str, str]] = {}
        current: Optional[str] = None
        depth = 0

        def _add_field(owner: str, item: str) -> None:
            item = item.strip()
            if not item or item.startswith("//") or "{" in item:
                return
            # Embedded field: `Base` or `*Base` or `pkg.Base`
            embedded = re.fullmatch(r'\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)', item)
            if embedded:
                name = embedded.group(1)
                result.setdefault(owner, {})[name] = name
                return
            # Named field: `base Base` / `svc *Service`
            named = re.match(
                r'([A-Za-z_]\w*)\s+\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\b', item
            )
            if named:
                result.setdefault(owner, {})[named.group(1)] = named.group(2)
                return
            # Multiple names sharing one type: `a, b Type`
            multi = re.match(
                r'([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)+)\s+\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\b',
                item,
            )
            if multi:
                for name in multi.group(1).split(","):
                    result.setdefault(owner, {})[name.strip()] = multi.group(2)

        for idx, line in enumerate(masked_lines):
            stripped = line.strip()
            if current is None:
                match = re.match(r'type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+struct\s*\{', stripped)
                if match:
                    # One-line struct: `type Box struct { W Wallet }`
                    if stripped.endswith("}") and stripped.count("{") == 1:
                        inner = stripped[stripped.index("{") + 1:-1]
                        for item in inner.split(";"):
                            _add_field(match.group(1), item)
                        continue
                    current = match.group(1)
                    result.setdefault(current, {})
                    depth = 1
                continue
            # Nested block or field items
            if "}" in stripped and depth == 1:
                current = None
                depth = 0
                continue
            if not stripped or stripped.startswith("//"):
                continue
            if "{" in stripped:
                # Nested anonymous struct field or function type; skip
                # until the matching brace closes.
                depth += stripped.count("{") - stripped.count("}")
                continue
            for item in stripped.split(";"):
                _add_field(current, item)
        return result

    def _go_struct_container_fields(
        self,
        masked_lines: List[str],
        named_chan_types: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Dict[str, str]]:
        """Map ``Struct -> {field: element type}`` for slice/array/map/chan fields.

        ``type Holder struct { Ws []*Wallet }`` -> ``{"Holder": {"Ws": "Wallet"}}``.
        Channel fields (``Ch chan *Wallet`` / ``Ch Ch``) are prefixed with
        ``_GO_CHAN_MARKER``. The field itself is not a receiver; only
        ``range`` over it or ``<-h.Ch`` yields the element type.
        Unknown/generic/interface element types are skipped.
        """
        result: Dict[str, Dict[str, str]] = {}
        current: Optional[str] = None
        depth = 0

        def _add(owner: str, item: str) -> None:
            item = item.strip()
            if not item or item.startswith("//") or "{" in item:
                return
            match = re.match(
                r'([A-Za-z_]\w*)\s+(.+)', item
            )
            if not match:
                return
            type_text = match.group(2).strip()
            chan_elem = self._go_channel_element_type(type_text, named_chan_types)
            if chan_elem is not None:
                result.setdefault(owner, {})[match.group(1)] = (
                    _GO_CHAN_MARKER + chan_elem
                )
                return
            elem = self._go_container_element_type(type_text, set())
            if elem:
                result.setdefault(owner, {})[match.group(1)] = elem

        for line in masked_lines:
            stripped = line.strip()
            if current is None:
                match = re.match(r'type\s+([A-Za-z_]\w*)(?:\[[^\]]*\])?\s+struct\s*\{', stripped)
                if match:
                    if stripped.endswith("}") and stripped.count("{") == 1:
                        inner = stripped[stripped.index("{") + 1:-1]
                        for item in inner.split(";"):
                            _add(match.group(1), item)
                        continue
                    current = match.group(1)
                    depth = 1
                continue
            if "}" in stripped and depth == 1:
                current = None
                depth = 0
                continue
            if not stripped or stripped.startswith("//"):
                continue
            if "{" in stripped:
                depth += stripped.count("{") - stripped.count("}")
                continue
            for item in stripped.split(";"):
                _add(current, item)
        return result

    def _record_go_local_types(
        self,
        line: str,
        var_types: Dict[str, str],
        local_types: Set[str],
        func_returns: Optional[Dict[str, str]] = None,
        import_aliases: Optional[Dict[str, str]] = None,
        package_types: Optional[Set[str]] = None,
        struct_fields: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> None:
        func_returns = func_returns or {}
        import_aliases = import_aliases or {}
        package_types = package_types or set()
        struct_fields = struct_fields or {}
        stripped = line.strip()
        if not stripped:
            return
        # `w := h.W` / `w := h.Inner.Wallet`: struct field access typed from
        # the receiver's known struct field map.
        for match in re.finditer(
            r'\b([A-Za-z_]\w*)\s*:=\s*([A-Za-z_]\w*)((?:\.[A-Za-z_]\w*)+)\b',
            stripped,
        ):
            root_type = var_types.get(match.group(2))
            if not root_type or root_type.startswith("__chain__:"):
                continue
            current: Optional[str] = root_type
            for field_name in match.group(3).split(".")[1:]:
                fields = struct_fields.get(current or "") or {}
                current = fields.get(field_name)
                if not current:
                    break
            if current and not current.startswith("__chain__:"):
                var_types[match.group(1)] = current
                local_types.add(current)
        # `var x Type` / `var x *Type = ...`
        for match in re.finditer(
            r'\bvar\s+([A-Za-z_]\w*)\s+\*?\s*([A-Za-z_]\w*)', stripped
        ):
            var_types[match.group(1)] = match.group(2)
            if match.group(2)[:1].isupper():
                local_types.add(match.group(2))
        # `var x Interface = &Concrete{...}` / `var x Interface = Concrete{}`:
        # the concrete initializer (not the declared interface type) owns
        # the methods, so prefer it for call resolution.
        for match in re.finditer(
            r'\bvar\s+([A-Za-z_]\w*)\s+\*?\s*[A-Za-z_]\w*\s*=\s*&?\s*(?:(\w+)\.)?([A-Za-z_]\w*)\s*(?:\[[^\]\n]*\])?\s*\{',
            stripped,
        ):
            var_types[match.group(1)] = match.group(3)
            local_types.add(match.group(3))
        # `var x Interface = NewConcrete(...)` -> constructor return type.
        for match in re.finditer(
            r'\bvar\s+([A-Za-z_]\w*)\s+\*?\s*[A-Za-z_]\w*\s*=\s*(?:(\w+)\.)?([A-Za-z_]\w*)\s*\(',
            stripped,
        ):
            callee = match.group(3)
            if callee in func_returns:
                var_types[match.group(1)] = func_returns[callee]
            elif not match.group(2) and callee[:1].isupper():
                var_types[match.group(1)] = callee
                local_types.add(callee)
        # `x := Type{...}` / `x := &Type{...}` / `x := pkg.Type{...}`
        for match in re.finditer(
            r'\b([A-Za-z_]\w*)\s*:=\s*&?\s*(?:(\w+)\.)?([A-Za-z_]\w*)\s*(?:\[[^\]\n]*\])?\s*\{', stripped
        ):
            var_types[match.group(1)] = match.group(3)
            local_types.add(match.group(3))
        # `x := slice[0]` / `x := m[key]` / `x := <-ch`: element type of a
        # slice/map/channel-typed parameter or variable.
        for match in re.finditer(
            r'\b([A-Za-z_]\w*)\s*:=\s*&?\s*[<-]*\s*([A-Za-z_]\w*)\s*(?:\[|$|\))', stripped
        ):
            elem = var_types.get(match.group(2))
            if elem and not elem.startswith("__chain__:"):
                var_types[match.group(1)] = elem
                local_types.add(elem)
        # `x := NewType(...)` / `x, err := pkg.NewType(...)` / `w := r.Find(...)`
        for match in re.finditer(
            r'\b([A-Za-z_]\w*)(?:\s*,\s*[A-Za-z_]\w*)*\s*:=\s*(?:(\w+)\.)?([A-Za-z_]\w*)\s*\(', stripped
        ):
            callee = match.group(3)
            pkg = match.group(2)
            if not pkg and callee in func_returns:
                # Same-file function returning a known type (`w := make()`
                # where `func make() *Wallet`).
                var_types[match.group(1)] = func_returns[callee]
                local_types.add(func_returns[callee])
                continue
            if pkg and pkg in var_types:
                # Method call on a typed receiver: return type is unknown
                # locally. Chain off the receiver's type so the builder reads
                # the method's declared return type (``r.Find() -> *Wallet``).
                recv_type = var_types[pkg]
                if recv_type.startswith("__chain__:"):
                    var_types[match.group(1)] = f"{recv_type}{callee}|"
                else:
                    var_types[match.group(1)] = f"__chain__:{recv_type}.{callee}|"
            elif pkg and pkg in import_aliases:
                # Cross-package constructor call: type the variable when the
                # return type is declared in this file. Otherwise record a
                # chain marker so the builder can read the callee's return
                # type from its stored signature (``m := svc.New()``).
                if callee in func_returns:
                    var_types[match.group(1)] = func_returns[callee]
                else:
                    var_types[match.group(1)] = f"__chain__:{callee}|"
            elif callee[:1].isupper():
                var_types[match.group(1)] = func_returns.get(callee, callee)
                local_types.add(callee)
        # `var x = &Type{}` / `var x = NewType()`
        for match in re.finditer(
            r'\bvar\s+([A-Za-z_]\w*)\s*=\s*&?\s*(?:(\w+)\.)?([A-Za-z_]\w*)\s*(?:\[[^\]\n]*\])?\s*[{(]', stripped
        ):
            var_types[match.group(1)] = match.group(3)
            local_types.add(match.group(3))

    def _resolve_go_call(
        self,
        prefix: str,
        name: str,
        owner: Optional[str],
        var_types: Dict[str, str],
        import_aliases: Dict[str, str],
        local_types: Set[str],
        struct_fields: Optional[Dict[str, Dict[str, str]]] = None,
        type_methods: Optional[Dict[str, Set[str]]] = None,
        func_returns: Optional[Dict[str, str]] = None,
        func_field_returns: Optional[Dict[str, Dict[str, Optional[str]]]] = None,
    ) -> Optional[str]:
        if name in _GO_CALL_BLACKLIST or name == "func":
            return None
        # Same-file function return chain: `make().Pay(` where
        # `func make() *Wallet`.
        direct_call = re.search(r'([A-Za-z_]\w*)\s*\(\s*\)\s*\.\s*$', prefix)
        if direct_call and func_returns and direct_call.group(1) in func_returns:
            ret_type = func_returns[direct_call.group(1)]
            resolved = self._resolve_go_method(
                ret_type, name, struct_fields, type_methods, set(),
            )
            return resolved or f"{ret_type}.{name}"
        # Struct function-typed field chain: `h.Fn().Pay()` where
        # `type Holder struct { Fn func() Wallet }`.
        field_call = re.search(
            r'([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*\(\s*\)\s*\.\s*$', prefix
        )
        if field_call and func_field_returns:
            root, field = field_call.group(1), field_call.group(2)
            root_type = var_types.get(root)
            if not root_type and root[:1].isupper():
                root_type = root
            if root_type:
                ret_type = (
                    func_field_returns.get(root_type) or {}
                ).get(field)
                if ret_type:
                    resolved = self._resolve_go_method(
                        ret_type, name, struct_fields, type_methods, set(),
                    )
                    return resolved or f"{ret_type}.{name}"
        # Detect whether this call was `recv.name(` (selector) by inspecting
        # the characters immediately before the identifier.
        before = prefix.rstrip()
        if not before.endswith("."):
            # Bare call: if the name belongs to a known receiver type in this
            # file, it is almost certainly a method/type collision — only
            # qualify when it is not shadowed.
            if name in local_types and "." not in name:
                # A bare call to a method name defined on a local struct type
                # would otherwise suffix-match globally; skip it.
                return None
            return name
        # Selector: `recv.method(` (may be a field chain `p.a.b.method(`)
        if struct_fields:
            chain_match = re.search(
                r'([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)+)\s*\.\s*$', before
            )
            if chain_match:
                parts = [
                    part.strip() for part in chain_match.group(1).split(".")
                    if part.strip()
                ]
                if not parts:
                    return None
                root = parts[0]
                current = var_types.get(root)
                if not current and root[:1].isupper():
                    current = root
                if not current:
                    return None
                for field in parts[1:]:
                    fields = struct_fields.get(current) or {}
                    current = fields.get(field)
                    if not current:
                        break
                if not current:
                    return None
                if current == "self" and owner:
                    return f"{owner}.{name}"
                resolved = self._resolve_go_method(
                    current, name, struct_fields, type_methods, set(),
                )
                if resolved:
                    return resolved
                if current[:1].isupper() or current in struct_fields:
                    return f"{current}.{name}"
                return None
        recv_match = re.search(r'([A-Za-z_]\w*)\s*\.$', before)
        if not recv_match:
            return None
        receiver = recv_match.group(1)
        if receiver == "self" and owner:
            return f"{owner}.{name}"
        if receiver in var_types:
            target = var_types[receiver]
            if not target:
                return None
            if target.startswith("__chain__:"):
                # Return type unknown locally: hand callee + member to the
                # builder, which resolves the callee's signature return type.
                return f"{target}{name}"
            resolved = self._resolve_go_method(
                target, name, struct_fields, type_methods, set(),
            )
            return resolved or f"{target}.{name}"
        if receiver in import_aliases:
            # Package-qualified call: resolve against exported function or
            # package-level type constructor.
            if name[:1].isupper():
                return name
            return name
        if receiver[:1].isupper():
            resolved = self._resolve_go_method(
                receiver, name, struct_fields, type_methods, set(),
            )
            return resolved or f"{receiver}.{name}"
        # Unknown receiver: skip rather than emitting a bare method name that
        # could suffix-match an unrelated struct/class elsewhere.
        return None

    @staticmethod
    def _resolve_go_method(
        type_name: str,
        method: str,
        struct_fields: Optional[Dict[str, Dict[str, str]]],
        type_methods: Optional[Dict[str, Set[str]]],
        visited: Set[str],
    ) -> Optional[str]:
        """Resolve a method on ``type_name`` or its embedded structs.

        Go promotes methods of embedded (anonymous) fields onto the outer
        type, so ``Pricing{Base}.Save()`` calls ``Base.Save``. Returns
        ``None`` when the method cannot be attributed with certainty (for
        example when two embedded types both declare it).
        """
        if not type_name or type_name in visited:
            return None
        visited.add(type_name)
        methods = (type_methods or {}).get(type_name) or set()
        if method in methods:
            return f"{type_name}.{method}"
        fields = (struct_fields or {}).get(type_name) or {}
        matches: List[str] = []
        for field_name, field_type in fields.items():
            if field_name != field_type:
                # only anonymous embedded fields promote methods
                continue
            found = GoParsingStrategy._resolve_go_method(
                field_type, method, struct_fields, type_methods, visited,
            )
            if found:
                matches.append(found)
        if len(matches) == 1:
            return matches[0]
        # Cross-file embedding: the embedded type's methods are not visible
        # locally, so the promoted method most likely belongs to the (single)
        # embedded type rather than the outer one.
        embeds = [ftype for fname, ftype in fields.items() if fname == ftype]
        if len(embeds) == 1:
            return f"{embeds[0]}.{method}"
        return None

    def _extract_go_function_name(self, line: str) -> Optional[str]:
        """Extract function name from Go function declaration.

        Methods are qualified as ``Receiver.Method`` to match the symbol ids
        produced in ``parse_file``.
        """
        try:
            receiver_match = re.match(
                r'func\s*\(\s*(\w+)?\s*\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*(\w+)\s*(?:\[[^\]]*\])?\s*\(',
                line,
            )
            if receiver_match:
                return f"{receiver_match.group(2)}.{receiver_match.group(3)}"
            match = re.match(r'func\s+(\w+)\s*(?:\[[^\]]*\])?\s*\(', line)
            if match:
                return match.group(1)
        except Exception:
            return None
        return None

    @staticmethod
    def _estimate_go_block_end(lines: List[str], start_index: int) -> Optional[int]:
        """Estimate the 1-based end line of a Go func block by brace depth."""
        depth = 0
        started = False
        for idx in range(start_index, len(lines)):
            text = lines[idx]
            # Ignore string literals and comments for brace counting.
            text = re.sub(r'//.*$', '', text)
            text = re.sub(r'"(?:\\.|[^"\\])*"', '""', text)
            text = re.sub(r'`[^`]*`', '""', text)
            opens = text.count('{')
            closes = text.count('}')
            if opens:
                started = True
            depth += opens - closes
            if started and depth <= 0:
                return idx + 1
        return None

    def _extract_go_imports(self, lines: List[str]) -> List[str]:
        """Extract Go import paths, handling multi-line blocks and comments."""
        imports: List[str] = []
        in_block_comment = False
        paren_depth = 0

        for raw_line in lines:
            clean_line, in_block_comment = self._strip_go_comments(raw_line, in_block_comment)
            stripped = clean_line.strip()

            if not stripped:
                continue

            if paren_depth == 0:
                if not stripped.startswith('import '):
                    continue

                remainder = stripped[len('import '):].strip()
                if not remainder:
                    continue

                imports.extend(self._extract_string_literals(remainder))

                paren_depth = (
                    self._count_unquoted_characters(remainder, '(')
                    - self._count_unquoted_characters(remainder, ')')
                )
                if paren_depth <= 0:
                    paren_depth = 0
                continue

            imports.extend(self._extract_string_literals(clean_line))
            paren_depth += self._count_unquoted_characters(clean_line, '(')
            paren_depth -= self._count_unquoted_characters(clean_line, ')')
            if paren_depth <= 0:
                paren_depth = 0

        return imports

    def _strip_go_comments(self, line: str, in_block_comment: bool) -> Tuple[str, bool]:
        """Remove Go comments from a line while tracking block comment state.

        Double-quoted and backtick string literals are respected so `//` or
        `/*` inside a literal (e.g. URLs in import paths) is not treated as
        the start of a comment.
        """
        result: List[str] = []
        i = 0
        length = len(line)
        quote: Optional[str] = None

        while i < length:
            if in_block_comment:
                if line.startswith('*/', i):
                    in_block_comment = False
                    i += 2
                else:
                    i += 1
                continue

            ch = line[i]
            if quote:
                result.append(ch)
                if quote == '"' and ch == '\\' and i + 1 < length:
                    result.append(line[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue

            if line.startswith('//', i):
                break

            if line.startswith('/*', i):
                in_block_comment = True
                i += 2
                continue

            if ch in ('"', '`'):
                quote = ch
            result.append(ch)
            i += 1

        return ''.join(result), in_block_comment

    def _mask_go_source(self, lines: List[str]) -> List[str]:
        """Blank out Go comments and string literal contents line by line.

        Line count and offsets are preserved (replaced chars become spaces),
        producing a skeleton suitable for brace counting and regex scanning.
        Handles `//`, `/* ... */` (multi-line), double-quoted strings with
        escapes, and backtick raw strings that can span lines.
        """
        masked: List[str] = []
        in_block_comment = False
        in_raw_string = False
        for line in lines:
            out: List[str] = []
            i = 0
            while i < len(line):
                ch = line[i]
                if in_block_comment:
                    if line.startswith("*/", i):
                        in_block_comment = False
                        out.append("  ")
                        i += 2
                    else:
                        out.append(" ")
                        i += 1
                    continue
                if in_raw_string:
                    if ch == "`":
                        in_raw_string = False
                        out.append(" ")
                    else:
                        out.append(" ")
                    i += 1
                    continue
                if line.startswith("//", i):
                    break
                if line.startswith("/*", i):
                    in_block_comment = True
                    out.append("  ")
                    i += 2
                    continue
                if ch == "`":
                    in_raw_string = True
                    out.append(" ")
                    i += 1
                    continue
                if ch == '"':
                    out.append(" ")
                    i += 1
                    while i < len(line):
                        c = line[i]
                        if c == "\\":
                            out.append("  " if i + 1 < len(line) else " ")
                            i += 2
                            continue
                        out.append(" ")
                        i += 1
                        if c == '"':
                            break
                    continue
                out.append(ch)
                i += 1
            masked.append("".join(out))
        return masked

    def _extract_string_literals(self, line: str) -> List[str]:
        """Return string literal values found in a line (supports " and `)."""
        literals: List[str] = []
        i = 0
        length = len(line)

        while i < length:
            char = line[i]
            if char not in ('"', '`'):
                i += 1
                continue

            delimiter = char
            i += 1
            buffer: List[str] = []
            while i < length:
                current = line[i]
                if delimiter == '"':
                    if current == '\\':
                        if i + 1 < length:
                            buffer.append(line[i + 1])
                            i += 2
                            continue
                    elif current == '"':
                        literals.append(''.join(buffer))
                        i += 1
                        break
                else:  # Raw string delimited by backticks
                    if current == '`':
                        literals.append(''.join(buffer))
                        i += 1
                        break

                buffer.append(current)
                i += 1
            else:
                break

        return literals

    def _count_unquoted_characters(self, line: str, target: str) -> int:
        """Count occurrences of a character outside string literals."""
        count = 0
        i = 0
        length = len(line)
        delimiter: Optional[str] = None

        while i < length:
            char = line[i]
            if delimiter is None:
                if char in ('"', '`'):
                    delimiter = char
                elif char == target:
                    count += 1
            else:
                if delimiter == '"':
                    if char == '\\':
                        i += 2
                        continue
                    if char == '"':
                        delimiter = None
                elif delimiter == '`' and char == '`':
                    delimiter = None

            i += 1

        return count

    def _extract_go_comment(self, lines: List[str], line_index: int) -> Optional[str]:
        """Extract Go comment (docstring) from lines preceding the given line.
        
        Go documentation comments are regular comments that appear immediately before
        the declaration, with no blank line in between.
        """
        comment_lines = []
        
        # Look backwards from the line before the declaration
        i = line_index - 1
        while i >= 0:
            stripped = lines[i].strip()
            
            # Stop at empty line
            if not stripped:
                break
            
            # Single-line comment
            if stripped.startswith('//'):
                comment_text = stripped[2:].strip()
                comment_lines.insert(0, comment_text)
                i -= 1
            # Multi-line comment block
            elif stripped.startswith('/*') or stripped.endswith('*/'):
                # Handle single-line /* comment */
                if stripped.startswith('/*') and stripped.endswith('*/'):
                    comment_text = stripped[2:-2].strip()
                    comment_lines.insert(0, comment_text)
                    i -= 1
                # Handle multi-line comment block
                elif stripped.endswith('*/'):
                    # Found end of multi-line comment, collect until start
                    temp_lines = []
                    temp_lines.insert(0, stripped[:-2].strip())
                    i -= 1
                    while i >= 0:
                        temp_stripped = lines[i].strip()
                        if temp_stripped.startswith('/*'):
                            temp_lines.insert(0, temp_stripped[2:].strip())
                            comment_lines = temp_lines + comment_lines
                            i -= 1
                            break
                        else:
                            temp_lines.insert(0, temp_stripped)
                            i -= 1
                    break
                else:
                    break
            else:
                # Not a comment, stop looking
                break
        
        if comment_lines:
            # Join with newlines and clean up
            docstring = '\n'.join(comment_lines)
            return docstring if docstring else None
        
        return None

    def _extract_go_called_functions(self, line: str) -> List[str]:
        """Extract function names that are being called in this line."""
        called_functions = []

        # Find patterns like: functionName( or obj.methodName(
        patterns = [
            r'(\w+)\s*\(',  # functionName(
            r'\.(\w+)\s*\(',  # .methodName(
        ]

        for pattern in patterns:
            matches = re.findall(pattern, line)
            called_functions.extend(matches)

        return called_functions
