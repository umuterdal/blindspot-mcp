"""
Zig parsing strategy using tree-sitter.
"""

import logging
import re
from typing import Dict, List, Tuple, Optional
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo

logger = logging.getLogger(__name__)

import tree_sitter
from tree_sitter_zig import language


class ZigParsingStrategy(ParsingStrategy):
    """Zig parsing strategy using tree-sitter."""

    def __init__(self):
        self.zig_language = tree_sitter.Language(language())

    def get_language_name(self) -> str:
        return "zig"

    def get_supported_extensions(self) -> List[str]:
        return ['.zig', '.zon']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Zig file using tree-sitter."""
        return self._tree_sitter_parse(file_path, content)


    def _tree_sitter_parse(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Zig file using tree-sitter."""
        symbols = {}
        functions = []
        classes = []
        imports = []

        parser = tree_sitter.Parser(self.zig_language)
        # Encode once and share with tree-sitter. All ``start_byte`` /
        # ``end_byte`` offsets emitted by the parser index into this
        # exact UTF-8 buffer; helpers below slice bytes and decode only
        # the span so non-ASCII content cannot shift symbol boundaries.
        content_bytes = content.encode('utf-8')
        tree = parser.parse(content_bytes)

        pending_calls: List[Tuple[str, str]] = []
        import_aliases: Dict[str, str] = {}
        tree = parser.parse(content_bytes)
        field_types = self._collect_zig_struct_field_types(tree.root_node, content_bytes)
        fn_returns = self._collect_zig_function_return_types(tree.root_node, content_bytes)
        self._zig_field_types = field_types
        self._zig_fn_returns = fn_returns
        self._traverse_zig_node(
            tree.root_node, content_bytes, file_path,
            symbols, functions, classes, imports,
            owner=None,
            pending_calls=pending_calls,
            import_aliases=import_aliases,
        )

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports
        )
        if pending_calls:
            file_info.pending_calls = pending_calls

        return symbols, file_info

    def _traverse_zig_node(
        self,
        node,
        content_bytes: bytes,
        file_path: str,
        symbols: Dict,
        functions: List,
        classes: List,
        imports: List,
        owner: Optional[str] = None,
        pending_calls: Optional[List[Tuple[str, str]]] = None,
        import_aliases: Optional[Dict[str, str]] = None,
    ):
        """Traverse Zig AST node and extract symbols."""
        pending = pending_calls if pending_calls is not None else []
        import_aliases = import_aliases if import_aliases is not None else {}
        if node.type == 'function_declaration':
            base_name = self._extract_zig_function_name_from_node(node, content_bytes)
            if base_name:
                func_name = f"{owner}.{base_name}" if owner else base_name
                line_number = self._extract_line_number(content_bytes, node.start_byte)
                symbol_id = self._create_symbol_id(file_path, func_name)
                symbols[symbol_id] = SymbolInfo(
                    type="method" if owner else "function",
                    file=file_path,
                    line=line_number,
                    end_line=node.end_point[0] + 1,
                    signature=self._safe_extract_text(content_bytes, node.start_byte, node.end_byte),
                )
                functions.append(func_name)
                # Collect call sites inside the function body so the deep
                # index can populate cross-file `refs` edges. Receiver types
                # come from `self`, parameters and typed local declarations.
                var_types = self._collect_zig_param_types(node, content_bytes)
                if owner:
                    var_types["self"] = ('named', owner)
                body = self._find_zig_function_body(node)
                if body is not None:
                    self._collect_zig_local_types(body, content_bytes, var_types, owner)
                    calls = self._collect_zig_calls(
                        body, content_bytes, owner=owner, var_types=var_types,
                        import_aliases=import_aliases,
                    )
                else:
                    calls = []
                existing = {key for key in pending}
                for called in calls:
                    key = (symbol_id, called)
                    if key not in existing:
                        existing.add(key)
                        pending.append(key)
            return

        if node.type == 'variable_declaration':
            # Types in Zig are declared as `const Foo = struct { ... };` —
            # the name lives on the variable_declaration, while the
            # struct/enum/union node itself carries no identifier child.
            type_name = self._extract_zig_type_name_from_node(node, content_bytes)
            type_node = self._find_zig_type_child(node)
            if type_name and type_node is not None:
                line_number = self._extract_line_number(content_bytes, node.start_byte)
                symbol_id = self._create_symbol_id(file_path, type_name)
                symbols[symbol_id] = SymbolInfo(
                    type=type_node.type.replace('_declaration', ''),
                    file=file_path,
                    line=line_number,
                    end_line=node.end_point[0] + 1,
                    signature=self._safe_extract_text(content_bytes, node.start_byte, node.end_byte),
                )
                classes.append(type_name)
                # Methods inside the container are qualified `Foo.bar` during
                # this subtree walk so same-named methods on different types
                # do not collide.
                for child in type_node.children:
                    self._traverse_zig_node(
                        child, content_bytes, file_path, symbols, functions, classes, imports,
                        owner=type_name, pending_calls=pending,
                        import_aliases=import_aliases,
                    )
                return
            if type_name:
                # Plain constant (`const x = 1`) — still useful as a symbol.
                symbol_id = self._create_symbol_id(file_path, type_name)
                if symbol_id not in symbols:
                    symbols[symbol_id] = SymbolInfo(
                        type="const",
                        file=file_path,
                        line=self._extract_line_number(content_bytes, node.start_byte),
                        end_line=node.end_point[0] + 1,
                    )
            self._traverse_zig_import(node, content_bytes, imports)
            self._record_zig_import_alias(node, content_bytes, import_aliases)

        elif node.type in ['struct_declaration', 'union_declaration', 'enum_declaration']:
            type_name = self._extract_zig_type_name_from_node(node, content_bytes)
            if type_name:
                line_number = self._extract_line_number(content_bytes, node.start_byte)
                symbol_id = self._create_symbol_id(file_path, type_name)
                symbols[symbol_id] = SymbolInfo(
                    type=node.type.replace('_declaration', ''),
                    file=file_path,
                    line=line_number,
                    end_line=node.end_point[0] + 1
                )
                classes.append(type_name)

        # Recurse through children
        for child in node.children:
            self._traverse_zig_node(
                child, content_bytes, file_path, symbols, functions, classes, imports,
                owner=owner, pending_calls=pending, import_aliases=import_aliases,
            )

    def _collect_zig_calls(
        self,
        node,
        content_bytes: bytes,
        owner: Optional[str] = None,
        var_types: Optional[Dict[str, tuple]] = None,
        import_aliases: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Return call target names inside a node, typed where possible."""
        names: List[str] = []
        seen = set()
        var_types = dict(var_types or {})

        def walk(current) -> None:
            if current.type == 'variable_declaration':
                self._record_zig_variable_type(current, content_bytes, var_types, owner)
                for child in current.children:
                    walk(child)
                return
            if current.type in ('if_statement', 'while_statement', 'for_statement'):
                before = dict(var_types)
                if current.type == 'for_statement':
                    self._record_zig_for_types(current, content_bytes, var_types, owner)
                else:
                    self._record_zig_capture_types(current, content_bytes, var_types, owner)
                for child in current.children:
                    walk(child)
                # Capture bindings are scoped to this statement's payload.
                var_types.clear()
                var_types.update(before)
                return
            if current.type == 'call_expression':
                raw_call = self._safe_extract_text(content_bytes, current.start_byte, current.end_byte) or ''
                parsed_call = self._parse_zig_type_text(raw_call) if raw_call.strip() else None
                if parsed_call is None or parsed_call[0] != 'arraylist':
                    function_node = current.child_by_field_name('function')
                    if function_node is not None:
                        called = self._zig_callee_name(
                            function_node, content_bytes, owner, var_types, import_aliases
                        )
                        if called and called not in seen:
                            seen.add(called)
                            names.append(called)
            for child in current.children:
                walk(child)

        walk(node)
        return names

    @staticmethod
    def _zig_is_resolvable(desc) -> bool:
        """True when ``desc`` reaches a concrete named container."""
        if desc is None:
            return False
        kind = desc[0]
        if kind == 'named':
            return True
        if kind in ('pointer', 'optional', 'errunion'):
            return ZigParsingStrategy._zig_is_resolvable(desc[1])
        if kind in ('seq', 'arraylist'):
            return ZigParsingStrategy._zig_is_resolvable(desc[1])
        return False

    def _zig_payload_identifiers(self, payload_node):
        """Return the identifier nodes of a capture payload."""
        if payload_node is None or payload_node.type != 'payload':
            return []
        return [child for child in payload_node.children if child.type == 'identifier']

    def _zig_find_payload(self, node):
        for child in node.children:
            if child.type == 'payload':
                return child
        return None

    def _zig_record_capture(self, payload_node, desc, content_bytes, var_types) -> None:
        if desc is None:
            return
        idents = self._zig_payload_identifiers(payload_node)
        if not idents:
            return
        name = (
            self._safe_extract_text(content_bytes, idents[0].start_byte, idents[0].end_byte) or ''
        ).strip()
        if not name or name == '_':
            return
        if self._zig_is_resolvable(desc):
            var_types[name] = desc

    def _record_zig_capture_types(
        self,
        node,
        content_bytes: bytes,
        var_types: Dict[str, tuple],
        owner: Optional[str] = None,
    ) -> None:
        """Bind ``if (opt) |x|`` / ``while (opt) |x|`` capture payloads."""
        payload = self._zig_find_payload(node)
        if payload is None:
            return
        cond = node.child_by_field_name('condition')
        if cond is None:
            named = list(node.named_children)
            if named and named[0].type != 'payload':
                cond = named[0]
        cond_desc = self._zig_expr_type(cond, content_bytes, owner, var_types)
        if cond_desc is None:
            return
        if cond_desc[0] in ('optional', 'errunion'):
            captured = cond_desc[1]
        else:
            return
        self._zig_record_capture(payload, captured, content_bytes, var_types)

    def _record_zig_for_types(
        self,
        node,
        content_bytes: bytes,
        var_types: Dict[str, tuple],
        owner: Optional[str] = None,
    ) -> None:
        """Bind ``for (xs) |w|`` / ``for (xs) |*w|`` capture payloads."""
        payload = self._zig_find_payload(node)
        if payload is None:
            return
        iterable = None
        for child in node.named_children:
            if child.type in ('payload', 'block_expression', 'block'):
                break
            if child.type == 'range_expression':
                continue
            iterable = child
            break
        if iterable is None:
            return
        desc = self._zig_expr_type(iterable, content_bytes, owner, var_types)
        if desc is None:
            return
        if desc[0] == 'pointer' and desc[1] is not None and desc[1][0] in ('seq', 'arraylist'):
            desc = desc[1]
        if desc[0] not in ('seq', 'arraylist'):
            return
        element = desc[1]
        if element is None:
            return
        self._zig_record_capture(payload, element, content_bytes, var_types)

    _ZIG_BUILTIN_TYPES = frozenset({
        'anytype', 'void', 'type', 'noreturn', 'anyopaque', 'c_void',
        'bool', 'usize', 'isize',
        'u1', 'u2', 'u3', 'u4', 'u5', 'u6', 'u7', 'u8',
        'u16', 'u32', 'u64', 'u128', 'u256',
        'i1', 'i2', 'i3', 'i4', 'i5', 'i6', 'i7', 'i8',
        'i16', 'i32', 'i64', 'i128', 'i256',
        'f16', 'f32', 'f64', 'f80', 'f128', 'comptime_int', 'comptime_float',
    })

    @staticmethod
    def _zig_strip_type_quals(text: str) -> str:
        changed = True
        while changed and text:
            changed = False
            for kw in ('const', 'volatile', 'allowzero'):
                if text.startswith(kw + ' '):
                    text = text[len(kw):].strip()
                    changed = True
            if text.startswith('align('):
                depth = 0
                end = -1
                for idx, ch in enumerate(text):
                    if ch == '(':
                        depth += 1
                    elif ch == ')':
                        depth -= 1
                        if depth == 0:
                            end = idx
                            break
                if end != -1:
                    text = text[end + 1:].strip()
                    changed = True
        return text

    @staticmethod
    def _zig_split_top_level_args(text: str) -> List[str]:
        args: List[str] = []
        depth = 0
        current: List[str] = []
        for ch in text:
            if ch in '([{':
                depth += 1
            elif ch in ')]}':
                depth -= 1
            if ch == ',' and depth == 0:
                args.append(''.join(current).strip())
                current = []
            else:
                current.append(ch)
        tail = ''.join(current).strip()
        if tail or args:
            args.append(tail)
        return args

    def _zig_named_type(self, name: str):
        if not name or name in self._ZIG_BUILTIN_TYPES:
            return None
        if not re.match(r'^[A-Za-z_]\w*$', name):
            return None
        return ('named', name)

    def _parse_zig_type_text(self, raw: Optional[str]):
        """Parse a Zig type expression into a small descriptor tree.

        Descriptor shapes: ``('named', Name)``, ``('pointer', inner)``,
        ``('optional', inner)``, ``('errunion', inner)``,
        ``('seq', element)`` (slices, arrays, many-pointers) and
        ``('arraylist', element)``. Unknown shapes return ``None``.
        """
        if not raw:
            return None
        text = ' '.join(raw.split())
        if not text:
            return None
        qual = self._zig_strip_type_quals(text)
        if qual != text:
            return self._parse_zig_type_text(qual)
        if text.startswith('?'):
            return ('optional', self._parse_zig_type_text(text[1:].strip()))
        if text.startswith('!'):
            return ('errunion', self._parse_zig_type_text(text[1:].strip()))
        m = re.match(r'^[A-Za-z_]\w*\s*!\s*(.+)$', text)
        if m:
            return ('errunion', self._parse_zig_type_text(m.group(1)))
        if text.startswith('[*]'):
            return ('seq', self._parse_zig_type_text(text[3:].strip()))
        if text.startswith('*'):
            return ('pointer', self._parse_zig_type_text(text[1:].strip()))
        if text.startswith('[]'):
            return ('seq', self._parse_zig_type_text(text[2:].strip()))
        if text.startswith('['):
            end = text.find(']')
            if end == -1:
                return None
            return ('seq', self._parse_zig_type_text(text[end + 1:].strip()))
        m = re.match(
            r'^(?:[A-Za-z_]\w*\.)?(ArrayList|ArrayListUnmanaged)\s*\(', text
        )
        if m and text.endswith(')'):
            inner = text[m.end():-1]
            depth = 0
            balanced = True
            for ch in inner:
                if ch in '([{':
                    depth += 1
                elif ch in ')]}':
                    depth -= 1
                    if depth < 0:
                        balanced = False
                        break
            if balanced and depth == 0:
                args = self._zig_split_top_level_args(inner)
                if not args or not args[0]:
                    return ('arraylist', None)
                return ('arraylist', self._parse_zig_type_text(args[0]))
        if '.' in text:
            last = text.rsplit('.', 1)[-1].strip()
            return self._zig_named_type(last)
        return self._zig_named_type(text)

    @staticmethod
    def _zig_unwrap_optional(desc):
        while desc is not None and desc[0] == 'optional':
            desc = desc[1]
        return desc

    @staticmethod
    def _zig_element_type(desc):
        while (
            desc is not None
            and desc[0] == 'pointer'
            and desc[1] is not None
            and desc[1][0] in ('seq', 'arraylist')
        ):
            desc = desc[1]
        if desc is not None and desc[0] in ('seq', 'arraylist'):
            return desc[1]
        return None

    @staticmethod
    def _zig_receiver_type_name(desc):
        while desc is not None and desc[0] in ('pointer', 'errunion'):
            desc = desc[1]
        if desc is not None and desc[0] == 'named':
            return desc[1]
        return None

    @staticmethod
    def _zig_base_named(desc):
        while desc is not None and desc[0] in ('pointer', 'errunion'):
            desc = desc[1]
        if desc is not None and desc[0] == 'named':
            return desc[1]
        return None

    def _zig_expr_type(
        self,
        node,
        content_bytes: bytes,
        owner: Optional[str],
        var_types: Dict[str, tuple],
    ):
        """Infer the type descriptor of a Zig expression node."""
        if node is None:
            return None
        ntype = node.type
        if ntype == 'identifier':
            name = (self._safe_extract_text(content_bytes, node.start_byte, node.end_byte) or '').strip()
            return var_types.get(name) if name else None
        if ntype == 'field_expression':
            return self._zig_resolve_field_chain_type(node, content_bytes, owner, var_types)
        if ntype == 'index_expression':
            named = list(node.named_children)
            if not named:
                return None
            base = self._zig_expr_type(named[0], content_bytes, owner, var_types)
            if base is None:
                return None
            is_slice = len(named) > 1 and named[1].type == 'range_expression'
            if is_slice:
                if base[0] in ('seq', 'arraylist'):
                    return base
                if base[0] == 'pointer' and base[1] is not None and base[1][0] == 'seq':
                    return base[1]
                return None
            return self._zig_element_type(base)
        if ntype == 'null_coercion_expression':
            named = list(node.named_children)
            if not named:
                return None
            inner = self._zig_expr_type(named[0], content_bytes, owner, var_types)
            return self._zig_unwrap_optional(inner)
        if ntype == 'unary_expression':
            named = list(node.named_children)
            if not named:
                return None
            inner = self._zig_expr_type(named[0], content_bytes, owner, var_types)
            raw = (self._safe_extract_text(content_bytes, node.start_byte, node.end_byte) or '').strip()
            if raw.startswith('&'):
                return ('pointer', inner) if inner is not None else None
            if raw.startswith('*'):
                while inner is not None and inner[0] in ('pointer', 'errunion'):
                    inner = inner[1]
                return inner
            return None
        if ntype == 'try_expression':
            named = list(node.named_children)
            if not named:
                return None
            inner = self._zig_expr_type(named[0], content_bytes, owner, var_types)
            if inner is not None and inner[0] == 'errunion':
                return inner[1]
            return inner
        if ntype in ('binary_expression', 'catch_expression'):
            named = list(node.named_children)
            if not named:
                return None
            if ntype == 'binary_expression':
                raw = self._safe_extract_text(content_bytes, node.start_byte, node.end_byte) or ''
                if 'orelse' not in raw and 'catch' not in raw:
                    return None
            left = self._zig_expr_type(named[0], content_bytes, owner, var_types)
            if left is None:
                return None
            if left[0] in ('optional', 'errunion'):
                return left[1]
            return left
        if ntype == 'call_expression':
            raw = (self._safe_extract_text(content_bytes, node.start_byte, node.end_byte) or '').strip()
            generic = self._parse_zig_type_text(raw)
            if generic is not None and generic[0] == 'arraylist':
                return generic
            fn = node.child_by_field_name('function')
            if fn is None:
                return None
            if fn.type == 'identifier':
                callee = (self._safe_extract_text(content_bytes, fn.start_byte, fn.end_byte) or '').strip()
                if not callee:
                    return None
                fn_returns = getattr(self, '_zig_fn_returns', None) or {}
                if callee in fn_returns:
                    return fn_returns[callee]
                if callee[:1].isupper():
                    return ('named', callee)
                return None
            if fn.type == 'field_expression':
                member_node = fn.child_by_field_name('member')
                if member_node is None:
                    return None
                member = (
                    self._safe_extract_text(content_bytes, member_node.start_byte, member_node.end_byte) or ''
                ).strip()
                value_node = None
                for child in fn.named_children:
                    if child is not member_node:
                        value_node = child
                        break
                if value_node is None:
                    return None
                value_desc = self._zig_expr_type(value_node, content_bytes, owner, var_types)
                if member == 'items' and value_desc is not None and value_desc[0] == 'arraylist':
                    return ('seq', value_desc[1])
                if (
                    member in ('init', 'initCapacity', 'initBuffer')
                    and value_desc is not None
                    and value_desc[0] == 'arraylist'
                ):
                    return value_desc
            return None
        if ntype == 'struct_initializer':
            named = list(node.named_children)
            if not named:
                return None
            first = named[0]
            if first.type == 'identifier':
                return self._zig_named_type(
                    (self._safe_extract_text(content_bytes, first.start_byte, first.end_byte) or '').strip()
                )
            if first.type == 'field_expression':
                member_node = first.child_by_field_name('member')
                if member_node is not None:
                    member = self._safe_extract_text(
                        content_bytes, member_node.start_byte, member_node.end_byte
                    )
                    return self._zig_named_type((member or '').strip())
                return None
            if first.type in ('array_type', 'slice_type'):
                raw = self._safe_extract_text(content_bytes, first.start_byte, first.end_byte)
                return self._parse_zig_type_text(raw)
            if first.type == 'call_expression':
                return self._zig_expr_type(first, content_bytes, owner, var_types)
            return None
        if ntype == 'null':
            return None
        return None

    def _zig_callee_name(
        self,
        function_node,
        content_bytes: bytes,
        owner: Optional[str] = None,
        var_types: Optional[Dict[str, tuple]] = None,
        import_aliases: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        var_types = var_types or {}
        import_aliases = import_aliases or {}
        ftype = function_node.type
        if ftype == 'identifier':
            return self._safe_extract_text(content_bytes, function_node.start_byte, function_node.end_byte) or None
        if ftype == 'field_expression':
            member_node = function_node.child_by_field_name('member')
            if member_node is None:
                return None
            member = self._safe_extract_text(content_bytes, member_node.start_byte, member_node.end_byte)
            if not member:
                return None
            value_node = None
            for child in function_node.named_children:
                if child is not member_node:
                    value_node = child
                    break
            if value_node is None:
                return None
            if value_node.type == 'identifier':
                receiver = (
                    self._safe_extract_text(content_bytes, value_node.start_byte, value_node.end_byte) or ''
                ).strip()
                if receiver == 'self' and owner:
                    return f"{owner}.{member}"
                if receiver in var_types:
                    recv_type = self._zig_receiver_type_name(var_types[receiver])
                    return f"{recv_type}.{member}" if recv_type else None
                if receiver and receiver[0].isupper():
                    return f"{receiver}.{member}"
                if receiver in import_aliases:
                    # Imported module call: resolve against the module's top-level
                    # function name.
                    return member
                # Unknown receiver: skip rather than emitting a bare member name
                # that would match every container defining it.
                return None
            desc = self._zig_expr_type(value_node, content_bytes, owner, var_types)
            recv_type = self._zig_receiver_type_name(desc)
            if recv_type:
                return f"{recv_type}.{member}"
            return None
        if ftype == 'builtin_function':
            return None
        return None

    def _strip_zig_type(self, node, content_bytes: bytes) -> Optional[str]:
        """Return the base container name written by a type node."""
        if node is None:
            return None
        raw = self._safe_extract_text(content_bytes, node.start_byte, node.end_byte) or ''
        desc = self._parse_zig_type_text(raw)
        return self._zig_base_named(desc)

    def _zig_type_node_desc(self, node, content_bytes: bytes):
        if node is None:
            return None
        raw = self._safe_extract_text(content_bytes, node.start_byte, node.end_byte)
        return self._parse_zig_type_text(raw)

    def _collect_zig_param_types(self, node, content_bytes: bytes) -> Dict[str, tuple]:
        result: Dict[str, tuple] = {}
        for child in node.children:
            if child.type != 'parameters':
                continue
            for param in child.named_children:
                if param.type != 'parameter':
                    continue
                name_node = None
                type_node = None
                children = list(param.named_children)
                for idx, sub in enumerate(children):
                    if sub.type == 'identifier' and name_node is None:
                        name_node = sub
                    elif idx > 0:
                        type_node = sub
                if name_node is None or type_node is None:
                    continue
                name = self._safe_extract_text(content_bytes, name_node.start_byte, name_node.end_byte)
                desc = self._zig_type_node_desc(type_node, content_bytes)
                if name and desc and name != 'self':
                    result[name] = desc
        return result

    def _find_zig_function_body(self, node):
        for child in node.children:
            if child.type == 'block':
                return child
        return None

    def _zig_resolve_field_chain_type(
        self,
        node,
        content_bytes: bytes,
        owner: Optional[str],
        var_types: Dict[str, tuple],
    ):
        """Resolve ``self.wallet`` / ``a.b.c`` to its declared field descriptor."""
        parts: List[str] = []
        current = node
        while current is not None and current.type == 'field_expression':
            member_node = current.child_by_field_name('member')
            if member_node is None:
                return None
            parts.append(
                self._safe_extract_text(content_bytes, member_node.start_byte, member_node.end_byte).strip()
            )
            value_node = None
            for child in current.named_children:
                if child is not member_node:
                    value_node = child
                    break
            current = value_node
        if current is None:
            return None
        base = (self._safe_extract_text(content_bytes, current.start_byte, current.end_byte) or '').strip()
        if not base:
            return None
        if base == 'self':
            current_desc = ('named', owner) if owner else None
        elif base in var_types:
            current_desc = var_types[base]
        elif base[:1].isupper():
            current_desc = ('named', base)
        else:
            current_desc = None
        if current_desc is None:
            return None
        field_types = getattr(self, '_zig_field_types', None) or {}
        for field in reversed(parts):
            while current_desc is not None and current_desc[0] == 'pointer':
                current_desc = current_desc[1]
            if current_desc is None:
                return None
            if current_desc[0] == 'arraylist' and field == 'items':
                current_desc = ('seq', current_desc[1])
                continue
            base_name = current_desc[1] if current_desc[0] == 'named' else None
            if not base_name:
                return None
            current_desc = (field_types.get(base_name) or {}).get(field)
            if current_desc is None:
                return None
        return current_desc

    def _collect_zig_struct_field_types(self, root, content_bytes: bytes) -> Dict[str, Dict[str, tuple]]:
        """Map ``ContainerName -> {field_name: field_type_descriptor}``."""
        result: Dict[str, Dict[str, tuple]] = {}
        for node in self._zig_descendants(root):
            if node.type != 'variable_declaration':
                continue
            name = self._extract_zig_type_name_from_node(node, content_bytes)
            type_node = self._find_zig_type_child(node)
            if not name or type_node is None:
                continue
            fields: Dict[str, tuple] = {}
            for child in type_node.named_children:
                if child.type != 'container_field':
                    continue
                name_node = child.child_by_field_name('name')
                type_child = child.child_by_field_name('type')
                fname = (
                    self._safe_extract_text(content_bytes, name_node.start_byte, name_node.end_byte).strip()
                    if name_node is not None else None
                )
                ftype = self._zig_type_node_desc(type_child, content_bytes)
                if fname and ftype:
                    fields[fname] = ftype
            if fields:
                result[name] = fields
        return result

    def _collect_zig_function_return_types(self, root, content_bytes: bytes) -> Dict[str, tuple]:
        """Map top-level function name -> declared return type descriptor."""
        result: Dict[str, tuple] = {}
        for node in root.children:
            if node.type != 'function_declaration':
                continue
            name = self._extract_zig_function_name_from_node(node, content_bytes)
            if not name:
                continue
            ret_type = None
            for child in node.named_children:
                if child.type in ('parameters', 'block'):
                    continue
                if child.type == 'identifier' and name == self._safe_extract_text(
                    content_bytes, child.start_byte, child.end_byte
                ):
                    continue
                ret_type = self._zig_type_node_desc(child, content_bytes)
                break
            if ret_type:
                result[name] = ret_type
        return result

    @staticmethod
    def _zig_descendants(node):
        stack = [node]
        while stack:
            current = stack.pop()
            yield current
            stack.extend(reversed(current.children))

    def _record_zig_variable_type(
        self,
        node,
        content_bytes: bytes,
        var_types: Dict[str, tuple],
        owner: Optional[str] = None,
    ) -> None:
        name = None
        type_node = node.child_by_field_name('type')
        value_node = node.child_by_field_name('value')
        for child in node.named_children:
            if child.type == 'identifier' and name is None:
                name = self._safe_extract_text(content_bytes, child.start_byte, child.end_byte)
                break
        if value_node is None and name is not None:
            # tree-sitter-zig leaves the initializer expression unfielded:
            # it is the named child after the identifier (past ``=``).
            named = list(node.named_children)
            for idx, child in enumerate(named):
                if child.type == 'identifier' and idx + 1 < len(named):
                    value_node = named[idx + 1]
                    break
        if not name or name == '_':
            return
        if type_node is not None:
            desc = self._zig_type_node_desc(type_node, content_bytes)
            if desc is not None:
                var_types[name] = desc
                return
        if value_node is not None:
            desc = self._zig_expr_type(value_node, content_bytes, owner, var_types)
            if desc is not None:
                var_types[name] = desc

    def _collect_zig_local_types(
        self,
        body_node,
        content_bytes: bytes,
        var_types: Dict[str, tuple],
        owner: Optional[str] = None,
    ) -> None:
        def walk(current) -> None:
            if current.type == 'variable_declaration':
                self._record_zig_variable_type(current, content_bytes, var_types, owner)
            for child in current.children:
                walk(child)
        walk(body_node)

    @staticmethod
    def _find_zig_type_child(node):
        for child in node.children:
            if child.type in ('struct_declaration', 'union_declaration', 'enum_declaration'):
                return child
        return None

    def _record_zig_import_alias(
        self, node, content_bytes: bytes, import_aliases: Dict[str, str]
    ) -> None:
        raw = self._safe_extract_text(content_bytes, node.start_byte, node.end_byte) or ''
        if '@import' not in raw:
            return
        name = None
        for child in node.named_children:
            if child.type == 'identifier':
                name = self._safe_extract_text(content_bytes, child.start_byte, child.end_byte)
                break
        if name:
            import_aliases[name] = name

    @staticmethod
    def _traverse_zig_import(node, content_bytes: bytes, imports: List) -> None:
        """Collect `@import("...")` string arguments into imports."""
        text = content_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='replace')
        import re
        for match in re.finditer(r'@import\s*\(\s*"([^"]+)"\s*\)', text):
            value = match.group(1)
            if value and value not in imports:
                imports.append(value)

    def _extract_zig_function_name_from_node(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract function name from tree-sitter node."""
        for child in node.children:
            if child.type == 'identifier':
                return self._safe_extract_text(content_bytes, child.start_byte, child.end_byte)
        return None

    def _extract_zig_type_name_from_node(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract type name from tree-sitter node."""
        for child in node.children:
            if child.type == 'identifier':
                return self._safe_extract_text(content_bytes, child.start_byte, child.end_byte)
        return None

