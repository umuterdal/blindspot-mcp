"""
Dart parsing strategy using regex and scope tracking.
"""

import re
from typing import Dict, List, Optional, Set, Tuple

from .base_strategy import ParsingStrategy
from ..models import FileInfo, SymbolInfo


# Identifiers that look like calls but must not be treated as cross-file refs.
_DART_CALL_BLACKLIST: Set[str] = {
    "if", "for", "while", "switch", "catch", "return", "assert",
    "super", "this", "throw", "await", "yield", "new", "const", "final",
    "var", "print", "setState", "runApp",
}


class DartParsingStrategy(ParsingStrategy):
    """Dart-specific parsing strategy for Flutter and server-side Dart projects."""

    _CLASS_RE = re.compile(
        r"^\s*(?:(?:abstract|base|sealed|final|interface|mixin)\s+)*"
        r"(?:class|mixin|extension|enum)\s+(?!on\b)(\w+)?"
    )
    # Constructor: `Screen(...)`, `const Screen({...}) : super(...);`,
    # `factory Screen.fromJson(...)`. The class name is validated against the
    # enclosing class in parse_file so `Screen copyWith()` is not mistaken.
    _CTOR_RE = re.compile(
        r"^\s*(?:(?:const|factory|external)\s+)*(\w+)(?:\s*\.\s*(\w+))?\s*\("
    )
    _GETTER_RE = re.compile(
        r"^\s*(?:static\s+)?(?:[\w<>\?\[\],]+\s+)+get\s+(\w+)\s*(?:=>|\{)"
    )
    _FUNCTION_RE = re.compile(
        r"^\s*(?!if\b|for\b|while\b|switch\b|catch\b|return\b)"
        r"(?:static\s+)?(?:[\w<>\?\[\],]+\s+)+(\w+)\s*\([^;\n]*\)\s*"
        r"(?:async\s*\*?\s*|sync\s*\*\s*)?(?:\{|=>)"
    )
    # Multiline signature: declaration line ends without a body; the closing
    # `) {` or `=>` arrives on a later line.
    _FUNCTION_START_RE = re.compile(
        r"^\s*(?!if\b|for\b|while\b|switch\b|catch\b|return\b)"
        r"(?:static\s+)?(?:[\w<>\?\[\],]+\s+)+(\w+)\s*(?:\(|$)"
    )
    _IMPORT_RE = re.compile(r'(?:import|export|part)\s+[\'"]([^\'"]+)[\'"]')
    _CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
    # Receiver-qualified call sites: `this.pay()`, `w?.pay()`, `w!.pay()`,
    # `Wallet.pay()`, `super.pay()`, `this.w.pay()`.
    _MEMBER_CALL_RE = re.compile(
        r"(?P<recv>[A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*(?P<member>[A-Za-z_]\w*)\s*\("
    )
    # Constructor-chain call: `PricingService().rateFor(x)`.
    _CHAIN_CTOR_RE = re.compile(
        r"\b(?P<type>[A-Z]\w*)\s*\(\s*\)\s*(?:\?\.|!\.|\.)\s*"
        r"(?P<member>[A-Za-z_]\w*)\s*\("
    )
    _EXTENDS_RE = re.compile(r"\bextends\s+([A-Za-z_]\w*)")
    _WITH_RE = re.compile(
        r"\bwith\s+([A-Za-z_]\w*(?:\s*<[^>]*>)?"
        r"(?:\s*,\s*[A-Za-z_]\w*(?:\s*<[^>]*>)?)*)"
    )
    _FIELD_RE = re.compile(
        r"^\s*(?:(?:static|final|late|const|covariant|external|abstract|required)\s+)*"
        r"([A-Z]\w*(?:<[^>]*>)?)\??\s+([A-Za-z_]\w*)\s*(?:=|;|,)"
    )
    _LOCAL_DECL_RE = re.compile(
        r"(?:^|[;{]\s*|\s)(?:(?:final|var|late|const)\s+)*"
        r"([A-Z]\w*(?:<[^>]*>)?)\??\s+([A-Za-z_]\w*)\s*(?:;|=)"
    )
    _LOCAL_CTOR_RE = re.compile(
        r"(?:(?:final|var|late|const)\s+)?"
        r"(?:([A-Z]\w*(?:<[^>]*>)?)\??\s+)?"
        r"([A-Za-z_]\w*)\s*=\s*(?:new\s+)?([A-Z]\w*)(?:<[^>]*>)?\s*\("
    )
    _PARAM_RE = re.compile(
        r"(?:^|[(,\s{])(?:required\s+|covariant\s+|final\s+|const\s+)*"
        r"([A-Z]\w*(?:<[^>]*>)?)\??\s+([A-Za-z_]\w*)"
    )
    # Continuation of a method chain after a call: ``f.make().pay()``.
    _CHAIN_TAIL_RE = re.compile(
        r"\s*(?:\?\.|!\.|\.)\s*([A-Za-z_]\w*)\s*\("
    )
    # Local initialized from a method call: ``var w = f.make()`` /
    # ``final w = Factory().make()`` (explicit ``Wallet w = ...`` is handled
    # by ``_LOCAL_DECL_RE``).
    _LOCAL_METHOD_RE = re.compile(
        r"\b(?:(?:final|var|late|const)\s+)+([A-Za-z_]\w*)\s*=\s*"
        r"(?:([A-Z]\w*)\s*\(\s*\)|([A-Za-z_]\w*))"
        r"\s*(?:\?\.|!\.|\.)\s*([A-Za-z_]\w*)\s*\("
    )

    def get_language_name(self) -> str:
        return "dart"

    def get_supported_extensions(self) -> List[str]:
        return [".dart"]

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Dart source using regex-based scope tracking."""
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        # Blank out block comments while preserving line positions so braces
        # or calls inside /* ... */ do not corrupt block boundaries.
        lines = self._strip_block_comments(content).splitlines()
        class_scopes = self._extract_class_scopes(lines)
        imports = [match.group(1) for match in self._IMPORT_RE.finditer(content)]

        # Map (symbol_id, start_line, end_line) so we can later scan function
        # bodies for call sites that become pending_calls.
        function_ranges: List[Tuple[str, int, int]] = []
        # Inline members share their declaration line with sibling members.
        # Map symbol_id -> (line, start_col, end_col) so call scanning and
        # field extraction only look at the member's own slice of that line.
        member_spans: Dict[str, Tuple[int, int, int]] = {}

        for scope in class_scopes:
            class_name = scope["name"]
            if not class_name:
                continue
            symbol_id = self._create_symbol_id(file_path, class_name)
            symbols[symbol_id] = SymbolInfo(
                type=scope["type"],
                file=file_path,
                line=scope["start_line"],
                end_line=scope["end_line"],
                signature=scope["signature"],
            )
            classes.append(class_name)
            # One-line container bodies: ``mixin Logging { void log() {} }``
            # / ``class Money { void charge() {} }``. The per-line pass below
            # only sees the container line and cannot recover its members.
            self._extract_inline_members(
                scope, file_path, symbols, methods, function_ranges,
                lines, member_spans,
            )
            if re.search(r"\babstract\b", str(scope.get("signature") or "")):
                self._extract_abstract_members(
                    scope, file_path, symbols, methods, lines,
                )

        index = 0
        while index < len(lines):
            raw_line = lines[index]
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("//"):
                index += 1
                continue

            owner = self._find_enclosing_class(class_scopes, index + 1)
            ctor_match = self._CTOR_RE.match(stripped)
            if ctor_match and owner and ctor_match.group(1) == owner:
                named = ctor_match.group(2)
                canonical_name = f"{owner}.{named}" if named else f"{owner}.{owner}"
                symbol_id = self._create_symbol_id(file_path, canonical_name)
                if symbol_id not in symbols:
                    end_line = self._estimate_block_end(lines, index)
                    symbols[symbol_id] = SymbolInfo(
                        type="constructor",
                        file=file_path,
                        line=index + 1,
                        end_line=end_line,
                        signature=stripped,
                    )
                    methods.append(canonical_name)
                    function_ranges.append((symbol_id, index + 1, end_line))
                index += 1
                continue

            getter_match = self._GETTER_RE.match(stripped)
            if getter_match and owner:
                canonical_name = f"{owner}.{getter_match.group(1)}"
                symbol_id = self._create_symbol_id(file_path, canonical_name)
                if symbol_id not in symbols:
                    end_line = self._estimate_block_end(lines, index)
                    symbols[symbol_id] = SymbolInfo(
                        type="method",
                        file=file_path,
                        line=index + 1,
                        end_line=end_line,
                        signature=stripped,
                    )
                    methods.append(canonical_name)
                    function_ranges.append((symbol_id, index + 1, end_line))
                index += 1
                continue

            function_match = self._FUNCTION_RE.match(stripped)
            signature_text = stripped
            declaration_line = index + 1
            # One-line unnamed extension: ``extension on Wallet { void refund() {} }``.
            # Its members are addressed like functions but behave as methods of
            # the extended type. Extract them directly (the header regex does
            # not accept ``extension on``, so they would otherwise be lost).
            if not function_match and re.match(r"^extension\s+on\s+[A-Za-z_]\w*\s*\{", stripped):
                ext_bare = re.match(r"^extension\s+on\s+([A-Za-z_]\w*)\s*\{", stripped)
                assert ext_bare is not None
                ext_on_name = ext_bare.group(1)
                body_start_col = ext_bare.end()
                body_end_col = self._scan_balanced_brace(stripped, body_start_col - 1)
                for inner in self._INLINE_MEMBER_RE.finditer(stripped[body_start_col:body_end_col - 1]):
                    member = inner.group(1)
                    if not member or member in ("if", "for", "while", "switch", "return", "class", "mixin"):
                        continue
                    canonical = member
                    symbol_id = self._create_symbol_id(file_path, canonical)
                    if symbol_id in symbols:
                        continue
                    symbols[symbol_id] = SymbolInfo(
                        type="function",
                        file=file_path,
                        line=index + 1,
                        end_line=index + 1,
                        signature=inner.group(0).strip(),
                    )
                    if member not in functions:
                        functions.append(member)
                    function_ranges.append((symbol_id, index + 1, index + 1))
                index += 1
                continue
            if not function_match:
                # Try a multiline signature: accumulate up to 4 lines until
                # the closing paren and body opener/arrow appear.
                if self._FUNCTION_START_RE.match(stripped) and "(" in stripped:
                    combined = stripped
                    look = index + 1
                    match = None
                    while look < len(lines) and look < index + 5:
                        combined = f"{combined} {lines[look].strip()}"
                        match = self._FUNCTION_RE.match(combined)
                        if match:
                            break
                        look += 1
                    function_match = match
                    signature_text = combined
            if not function_match:
                index += 1
                continue

            function_name = function_match.group(1)
            owner = self._find_enclosing_class(class_scopes, declaration_line)
            if owner:
                canonical_name = f"{owner}.{function_name}"
                symbol_type = "method"
            else:
                canonical_name = function_name
                symbol_type = "function"

            symbol_id = self._create_symbol_id(file_path, canonical_name)
            if symbol_id in symbols:
                index += 1
                continue

            if owner:
                methods.append(canonical_name)
            else:
                functions.append(function_name)

            end_line = self._estimate_block_end(lines, index)
            symbols[symbol_id] = SymbolInfo(
                type=symbol_type,
                file=file_path,
                line=declaration_line,
                end_line=end_line,
                signature=signature_text,
            )
            function_ranges.append((symbol_id, declaration_line, end_line))
            index += 1

        pending_calls = self._collect_pending_calls(
            lines, function_ranges, symbols, class_scopes, imports,
            member_spans,
        )

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(lines),
            symbols={"functions": functions, "classes": classes, "methods": methods},
            imports=imports,
            exports=list(dict.fromkeys(classes + functions)),
        )
        if pending_calls:
            file_info.pending_calls = pending_calls
        return symbols, file_info

    def _collect_pending_calls(
        self,
        lines: List[str],
        function_ranges: List[Tuple[str, int, int]],
        symbols: Optional[Dict[str, SymbolInfo]] = None,
        class_scopes: Optional[List[Dict[str, object]]] = None,
        imports: Optional[List[str]] = None,
        member_spans: Optional[Dict[str, Tuple[int, int, int]]] = None,
    ) -> List[Tuple[str, str]]:
        """Scan function bodies for call-site names, emitting (caller, called).

        Receiver-aware: ``this.pay()`` / bare ``pay()`` inside a class, typed
        parameters/locals/fields (``w.pay()``), constructor chains
        (``Wallet().pay()``), static ``Wallet.pay()`` and ``super.pay()`` are
        qualified with their owning type so same-named methods in other
        classes/files do not collide. Collection/map iteration, lambdas,
        ``await``/``Future.then``, factory constructors, cascades and
        extension methods also resolve their receiver types.
        """
        symbols = symbols or {}
        imports = imports or []
        class_names, ancestors, fields = self._collect_class_info(
            lines, class_scopes or [], function_ranges, symbols, member_spans
        )
        method_returns = self._collect_method_returns(
            symbols, class_names, imports
        )
        future_inners = self._collect_future_inners(
            symbols, class_names, imports
        )
        factories = self._collect_factories(lines, symbols, class_names)
        ext_named, ext_unnamed = self._collect_extensions(lines, class_scopes or [])
        pending: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()

        def _emit(caller_id: str, called: str) -> None:
            key = (caller_id, called)
            if key in seen:
                return
            seen.add(key)
            pending.append(key)

        COLLECTION_BUILTINS = {
            "forEach", "map", "where", "any", "every", "firstWhere",
            "lastWhere", "fold", "then",
        }
        COLLECTION_METHODS = {
            "forEach", "map", "where", "any", "every",
            "firstWhere", "lastWhere", "fold",
        }
        _LAMBDA_RE = re.compile(
            r"(?P<recv>[A-Za-z_]\w*(?:\s*(?:\?\.|!\.|\.)\s*[A-Za-z_]\w*"
            r"|\s*(?:\[[^\]]*\])+)*)"
            r"\s*(?:\?\.|!\.|\.)\s*(?P<method>"
            + "|".join(sorted(COLLECTION_METHODS))
            + r")\s*(?P<mopen>\()\s*"
            r"(?:[^,()]+,\s*)?"
            r"(?:\((?P<paren>[^()]*)\)|(?P<ident>[A-Za-z_]\w*))\s*"
            r"(?:async\s*)?(?P<arrow>=>|\{)"
        )
        _THEN_RE = re.compile(
            r"(?:(?P<obj>[A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*)?"
            r"(?P<func>[A-Za-z_]\w*)\s*\(\s*\)\s*\.\s*(?P<then>then)\s*"
            r"(?P<topen>\()\s*"
            r"(?:\((?P<paren>[^()]*)\)|(?P<ident>[A-Za-z_]\w*))\s*"
            r"(?:async\s*)?(?P<arrow>=>|\{)"
        )
        _FOR_IN_RE = re.compile(
            r"\bfor\s*\(\s*(?:(?:final|var|const|late)\s+)?"
            r"(?:([A-Z]\w*(?:<[^>]*>)?)\??\s+)?([A-Za-z_]\w*)\s+in\s+"
            r"([^)]+?)\s*\)\s*(\{)?"
        )
        _AWAIT_FUNC_RE = re.compile(
            r"\b(?:(?:final|var|late|const)\s+)+([A-Za-z_]\w*)\s*=\s*await\s+"
            r"([A-Za-z_]\w*)\s*\("
        )
        _AWAIT_METHOD_RE = re.compile(
            r"\b(?:(?:final|var|late|const)\s+)+([A-Za-z_]\w*)\s*=\s*await\s+"
            r"([A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*([A-Za-z_]\w*)\s*\("
        )
        _CASCADE_RE = re.compile(
            r"(?:(?P<recv>[A-Za-z_]\w*)\s*)?\.\.\s*(?P<member>[A-Za-z_]\w*)\s*\("
        )
        _SUBSCRIPT_CALL_RE = re.compile(
            r"(?P<base>[A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)+(?:!|\?)?\s*"
            r"(?:\?\.|!\.|\.)\s*(?P<member>[A-Za-z_]\w*)\s*\("
        )
        _PROP_CALL_RE = re.compile(
            r"(?P<base>[A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*"
            r"(?P<prop>first|last|single)\s*(?:\?\.|!\.|\.)\s*"
            r"(?P<member>[A-Za-z_]\w*)\s*\("
        )

        def _find_brace_close(text: str, open_idx: int) -> Optional[int]:
            depth = 0
            for idx in range(open_idx, len(text)):
                char = text[idx]
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        return idx
            return None

        for caller_id, start_line, end_line in function_ranges:
            # start_line is 1-based; convert to a 0-based index and always
            # include the declaration line itself so ``=>`` arrow bodies and
            # one-line `{ ... }` blocks emit their calls too.
            body_start = max(0, start_line - 1)
            body_end = min(len(lines), max(end_line, start_line))
            short_name = caller_id.split("::")[-1] if caller_id else ""
            own_name = short_name.split(".")[-1] if short_name else ""
            owner = short_name.rsplit(".", 1)[0] if "." in short_name else None
            ext_on: Optional[str] = None
            ext_own: Optional[str] = None
            if owner and owner in ext_named:
                ext_on = ext_named[owner]
                ext_own = owner
            elif not owner:
                for ext_start, ext_end, on_type in ext_unnamed:
                    if ext_start <= body_start + 1 <= ext_end or (
                        ext_start <= body_end <= ext_end
                    ):
                        ext_on = on_type
                        break
            ext_on_known = (
                ext_on
                if ext_on and self._type_known(ext_on, class_names, imports)
                else None
            )
            caller_symbol = symbols.get(caller_id)
            params = self._extract_param_types(
                getattr(caller_symbol, "signature", "") or ""
            )
            span = (member_spans or {}).get(caller_id)
            locals_seen: Dict[str, str] = {}
            active_scopes: List[Tuple[int, Dict[str, str]]] = []
            brace_depth = 0
            handled: List[Tuple[int, int]] = []

            def _overlaps(start: int, end: int) -> bool:
                return any(start < h_end and end > h_start for h_start, h_end in handled)

            def _call_close_paren(text: str, open_index: int) -> Optional[int]:
                depth = 0
                for idx in range(open_index, len(text)):
                    char = text[idx]
                    if char == "(":
                        depth += 1
                    elif char == ")":
                        depth -= 1
                        if depth == 0:
                            return idx
                return None

            for i in range(body_start, body_end):
                raw = lines[i]
                if span is not None and i + 1 == span[0]:
                    # Inline member: only scan the member's own slice so
                    # sibling members on the same line are not attributed.
                    raw = raw[span[1]:span[2]]
                stripped = raw.strip()
                if not stripped or stripped.startswith("//"):
                    continue
                cleaned = self._strip_strings(raw)
                depth_cleaned = self._strip_strings(raw)
                handled.clear()
                if i == body_start:
                    # Drop the declaration's own signature part so its name is
                    # not mistaken for a recursive call.
                    paren = cleaned.find("(")
                    if paren != -1:
                        cleaned = cleaned[paren + 1:] if own_name and f"{own_name}(" in cleaned else cleaned
                line_locals = self._extract_locals(cleaned)
                line_scoped: List[Tuple[int, int, str, str]] = []

                def _lookup_type(
                    name: str,
                    pos: int,
                    scoped: Optional[List[Tuple[int, int, str, str]]] = None,
                ) -> Optional[str]:
                    for s_start, s_end, s_name, s_type in reversed(
                        scoped if scoped is not None else line_scoped
                    ):
                        if s_name == name and s_start < pos < s_end:
                            return s_type
                    for _, bindings in reversed(active_scopes):
                        if name in bindings:
                            return bindings[name]
                    for lpos, lname, ltyp in line_locals:
                        if lname == name and lpos < pos:
                            return ltyp
                    if name in locals_seen:
                        return locals_seen[name]
                    if name in params:
                        return params[name]
                    if owner:
                        field_type = fields.get(owner, {}).get(name)
                        if not field_type and ext_on_known:
                            field_type = fields.get(ext_on_known, {}).get(name)
                        if field_type:
                            return field_type
                    return None

                def _iteration_element_type(
                    expr: str, pos: int, scoped: Optional[List[Tuple[int, int, str, str]]] = None,
                ) -> Optional[str]:
                    expr = expr.strip()
                    values_match = re.match(r"^([A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*values$", expr)
                    if values_match:
                        base_t = _lookup_type(values_match.group(1), pos, scoped)
                        if base_t:
                            return self._container_values_type(base_t, class_names, imports)
                    prop_match = re.match(r"^([A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*(?:first|last|single)$", expr)
                    if prop_match:
                        base_t = _lookup_type(prop_match.group(1), pos, scoped)
                        if base_t:
                            return self._container_element_type(base_t, class_names, imports)
                    sub_match = re.match(r"^([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)+(?:!|\?)?$", expr)
                    if sub_match:
                        base_t = _lookup_type(sub_match.group(1), pos, scoped)
                        if base_t:
                            elem = self._container_element_type(base_t, class_names, imports)
                            if elem:
                                return elem
                            return self._container_values_type(base_t, class_names, imports)
                    base_t = _lookup_type(expr, pos, scoped)
                    return self._container_element_type(base_t, class_names, imports)

                def _future_inner_for_call(
                    func: str, obj: Optional[str], pos: int,
                ) -> Optional[str]:
                    if obj:
                        obj_type = _lookup_type(obj, pos)
                        if obj_type:
                            return future_inners.get(f"{obj_type}.{func}")
                        return None
                    return future_inners.get(func)

                # Infer ``var w = f.make()`` / ``final w = Wallet.make()``
                # locals from same-file method return types and factory
                # constructors, in source order so later declarations on the
                # same line see earlier ones.
                for match in sorted(
                    self._LOCAL_METHOD_RE.finditer(cleaned),
                    key=lambda item: item.start(),
                ):
                    name = match.group(1)
                    ctor_type = match.group(2)
                    recv = match.group(3)
                    callee = match.group(4)
                    if ctor_type:
                        receiver_type: Optional[str] = ctor_type
                    else:
                        typed = {
                            lname: ltyp
                            for lpos, lname, ltyp in line_locals
                            if lpos < match.start()
                        }
                        receiver_type = typed.get(recv) or locals_seen.get(recv)
                        if receiver_type is None:
                            receiver_type = params.get(recv)
                        if receiver_type is None and owner:
                            receiver_type = fields.get(owner, {}).get(recv)
                        if (
                            receiver_type is None
                            and recv[:1].isupper()
                            and (recv in class_names or self._type_known(recv, class_names, imports))
                        ):
                            receiver_type = recv
                    if not receiver_type:
                        continue
                    inferred = factories.get(f"{receiver_type}.{callee}")
                    if not inferred:
                        inferred = self._method_return_type(
                            receiver_type,
                            callee,
                            method_returns,
                            symbols,
                            class_names,
                            ancestors,
                        )
                    if inferred and self._type_known(
                        inferred, class_names, imports
                    ):
                        line_locals.append((match.start(), name, inferred))

                # `final w = await load();` / `await f.load()` Future unwrap.
                for match in _AWAIT_FUNC_RE.finditer(cleaned):
                    inner = future_inners.get(match.group(2))
                    if inner and self._type_known(inner, class_names, imports):
                        line_locals.append((match.start(), match.group(1), inner))
                for match in _AWAIT_METHOD_RE.finditer(cleaned):
                    recv_type = _lookup_type(match.group(2), match.start())
                    if recv_type:
                        inner = future_inners.get(f"{recv_type}.{match.group(3)}")
                        if inner and self._type_known(inner, class_names, imports):
                            line_locals.append((match.start(), match.group(1), inner))
                line_locals.sort(key=lambda item: item[0])

                def _emit_member_called(name: str) -> None:
                    if name and name not in _DART_CALL_BLACKLIST:
                        _emit(caller_id, name)

                # Register iteration/closure bindings scoped to their body.
                pending_active: List[Tuple[int, Dict[str, str]]] = []
                for match in _FOR_IN_RE.finditer(cleaned):
                    explicit_type = match.group(1)
                    var_name = match.group(2)
                    iterable_expr = match.group(3)
                    if explicit_type:
                        elem_type = explicit_type if self._type_known(explicit_type, class_names, imports) else None
                    else:
                        elem_type = _iteration_element_type(iterable_expr, match.start())
                    if not elem_type or not self._type_known(elem_type, class_names, imports):
                        continue
                    brace_pos = match.end() - 1 if match.group(4) else -1
                    if brace_pos >= 0 and cleaned[brace_pos:brace_pos + 1] == "{":
                        close_pos = _find_brace_close(cleaned, brace_pos)
                        if close_pos is not None:
                            line_scoped.append((match.start(), close_pos + 1, var_name, elem_type))
                        else:
                            line_scoped.append((match.start(), len(cleaned), var_name, elem_type))
                            open_depth = (
                                brace_depth
                                + cleaned[:brace_pos].count("{")
                                - cleaned[:brace_pos].count("}")
                                + 1
                            )
                            pending_active.append((open_depth, {var_name: elem_type}))
                    else:
                        line_scoped.append((match.start(), len(cleaned), var_name, elem_type))

                for match in _LAMBDA_RE.finditer(cleaned):
                    method = match.group("method")
                    recv_expr = match.group("recv").strip()
                    param_text = match.group("paren") or match.group("ident") or ""
                    arrow = match.group("arrow")
                    elem_type = _iteration_element_type(recv_expr, match.start())
                    if not elem_type or not self._type_known(elem_type, class_names, imports):
                        continue
                    bindings: Dict[str, str] = {}
                    for p_idx, part in enumerate(param_text.split(",")):
                        if not part.strip():
                            continue
                        part = re.sub(r"^(?:final|const)\s+", "", part.strip())
                        pm = re.match(r"^(?:([A-Z]\w*(?:<[^>]*>)?)\??\s+)?([A-Za-z_]\w*)$", part)
                        if not pm:
                            continue
                        ptype = pm.group(1)
                        pname = pm.group(2)
                        if ptype:
                            if self._type_known(ptype, class_names, imports):
                                bindings[pname] = ptype
                            continue
                        if method == "fold":
                            if p_idx == 1:
                                bindings[pname] = elem_type
                        elif p_idx == 0:
                            bindings[pname] = elem_type
                    if not bindings:
                        continue
                    opener = match.end() - 1
                    if arrow == "{":
                        close_pos = _find_brace_close(cleaned, opener)
                        if close_pos is not None:
                            for pname, ptype in bindings.items():
                                line_scoped.append((opener, close_pos + 1, pname, ptype))
                        else:
                            for pname, ptype in bindings.items():
                                line_scoped.append((opener, len(cleaned), pname, ptype))
                            open_depth = (
                                brace_depth
                                + cleaned[:opener].count("{")
                                - cleaned[:opener].count("}")
                                + 1
                            )
                            pending_active.append((open_depth, bindings))
                    else:
                        close_pos = _call_close_paren(cleaned, match.start("mopen"))
                        end_pos = close_pos + 1 if close_pos is not None else len(cleaned)
                        for pname, ptype in bindings.items():
                            line_scoped.append((opener, end_pos, pname, ptype))
                    # A known collection receiver's `forEach`/`map`/... is a
                    # builtin, not a project method.
                    recv_base_type = _lookup_type(recv_expr, match.start())
                    if (
                        self._is_collection_type(recv_base_type or "")
                        or re.match(r"^[A-Za-z_]\w*\s*(?:\?\.|!\.|\.)\s*values$", recv_expr)
                        or re.match(r"^[A-Za-z_]\w*\s*\[", recv_expr)
                        or re.match(r"^[A-Za-z_]\w*\s*(?:\?\.|!\.|\.)\s*(?:first|last|single)$", recv_expr)
                    ):
                        handled.append(match.span("method"))

                for match in _THEN_RE.finditer(cleaned):
                    inner = _future_inner_for_call(match.group("func"), match.group("obj"), match.start())
                    if not inner or not self._type_known(inner, class_names, imports):
                        continue
                    param_text = match.group("paren") or match.group("ident") or ""
                    pm = re.match(
                        r"^(?:([A-Z]\w*(?:<[^>]*>)?)\??\s+)?([A-Za-z_]\w*)$",
                        re.sub(r"^(?:final|const)\s+", "", param_text.strip()),
                    )
                    if not pm:
                        continue
                    ptype = pm.group(1) if pm.group(1) and self._type_known(pm.group(1), class_names, imports) else inner
                    pname = pm.group(2)
                    opener = match.end() - 1
                    arrow = match.group("arrow")
                    if arrow == "{":
                        close_pos = _find_brace_close(cleaned, opener)
                        if close_pos is not None:
                            line_scoped.append((opener, close_pos + 1, pname, ptype))
                        else:
                            line_scoped.append((opener, len(cleaned), pname, ptype))
                            open_depth = (
                                brace_depth
                                + cleaned[:opener].count("{")
                                - cleaned[:opener].count("}")
                                + 1
                            )
                            pending_active.append((open_depth, {pname: ptype}))
                    else:
                        close_pos = _call_close_paren(cleaned, match.start("topen"))
                        end_pos = close_pos + 1 if close_pos is not None else len(cleaned)
                        line_scoped.append((opener, end_pos, pname, ptype))
                    handled.append(match.span("then"))

                # Append pending multiline scopes only after this line's
                # lookup setup; they become active from the next line.
                def _receiver_type(recv: str, pos: int) -> Optional[str]:
                    type_name = _lookup_type(recv, pos)
                    if type_name is None:
                        # `h.wallet.pay()` / `b.holder.wallet.pay()`: resolve
                        # the receiver as a field of the preceding expression.
                        prefix_match = re.search(
                            r"([A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*$",
                            cleaned[:pos],
                        )
                        if prefix_match:
                            qualifier_type = _receiver_type(
                                prefix_match.group(1), prefix_match.start()
                            )
                            if qualifier_type:
                                type_name = fields.get(qualifier_type, {}).get(recv)
                    if type_name is None and recv[:1].isupper():
                        # Static call / class-name receiver: ``Money.charge()``.
                        if recv in class_names or self._type_known(
                            recv, class_names, imports
                        ):
                            type_name = recv
                    return type_name

                def _return_type(type_name: Optional[str], member: str) -> Optional[str]:
                    if type_name:
                        factory_type = factories.get(f"{type_name}.{member}")
                        if factory_type:
                            return factory_type
                    return self._method_return_type(
                        type_name,
                        member,
                        method_returns,
                        symbols,
                        class_names,
                        ancestors,
                    )

                def _emit_chain_tail(
                    start_after: int,
                    receiver_type: Optional[str],
                ) -> None:
                    """Walk ``.member(...)`` chains after a call for known types."""
                    cursor = start_after
                    current_type = receiver_type
                    while current_type:
                        tail = self._CHAIN_TAIL_RE.match(cleaned, cursor)
                        if not tail:
                            return
                        next_member = tail.group(1)
                        member_start, member_end = tail.span(1)
                        handled.append((member_start, member_end))
                        if next_member in _DART_CALL_BLACKLIST:
                            return
                        _emit_member_called(
                            self._qualify_on_type(
                                current_type,
                                next_member,
                                symbols,
                                class_names,
                                ancestors,
                            )
                        )
                        close = _call_close_paren(cleaned, tail.end() - 1)
                        if close is None:
                            return
                        current_type = _return_type(current_type, next_member)
                        cursor = close + 1

                def _emit_member_on_type(type_name: Optional[str], member: str) -> None:
                    if self._is_collection_type(type_name or "") or type_name in ("Future", "FutureOr"):
                        if member in COLLECTION_BUILTINS:
                            return
                    if type_name and self._type_known(type_name, class_names, imports):
                        _emit_member_called(
                            self._qualify_on_type(
                                type_name, member, symbols, class_names, ancestors
                            )
                        )
                    else:
                        _emit_member_called(member)

                # Cascade `w..pay()` inherits the `.` receiver typing.
                last_cascade_recv: Optional[str] = None
                for match in _CASCADE_RE.finditer(cleaned):
                    member = match.group("member")
                    recv = match.group("recv") or last_cascade_recv
                    last_cascade_recv = recv
                    handled.append(match.span("member"))
                    if not recv or member in _DART_CALL_BLACKLIST:
                        continue
                    type_name = _receiver_type(recv, match.start())
                    _emit_member_on_type(type_name, member)

                # Subscript receivers: `xs[0].pay()`, `m['k']!.pay()`.
                for match in _SUBSCRIPT_CALL_RE.finditer(cleaned):
                    member = match.group("member")
                    handled.append(match.span("member"))
                    if member in _DART_CALL_BLACKLIST:
                        continue
                    base_type = _receiver_type(match.group("base"), match.start())
                    elem_type = None
                    if base_type:
                        elem_type = self._container_element_type(base_type, class_names, imports)
                        if elem_type is None:
                            elem_type = self._container_values_type(base_type, class_names, imports)
                    _emit_member_on_type(elem_type, member)
                    close = _call_close_paren(cleaned, match.end() - 1)
                    if close is not None and elem_type:
                        _emit_chain_tail(close + 1, _return_type(elem_type, member))

                # `.first` / `.last` receivers: `xs.first.pay()`.
                for match in _PROP_CALL_RE.finditer(cleaned):
                    member = match.group("member")
                    handled.append(match.span("member"))
                    if member in _DART_CALL_BLACKLIST:
                        continue
                    base_type = _receiver_type(match.group("base"), match.start())
                    elem_type = self._container_element_type(base_type or "", class_names, imports)
                    _emit_member_on_type(elem_type, member)
                    close = _call_close_paren(cleaned, match.end() - 1)
                    if close is not None and elem_type:
                        _emit_chain_tail(close + 1, _return_type(elem_type, member))

                # ``Wallet().pay()` / ``const Wallet().pay()`` chains.
                for match in self._CHAIN_CTOR_RE.finditer(cleaned):
                    member = match.group("member")
                    handled.append(match.span("member"))
                    if member in _DART_CALL_BLACKLIST:
                        continue
                    ctor_type = match.group("type")
                    _emit_member_called(f"{ctor_type}.{member}")
                    close = _call_close_paren(cleaned, match.end() - 1)
                    if close is not None:
                        _emit_chain_tail(
                            close + 1, _return_type(ctor_type, member)
                        )

                # ``recv.member(...)`` with ``.``, ``?.`` or ``!.``.
                for match in self._MEMBER_CALL_RE.finditer(cleaned):
                    recv = match.group("recv")
                    member = match.group("member")
                    if _overlaps(match.start("member"), match.end("member")):
                        continue
                    handled.append(match.span("member"))
                    if member in _DART_CALL_BLACKLIST:
                        continue
                    call_pos = match.start()
                    if recv == "super":
                        parent = (
                            ancestors.get(owner, {}).get("extends", [])
                            if owner else []
                        )
                        if not parent:
                            # No declared parent: emitting bare ``member`` would
                            # fan out to unrelated classes.
                            continue
                        _emit_member_called(
                            self._qualify_on_type(
                                parent[0], member, symbols, class_names, ancestors
                            )
                        )
                        continue
                    if recv == "this":
                        this_type = ext_on_known or owner
                        if this_type:
                            _emit_member_called(
                                self._qualify_on_type(
                                    this_type, member, symbols, class_names, ancestors
                                )
                            )
                        else:
                            _emit_member_called(member)
                        continue

                    type_name = _receiver_type(recv, call_pos)
                    close = _call_close_paren(cleaned, match.end() - 1)
                    # `xs[0].pay()` / `m['k']!.pay()`: _MEMBER_CALL_RE sees only
                    # `m.member`; recover the element type from the base.
                    if type_name is None:
                        base_sub = re.search(
                            r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)+(?:!|\?)?\s*(?:\?\.|!\.|\.)\s*$",
                            cleaned[:call_pos],
                        )
                        if base_sub:
                            base_type = _receiver_type(base_sub.group(1), base_sub.start())
                            if base_type:
                                type_name = self._container_element_type(
                                    base_type, class_names, imports
                                ) or self._container_values_type(
                                    base_type, class_names, imports
                                )
                        if type_name is None:
                            base_prop = re.search(
                                r"([A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*(first|last|single)\s*(?:\?\.|!\.|\.)\s*$",
                                cleaned[:call_pos],
                            )
                            if base_prop:
                                base_type = _receiver_type(base_prop.group(1), base_prop.start())
                                if base_type:
                                    type_name = self._container_element_type(
                                        base_type, class_names, imports
                                    )
                        if type_name is None:
                            base_vals = re.search(
                                r"([A-Za-z_]\w*)\s*(?:\?\.|!\.|\.)\s*values\s*(?:\?\.|!\.|\.)\s*$",
                                cleaned[:call_pos],
                            )
                            if base_vals:
                                base_type = _receiver_type(base_vals.group(1), base_vals.start())
                                if base_type:
                                    type_name = self._container_values_type(
                                        base_type, class_names, imports
                                    )
                    _emit_member_on_type(type_name, member)
                    if close is not None:
                        _emit_chain_tail(
                            close + 1, _return_type(type_name, member)
                        )

                for match in self._CALL_RE.finditer(cleaned):
                    called = match.group(1)
                    if called in _DART_CALL_BLACKLIST:
                        continue
                    if _overlaps(match.start(1), match.end(1)):
                        continue
                    if owner and called[:1].islower():
                        if ext_on_known:
                            own_sym = f"{owner}.{called}"
                            if any(sid.split("::")[-1] == own_sym for sid in symbols):
                                called = own_sym
                            else:
                                called = self._qualify_on_type(
                                    ext_on_known, called, symbols, class_names, ancestors
                                )
                        else:
                            found, _external = self._find_member_owner(
                                owner, called, symbols, class_names, ancestors
                            )
                            if found:
                                called = f"{found}.{called}"
                    elif not owner and ext_on_known and called[:1].islower():
                        called = self._qualify_on_type(
                            ext_on_known, called, symbols, class_names, ancestors
                        )
                    _emit(caller_id, called)

                for _, name, typ in line_locals:
                    locals_seen[name] = typ

                for open_depth, bindings in pending_active:
                    active_scopes.append((open_depth, bindings))
                brace_depth += depth_cleaned.count("{") - depth_cleaned.count("}")
                while active_scopes and brace_depth < active_scopes[-1][0]:
                    active_scopes.pop()

        return pending

    def _method_return_type(
        self,
        type_name: Optional[str],
        member: str,
        method_returns: Dict[str, str],
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
        ancestors: Dict[str, Dict[str, List[str]]],
        ext_named: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Return declared type of ``Type.member`` with same-file inheritance."""
        if not type_name:
            return None
        direct = method_returns.get(f"{type_name}.{member}")
        if direct:
            return direct
        if type_name in class_names:
            found, _external = self._find_member_owner(
                type_name, member, symbols, class_names, ancestors
            )
            if found:
                direct = method_returns.get(f"{found}.{member}")
                if direct:
                    return direct
        for ext_name, on_type in (ext_named or {}).items():
            if on_type != type_name:
                continue
            direct = method_returns.get(f"{ext_name}.{member}")
            if direct:
                return direct
        return None

    def _collect_future_inners(
        self,
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
        imports: List[str],
    ) -> Dict[str, str]:
        """Map ``Function`` / ``Type.method`` to the inner type of ``Future<T>``."""
        inners: Dict[str, str] = {}
        for symbol_id, symbol in symbols.items():
            if getattr(symbol, "type", None) not in ("function", "method"):
                continue
            canonical = symbol_id.split("::")[-1]
            signature = getattr(symbol, "signature", "") or ""
            head = signature.split("(", 1)[0].strip(" {;")
            match = re.search(r"\bFuture\s*<\s*([A-Za-z_]\w*)\s*>", head)
            if not match:
                continue
            inner = match.group(1)
            if not self._type_known(inner, class_names, imports):
                continue
            inners[canonical] = inner
        return inners

    def _collect_future_inners(
        self,
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
        imports: List[str],
    ) -> Dict[str, str]:
        """Map ``Function`` / ``Type.method`` to the inner type of ``Future<T>``."""
        inners: Dict[str, str] = {}
        for symbol_id, symbol in symbols.items():
            if getattr(symbol, "type", None) not in ("function", "method"):
                continue
            canonical = symbol_id.split("::")[-1]
            signature = getattr(symbol, "signature", "") or ""
            head = signature.split("(", 1)[0].strip(" {;")
            match = re.search(r"\bFuture\s*<\s*([A-Za-z_]\w*)\s*>", head)
            if not match:
                continue
            inner = match.group(1)
            if not self._type_known(inner, class_names, imports):
                continue
            inners[canonical] = inner
        return inners

    def _collect_factories(
        self,
        lines: List[str],
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
    ) -> Dict[str, str]:
        """Map named factory constructors ``Type.name`` to the class they return.

        Dart factories such as ``factory Wallet.make() => Wallet._();`` return
        their enclosing class; the factory symbol itself is named
        ``Wallet.make`` (including one-line class bodies).
        """
        factories: Dict[str, str] = {}
        pattern = re.compile(
            r"\bfactory\s+([A-Z]\w*)\s*\.\s*([A-Za-z_]\w*)\s*\("
        )
        for raw in lines:
            stripped = raw.strip()
            if not stripped or stripped.startswith("//"):
                continue
            for match in pattern.finditer(raw):
                owner, member = match.group(1), match.group(2)
                if owner in class_names:
                    factories[f"{owner}.{member}"] = owner
        return factories

    def _collect_extensions(
        self,
        lines: List[str],
        class_scopes: List[Dict[str, object]],
    ) -> Tuple[Dict[str, str], List[Tuple[int, int, str]]]:
        """Collect named and unnamed ``extension [Name] on Type`` declarations."""
        named: Dict[str, str] = {}
        unnamed: List[Tuple[int, int, str]] = []
        named_re = re.compile(
            r"\bextension\s+([A-Za-z_]\w*)\s+on\s+([A-Za-z_]\w*)"
        )
        bare_re = re.compile(r"\bextension\s+on\s+([A-Za-z_]\w*)")
        for index, raw in enumerate(lines):
            stripped = raw.strip()
            if not stripped or stripped.startswith("//"):
                continue
            if not stripped.startswith("extension"):
                continue
            named_match = named_re.search(stripped)
            if named_match:
                named[named_match.group(1)] = named_match.group(2)
                continue
            bare_match = bare_re.search(stripped)
            if bare_match:
                unnamed.append(
                    (
                        index + 1,
                        self._estimate_block_end(lines, index),
                        bare_match.group(1),
                    )
                )
        return named, unnamed

    @staticmethod
    def _is_collection_type(type_name: str) -> bool:
        raw = type_name.strip()
        if not raw:
            return False
        base = raw.split("<", 1)[0].strip()
        return base in {
            "List", "Set", "Iterable", "Map", "Queue", "Collection",
            "Future", "FutureOr", "Stream",
        }

    def _split_generic_args(self, raw: str) -> Optional[List[str]]:
        """Split ``Map<String, Wallet>`` into ``['String', 'Wallet']``."""
        match = re.match(r"^\s*([A-Za-z_]\w*)\s*<(.+)>\s*$", raw)
        if not match:
            return None
        inner = match.group(2)
        parts: List[str] = []
        depth = 0
        current: List[str] = []
        for char in inner:
            if char == "<":
                depth += 1
            elif char == ">":
                depth -= 1
            if char == "," and depth == 0:
                parts.append("".join(current).strip())
                current = []
                continue
            current.append(char)
        parts.append("".join(current).strip())
        return parts

    def _container_element_type(
        self,
        type_name: str,
        class_names: Set[str],
        imports: List[str],
    ) -> Optional[str]:
        """Element type of ``List<T>`` / ``Iterable<T>`` / ``Set<T>``."""
        if not type_name:
            return None
        base = type_name.split("<", 1)[0].strip().rstrip("?")
        if base not in ("List", "Iterable", "Set"):
            return None
        args = self._split_generic_args(type_name)
        if not args or len(args) != 1:
            return None
        elem = args[0].rstrip("?").strip()
        if not re.match(r"^[A-Z]\w*$", elem):
            return None
        return elem if self._type_known(elem, class_names, imports) else None

    def _container_values_type(
        self,
        type_name: str,
        class_names: Set[str],
        imports: List[str],
    ) -> Optional[str]:
        """Value type of ``Map<K, V>``."""
        if not type_name:
            return None
        base = type_name.split("<", 1)[0].strip().rstrip("?")
        if base != "Map":
            return None
        args = self._split_generic_args(type_name)
        if not args or len(args) != 2:
            return None
        value = args[1].rstrip("?").strip()
        if not re.match(r"^[A-Z]\w*$", value):
            return None
        return value if self._type_known(value, class_names, imports) else None

    def _collect_method_returns(
        self,
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
        imports: List[str],
    ) -> Dict[str, str]:
        """Map same-file ``Type.method`` to its declared class return type."""
        returns: Dict[str, str] = {}
        for symbol_id, symbol in symbols.items():
            if getattr(symbol, "type", None) != "method":
                continue
            canonical = symbol_id.split("::")[-1]
            if "." not in canonical:
                continue
            ret = self._declared_return_type(
                getattr(symbol, "signature", "") or ""
            )
            if not ret:
                continue
            if ret not in class_names and not self._type_known(
                ret, class_names, imports
            ):
                continue
            if canonical in returns and returns[canonical] != ret:
                returns.pop(canonical, None)
                continue
            returns[canonical] = ret
        return returns

    @staticmethod
    def _declared_return_type(signature: str) -> Optional[str]:
        """Extract the leading class-like return type from a Dart signature."""
        text = signature.strip()
        if not text:
            return None
        head = text.split("(", 1)[0].strip(" {;")
        tokens = head.split()
        if len(tokens) < 2:
            return None
        name = tokens[-1]
        if "." in name or not name[:1].isalpha():
            return None
        ret = tokens[-2].rstrip("?")
        if not ret or ret in ("void", "class", "get", "factory", "const"):
            return None
        if "<" in ret or not ret[:1].isupper():
            return None
        if not re.match(r"^[A-Z]\w*$", ret):
            return None
        return ret

    def _collect_class_info(
        self,
        lines: List[str],
        class_scopes: List[Dict[str, object]],
        function_ranges: List[Tuple[str, int, int]],
        symbols: Dict[str, SymbolInfo],
        member_spans: Optional[Dict[str, Tuple[int, int, int]]] = None,
    ) -> Tuple[Set[str], Dict[str, Dict[str, List[str]]], Dict[str, Dict[str, str]]]:
        """Build same-file class metadata: names, ancestors and field types."""
        class_names: Set[str] = set()
        ancestors: Dict[str, Dict[str, List[str]]] = {}
        fields: Dict[str, Dict[str, str]] = {}
        covered: Set[int] = set()
        for _, start_line, end_line in function_ranges:
            for line_no in range(start_line, end_line + 1):
                covered.add(line_no)
        spans_by_line: Dict[int, List[Tuple[int, int]]] = {}
        for line_no, start_col, end_col in (member_spans or {}).values():
            spans_by_line.setdefault(line_no, []).append((start_col, end_col))
        for scope in class_scopes:
            name = str(scope["name"])
            class_names.add(name)
            start_line = int(scope["start_line"])
            end_line = int(scope["end_line"])
            header = str(scope.get("signature") or "")
            if "{" not in header:
                probe = start_line
                while probe < len(lines) and probe < start_line + 4 and "{" not in header:
                    header = f"{header} {lines[probe].strip()}"
                    probe += 1
            extends: List[str] = []
            ext_match = self._EXTENDS_RE.search(header)
            if ext_match:
                extends.append(ext_match.group(1))
            mixins: List[str] = []
            with_match = self._WITH_RE.search(header)
            if with_match:
                for part in with_match.group(1).split(","):
                    mixin_match = re.match(r"\s*([A-Za-z_]\w*)", part)
                    if mixin_match and mixin_match.group(1) not in mixins:
                        mixins.append(mixin_match.group(1))
            ancestors[name] = {"extends": extends, "mixins": mixins}
            field_types: Dict[str, str] = {}
            for idx in range(start_line - 1, min(end_line, len(lines))):
                line_spans = spans_by_line.get(idx + 1)
                if idx + 1 in covered:
                    if not line_spans:
                        continue
                    # A one-line member shares its line with fields: blank
                    # the member spans and inspect the remaining text.
                    chars = list(lines[idx])
                    for start_col, end_col in line_spans:
                        for pos in range(max(0, start_col), min(len(chars), end_col)):
                            chars[pos] = " "
                    segment = "".join(chars)
                else:
                    segment = lines[idx]
                if idx + 1 == start_line and "{" in segment:
                    # One-line class header: fields follow the opening brace
                    # on the declaration line (`class Holder { final Wallet w; }`).
                    segment = segment[segment.find("{") + 1:]
                for part in segment.split(";"):
                    field_match = self._FIELD_RE.match(part.lstrip() + ";")
                    if field_match:
                        field_name = field_match.group(2)
                        if field_name not in field_types:
                            field_types[field_name] = field_match.group(1)
            fields[name] = field_types
        return class_names, ancestors, fields

    def _extract_param_types(self, signature: str) -> Dict[str, str]:
        """Map positional/named parameter names to declared types."""
        params: Dict[str, str] = {}
        if not signature:
            return params
        start = signature.find("(")
        if start == -1:
            return params
        depth = 0
        end = len(signature)
        for pos in range(start, len(signature)):
            char = signature[pos]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = pos
                    break
        text = signature[start + 1:end]
        for match in self._PARAM_RE.finditer(text):
            params.setdefault(match.group(2), match.group(1))
        return params

    def _extract_locals(self, cleaned: str) -> List[Tuple[int, str, str]]:
        """Collect typed local declarations with their character positions."""
        found: List[Tuple[int, str, str]] = []
        for match in self._LOCAL_CTOR_RE.finditer(cleaned):
            declared, name, ctor_type = match.group(1), match.group(2), match.group(3)
            found.append((match.start(), name, declared or ctor_type))
        for match in self._LOCAL_DECL_RE.finditer(cleaned):
            found.append((match.start(), match.group(2), match.group(1)))
        found.sort(key=lambda item: item[0])
        return found

    def _type_known(
        self,
        type_name: str,
        class_names: Set[str],
        imports: List[str],
    ) -> bool:
        """True when the type is declared in this file or plausibly imported."""
        if not type_name:
            return False
        if type_name in class_names:
            return True
        norm = type_name.lower()
        for imp in imports:
            path = str(imp).replace("\\", "/")
            base = path.rsplit("/", 1)[-1]
            if base.endswith(".dart"):
                base = base[:-5]
            stem = re.sub(r"[^a-z0-9]", "", base.lower())
            if not stem:
                continue
            if stem == norm:
                return True
            if len(norm) >= 3 and (stem.startswith(norm) or norm in stem):
                return True
        return False

    def _find_member_owner(
        self,
        start_class: str,
        member: str,
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
        ancestors: Dict[str, Dict[str, List[str]]],
        visited: Optional[Set[str]] = None,
    ) -> Tuple[Optional[str], List[str]]:
        """Search a class and its same-file parents for ``member``.

        Returns ``(defining_class, external_ancestors)`` where external
        ancestors are declared parents not defined in this file, ordered by
        Dart precedence (mixins reverse, then extends).
        """
        visited = visited or set()
        if start_class in visited:
            return None, []
        visited.add(start_class)
        short = f"{start_class}.{member}"
        if short in symbols or any(
            sid.split("::")[-1] == short for sid in symbols
        ):
            return start_class, []
        external: List[str] = []
        info = ancestors.get(start_class, {})
        for mixin in reversed(info.get("mixins", [])):
            if mixin in class_names:
                found, nested = self._find_member_owner(
                    mixin, member, symbols, class_names, ancestors, visited
                )
                if found:
                    return found, []
                external.extend(nested)
            else:
                external.append(mixin)
        for parent in info.get("extends", []):
            if parent in class_names:
                found, nested = self._find_member_owner(
                    parent, member, symbols, class_names, ancestors, visited
                )
                if found:
                    return found, []
                external.extend(nested)
            else:
                external.append(parent)
        return None, external

    def _qualify_on_type(
        self,
        type_name: str,
        member: str,
        symbols: Dict[str, SymbolInfo],
        class_names: Set[str],
        ancestors: Dict[str, Dict[str, List[str]]],
    ) -> str:
        """Qualify ``member`` for a receiver of ``type_name``."""
        if type_name in class_names:
            found, external = self._find_member_owner(
                type_name, member, symbols, class_names, ancestors
            )
            if found:
                return f"{found}.{member}"
            if external:
                return f"{external[0]}.{member}"
        return f"{type_name}.{member}"


    def _extract_class_scopes(self, lines: List[str]) -> List[Dict[str, object]]:
        scopes: List[Dict[str, object]] = []
        for index, raw_line in enumerate(lines):
            match = self._CLASS_RE.match(raw_line.strip())
            if not match:
                continue

            class_name = match.group(1)
            scopes.append(
                {
                    "type": "enum" if re.match(r"^\s*(?:enum)\b", raw_line.strip()) else "class",
                    "name": class_name,
                    "start_line": index + 1,
                    "end_line": self._estimate_block_end(lines, index),
                    "signature": raw_line.strip(),
                }
            )
        return scopes

    def _find_enclosing_class(self, scopes: List[Dict[str, object]], line_number: int) -> Optional[str]:
        enclosing: Optional[Dict[str, object]] = None
        for scope in scopes:
            start_line = int(scope["start_line"])
            end_line = int(scope["end_line"])
            # ``start_line <= line_number`` includes one-line declarations
            # (``class Money { void charge() {} }``) whose members live on
            # the declaration line itself.
            if start_line <= line_number <= end_line:
                if enclosing is None or start_line >= int(enclosing["start_line"]):
                    enclosing = scope
        return str(enclosing["name"]) if enclosing else None

    _INLINE_MEMBER_RE = re.compile(
        r"(?:^|[;{}])\s*(?:static\s+)?(?:[\w<>\?\[\],]+\s+)+"
        r"([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:async\s*\*?\s*)?(?:\{|=>)"
    )

    _ABSTRACT_MEMBER_RE = re.compile(
        r"^\s*(?:static\s+|external\s+)*"
        r"(?:[\w<>\?\[\],]+\s+)+(\w+)\s*\([^;{}]*\)\s*;"
    )

    def _extract_abstract_members(
        self,
        scope: Dict[str, object],
        file_path: str,
        symbols: Dict[str, SymbolInfo],
        methods: List[str],
        lines: List[str],
    ) -> None:
        """Register body-less method declarations (``abstract class Payer
        { void pay(); }``) so calls through the declared type resolve to
        ``Payer.pay``. Only declarations inside this class's line range and
        not already registered as full members qualify."""
        owner = str(scope["name"])
        start_line = int(scope["start_line"])
        end_line = min(int(scope["end_line"]), len(lines))
        for line_no in range(start_line, end_line + 1):
            stripped = lines[line_no - 1].strip()
            if not stripped or stripped.startswith("//") or "=>" in stripped:
                continue
            if line_no == start_line and "{" in stripped:
                # One-line container: inspect only what follows the opening
                # brace (`abstract class Payer { void pay(); }`).
                stripped = stripped.split("{", 1)[1].rstrip().rstrip("}").strip()
            elif "{" in stripped or "}" in stripped:
                continue
            if not stripped:
                continue
            for part in stripped.split(";"):
                part = part.strip()
                match = self._ABSTRACT_MEMBER_RE.match(part + ";")
                if not match:
                    continue
                member = match.group(1)
                if not member or member in ("if", "for", "while", "switch", "return"):
                    continue
                canonical = f"{owner}.{member}"
                symbol_id = self._create_symbol_id(file_path, canonical)
                if symbol_id in symbols:
                    continue
                symbols[symbol_id] = SymbolInfo(
                    type="method",
                    file=file_path,
                    line=line_no,
                    end_line=line_no,
                    signature=part,
                )
                if canonical not in methods:
                    methods.append(canonical)

    def _extract_inline_members(
        self,
        scope: Dict[str, object],
        file_path: str,
        symbols: Dict[str, SymbolInfo],
        methods: List[str],
        function_ranges: List[Tuple[str, int, int]],
        lines: Optional[List[str]] = None,
        member_spans: Optional[Dict[str, Tuple[int, int, int]]] = None,
    ) -> None:
        """Extract methods declared on the same line as their container.

        Handles ``mixin Logging { void log() {} }`` and
        ``class Money { void charge() {} }``: the container and its members
        share ``scope["start_line"] == scope["end_line"]``.
        """
        signature = str(scope.get("signature") or "")
        brace = signature.find("{")
        if brace == -1:
            return
        after = signature[brace + 1:].rstrip()
        if not after or after == "}":
            # Multi-line container: members live on later lines.
            return
        owner = str(scope["name"])
        line_no = int(scope["start_line"])
        raw_line = lines[line_no - 1] if lines and 0 < line_no <= len(lines) else signature
        offset = raw_line.find(signature)
        if offset < 0:
            offset = 0
        for match in self._INLINE_MEMBER_RE.finditer(signature):
            member = match.group(1)
            if not member or member in ("if", "for", "while", "switch", "return", "class", "mixin"):
                continue
            canonical = f"{owner}.{member}"
            symbol_id = self._create_symbol_id(file_path, canonical)
            if symbol_id in symbols:
                continue
            symbols[symbol_id] = SymbolInfo(
                type="method",
                file=file_path,
                line=line_no,
                end_line=line_no,
                signature=match.group(0).strip(),
            )
            if canonical not in methods:
                methods.append(canonical)
            function_ranges.append((symbol_id, line_no, line_no))
            decl_start = match.start() + len(
                re.match(r"[;{}\s]*", match.group(0)).group(0)
            )
            end_pos = self._inline_member_end(signature, match)
            if member_spans is not None:
                member_spans[symbol_id] = (
                    line_no, offset + decl_start, offset + end_pos
                )

    def _inline_member_end(self, text: str, match: "re.Match[str]") -> int:
        """Return the end offset of an inline member's body within ``text``."""
        opener = match.end() - 1
        if text[opener:opener + 1] == "{":
            return self._scan_balanced_brace(text, opener)
        # Arrow body: ends at the first top-level semicolon.
        depth = 0
        index = match.end()
        while index < len(text):
            char = text[index]
            if char in "'\"":
                quote = char
                index += 1
                while index < len(text):
                    if text[index] == "\\":
                        index += 2
                        continue
                    if text[index] == quote:
                        break
                    index += 1
            elif char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
            elif char == ";" and depth <= 0:
                return index + 1
            index += 1
        return len(text)

    @staticmethod
    def _scan_balanced_brace(text: str, open_index: int) -> int:
        """Return the offset just past the ``}`` matching ``text[open_index]``."""
        depth = 0
        index = open_index
        while index < len(text):
            char = text[index]
            if char in "'\"":
                quote = char
                index += 1
                while index < len(text):
                    if text[index] == "\\":
                        index += 2
                        continue
                    if text[index] == quote:
                        break
                    index += 1
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return len(text)

    def _estimate_block_end(self, lines: List[str], start_index: int) -> int:
        """Estimate the end line of a declaration based on braces or arrow bodies."""
        if start_index < 0 or start_index >= len(lines):
            return start_index + 1

        start_line = lines[start_index]
        if "=>" in start_line and "{" not in start_line:
            return start_index + 1

        depth = 0
        seen_open = False
        for index in range(start_index, len(lines)):
            line = self._strip_strings(lines[index])
            open_count = line.count("{")
            close_count = line.count("}")
            if open_count:
                seen_open = True
            depth += open_count
            depth -= close_count
            if seen_open and depth <= 0:
                return index + 1
        return min(len(lines), start_index + 20)

    def _strip_strings(self, line: str) -> str:
        """Remove quoted strings and trailing comments for brace counting."""
        result = re.sub(r'""".*?"""|\'\'\'.*?\'\'\'', "", line)
        result = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", result)
        result = re.sub(r"//.*$", "", result)
        return result

    def _strip_block_comments(self, content: str) -> str:
        """Replace /* ... */ block comments with blanks while preserving line count."""
        def _blank(match: "re.Match[str]") -> str:
            return "\n" * match.group(0).count("\n") or " "
        return re.sub(r"/\*.*?\*/", _blank, content, flags=re.DOTALL)
