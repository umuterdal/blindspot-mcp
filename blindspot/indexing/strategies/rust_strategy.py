"""
Rust parsing strategy using tree-sitter.

Extracts structs/enums/traits, top-level functions and impl methods, plus
call edges for ``Type::method(...)``, ``value.method(...)`` and free function
calls so the deep index can populate cross-file refs.
"""

import logging
import re
from typing import Dict, List, Optional, Set, Tuple

import tree_sitter
from tree_sitter_rust import language

from .base_strategy import ParsingStrategy
from ..models import FileInfo, SymbolInfo

logger = logging.getLogger(__name__)


_RUST_KEYWORD_CALLS = frozenset({
    "if", "for", "while", "match", "loop", "return", "Some", "None",
    "Ok", "Err", "Box", "Vec", "String", "format", "println", "eprintln",
    "write", "writeln", "assert", "assert_eq", "assert_ne", "todo",
    "unreachable", "panic", "debug_assert", "drop",
})

# Calls inside macro token trees (assert_eq!(pay(x), 1), vec![helper()]).
_MACRO_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_:]*)\s*\(")

# Generic container / wrapper types whose cleaned name is not a concrete
# receiver type (``Option<Wallet>`` must not be treated as ``Wallet``).
_RUST_GENERIC_CONTAINERS = frozenset({
    "Option", "Result", "Vec", "VecDeque", "Box", "Rc", "Arc",
    "HashMap", "HashSet", "BTreeMap", "BTreeSet", "String",
})

# Sequence containers whose ``.iter()`` / ``.iter_mut()`` / ``.into_iter()``
# are stdlib iterator constructors (never in-repo methods).
_RUST_SEQUENCE_CONTAINERS = frozenset({"Vec", "VecDeque"})
_RUST_SEQUENCE_ITER_METHODS = frozenset({"iter", "iter_mut", "into_iter"})
# Result/Option unwrap methods that yield the inner Ok/Some type.
_RUST_UNWRAP_METHODS = frozenset({"unwrap", "expect", "unwrap_or", "unwrap_or_else"})
# Methods whose closure receives the collection/iterator element (``map``,
# ``filter``, ``for_each`` ...) and adapters that keep the element type.
_RUST_STDLIB_CONTAINERS = frozenset({
    "Option", "Some", "Result", "Vec", "VecDeque", "HashMap", "BTreeMap",
    "HashSet", "BTreeSet", "[]",
})
_RUST_STDLIB_ACCESSOR_METHODS = frozenset({
    "first", "last", "get", "get_mut", "pop", "iter", "iter_mut",
    "into_iter", "as_ref", "as_mut", "ok", "err", "values", "values_mut",
    "keys", "into_values", "into_keys", "remove",
})
_RUST_ITER_ADAPTER_METHODS = frozenset({
    "map", "filter", "filter_map", "flat_map", "take", "skip", "take_while",
    "skip_while", "inspect", "rev", "peekable", "fuse", "cloned", "copied",
    "step_by", "enumerate", "for_each", "try_for_each", "all", "any", "find",
    "find_map", "position", "fold", "and_then", "count", "collect", "sum",
    "product", "min", "max", "last", "nth", "next", "zip", "chain",
})


class RustParsingStrategy(ParsingStrategy):
    """Rust-specific parsing strategy backed by tree-sitter."""

    def __init__(self):
        self.rust_language = tree_sitter.Language(language())

    def get_language_name(self) -> str:
        return "rust"

    def get_supported_extensions(self) -> List[str]:
        return [".rs"]

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        imports: List[str] = []

        content_bytes = content.encode("utf-8")
        parser = tree_sitter.Parser(self.rust_language)

        pending_calls: List[Tuple[str, str]] = []
        pending_call_set: Set[Tuple[str, str]] = set()

        context = _Context(
            content_bytes=content_bytes,
            file_path=file_path,
            symbols=symbols,
            functions=functions,
            classes=classes,
            imports=imports,
            pending_calls=pending_calls,
            pending_call_set=pending_call_set,
        )

        try:
            tree = parser.parse(content_bytes)
            self._collect_rust_type_names(tree.root_node, context)
            self._traverse(tree.root_node, context, impl_stack=[])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Error parsing Rust file %s: %s", file_path, exc)

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports,
        )
        if pending_calls:
            file_info.pending_calls = pending_calls
        return symbols, file_info

    # ── Traversal ─────────────────────────────────────────────────

    def _traverse(
        self,
        node,
        ctx: "_Context",
        impl_stack: List[str],
        generic_params: Optional[Set[str]] = None,
        generic_bounds: Optional[Dict[str, str]] = None,
    ) -> None:
        node_type = node.type

        if node_type in ("struct_item", "enum_item", "trait_item", "type_item"):
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            if name and ctx.symbol_id(name) not in ctx.symbols:
                ctx.symbols[ctx.symbol_id(name)] = SymbolInfo(
                    type="class",
                    file=ctx.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._first_line(node, ctx.content_bytes),
                )
                ctx.classes.append(name)
                ctx.symbol_lookup[name] = ctx.symbol_id(name)
            if node_type == "struct_item" and name:
                body = node.child_by_field_name("body")
                if body is not None:
                    self._collect_rust_struct_fields(body, ctx, name)
            # Trait methods can be defaulted; traverse their body too.
            # Qualify them with the trait name so impl types can resolve
            # defaulted trait methods (``Money`` implementing ``Ext`` ->
            # ``Ext.extra``).
            body = node.child_by_field_name("body")
            if body is not None and node_type == "trait_item":
                trait_params, trait_bounds = self._collect_rust_generic_bounds(node, ctx)
                merged_params = set(generic_params or ()) | trait_params
                merged_bounds = {**(generic_bounds or {}), **trait_bounds}
                self._traverse(
                    body, ctx, impl_stack + ([name] if name else []),
                    merged_params, merged_bounds,
                )
            else:
                self._traverse_children(
                    node, ctx, impl_stack, generic_params, generic_bounds
                )
            return

        if node_type == "impl_item":
            impl_type = self._node_text(node.child_by_field_name("type"), ctx.content_bytes)
            if impl_type:
                # `Repository<T>` / `Service<'a>` / `crate::store::Repo<T>`:
                # the stored short_name must be a valid identifier path so the
                # index summary does not reject it (generics/lifetimes contain
                # characters `_VALID_SYMBOL_NAME` forbids).
                impl_type = re.sub(r"<[^>]*>", "", impl_type).strip()
                if "::" in impl_type:
                    impl_type = impl_type.rsplit("::", 1)[-1].strip()
            trait_node = node.child_by_field_name("trait")
            if impl_type and trait_node is not None:
                trait_name = ctx.text(trait_node).strip()
                trait_name = re.sub(r"<[^>]*>", "", trait_name).strip()
                if "::" in trait_name:
                    trait_name = trait_name.rsplit("::", 1)[-1].strip()
                if trait_name:
                    ctx.impl_traits.setdefault(impl_type, []).append(trait_name)
            body = node.child_by_field_name("body")
            if body is not None:
                impl_params, impl_bounds = self._collect_rust_generic_bounds(node, ctx)
                merged_params = set(generic_params or ()) | impl_params
                merged_bounds = {**(generic_bounds or {}), **impl_bounds}
                self._traverse(
                    body, ctx, impl_stack + ([impl_type] if impl_type else []),
                    merged_params, merged_bounds,
                )
            return

        if node_type in ("function_item", "function_signature_item"):
            owner = impl_stack[-1] if impl_stack else None
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            if name:
                full_name = f"{owner}.{name}" if owner else name
                symbol_id = ctx.symbol_id(full_name)
                ctx.symbols[symbol_id] = SymbolInfo(
                    type="method" if owner else "function",
                    file=ctx.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._first_line(node, ctx.content_bytes),
                )
                ctx.functions.append(full_name)
                ctx.symbol_lookup[full_name] = symbol_id
                if "." not in full_name:
                    ctx.symbol_lookup.setdefault(name, symbol_id)

                ctx.fn_return_sources.setdefault(name, set()).add(full_name)
                return_type = node.child_by_field_name("return_type")
                if return_type is not None:
                    raw_ret = ctx.text(return_type).strip()
                    normalized_raw = raw_ret
                    if raw_ret in ("Self", "&Self", "&mut Self"):
                        ret_name = owner or ""
                        if owner:
                            if raw_ret == "&Self":
                                normalized_raw = f"&{owner}"
                            elif raw_ret == "&mut Self":
                                normalized_raw = f"&mut {owner}"
                            else:
                                normalized_raw = owner
                        else:
                            normalized_raw = ""
                    else:
                        ret_name = self._clean_type_name(raw_ret)
                    if full_name and ret_name:
                        ctx.fn_return_types[full_name] = ret_name
                        ctx.fn_return_types.setdefault(name, ret_name)
                        if normalized_raw:
                            ctx.raw_fn_return_types[full_name] = normalized_raw
                            ctx.raw_fn_return_types.setdefault(name, normalized_raw)
                body = node.child_by_field_name("body")
                if body is not None:
                    fn_params, fn_bounds = self._collect_rust_generic_bounds(node, ctx)
                    all_params = set(generic_params or ()) | fn_params
                    all_bounds = {**(generic_bounds or {}), **fn_bounds}
                    param_types = self._collect_rust_param_types(node, ctx)
                    raw_param_types = self._collect_rust_param_raw_types(node, ctx)
                    param_types, raw_param_types = self._resolve_generic_param_types(
                        param_types, raw_param_types, all_params, all_bounds, ctx
                    )
                    if owner:
                        param_types.setdefault("self", owner)
                    self._collect_calls(
                        body,
                        ctx,
                        caller=symbol_id,
                        var_types=param_types,
                        owner=owner,
                        raw_types=raw_param_types,
                    )
                return

        if node_type == "use_declaration":
            text = ctx.text(node).strip()
            if text.startswith("use "):
                path = text[4:].rstrip(";").strip()
                if path:
                    ctx.imports.append(path)
                    self._record_rust_use_alias(path, ctx)
            return

        self._traverse_children(node, ctx, impl_stack, generic_params, generic_bounds)

    def _traverse_children(
        self,
        node,
        ctx: "_Context",
        impl_stack: List[str],
        generic_params: Optional[Set[str]] = None,
        generic_bounds: Optional[Dict[str, str]] = None,
    ) -> None:
        for child in node.children:
            self._traverse(
                child, ctx, impl_stack, generic_params, generic_bounds
            )

    # ── Call collection ───────────────────────────────────────────

    def _collect_calls(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        raw_types: Optional[Dict[str, str]] = None,
    ) -> None:
        if raw_types is None:
            raw_types = {}
        node_type = node.type

        if node_type == "let_declaration":
            pattern = node.child_by_field_name("pattern")
            value = node.child_by_field_name("value")
            type_node = node.child_by_field_name("type")
            if pattern is not None and pattern.type == "tuple_struct_pattern":
                # `let Some(m) = v else { return; };` / `let Ok(m) = r else ...`
                binding = None
                if value is not None:
                    raw = self._scrutinee_raw_type(value, ctx, owner, raw_types, var_types)
                    binding = self._pattern_binding(pattern, raw, ctx)
                    self._collect_calls(value, ctx, caller, var_types, owner, raw_types)
                alternative = node.child_by_field_name("alternative")
                if alternative is not None:
                    self._collect_calls(
                        alternative, ctx, caller, var_types, owner, raw_types
                    )
                if binding:
                    name, inner_raw, cleaned = binding
                    var_types[name] = cleaned
                    raw_types[name] = inner_raw
                return
            var_name = self._node_text(pattern, ctx.content_bytes)
            inferred = None
            if type_node is not None:
                raw_type = ctx.text(type_node).strip()
                if var_name and raw_type:
                    raw_types[var_name] = raw_type
                inferred = self._clean_type_name(raw_type)
                if inferred:
                    inferred = ctx.use_aliases.get(inferred, inferred)
            raw_inferred = None
            if not inferred and value is not None:
                raw_inferred = self._index_result_raw(value, ctx, owner, raw_types, var_types)
                if not raw_inferred and value.type in ("field_expression", "call_expression"):
                    raw_inferred = self._container_raw_type(
                        value, ctx, owner, raw_types, var_types
                    )
                if raw_inferred and var_name:
                    raw_types[var_name] = raw_inferred
                inferred = self._infer_receiver_type(value, ctx, owner, raw_types, var_types)
            if var_name and inferred:
                var_types[var_name] = inferred
            if value is not None:
                self._collect_calls(value, ctx, caller, var_types, owner, raw_types)
            return

        if node_type in ("if_expression", "while_expression"):
            condition = node.child_by_field_name("condition")
            if condition is not None and condition.type == "let_condition":
                self._bind_let_condition(condition, ctx, var_types, raw_types, owner)

        if node_type == "match_expression":
            self._collect_match_arms(node, ctx, caller, var_types, raw_types, owner)
            return

        if node_type == "for_expression":
            self._collect_for_expression(
                node, ctx, caller, var_types, raw_types, owner
            )
            return

        if node_type == "call_expression":
            self._record_call(node, ctx, caller, var_types, owner, raw_types)
            closure_bindings = self._stdlib_closure_bindings(
                node, ctx, owner, raw_types, var_types
            )
            # Visit arguments too (nested calls).
            for child in node.children:
                if child.type == "function":
                    continue
                if closure_bindings and child.type == "arguments":
                    self._collect_calls_with_closures(
                        child, ctx, caller, var_types, owner, raw_types,
                        closure_bindings,
                    )
                    continue
                self._collect_calls(child, ctx, caller, var_types, owner, raw_types)
            return

        if node_type == "macro_invocation":
            # tree-sitter-rust parses macro arguments as an opaque token_tree;
            # calls inside assert_eq!(pay(x), ...) or vec![helper()] are not
            # call_expression nodes. Scan the token tree text for call-like
            # patterns so test macros still produce refs edges.
            macro_name = self._node_text(node.child_by_field_name("macro"), ctx.content_bytes)
            token_tree = None
            for child in node.children:
                if child.type == "token_tree":
                    token_tree = child
                    break
            if token_tree is not None:
                text = ctx.text(token_tree)
                for match in _MACRO_CALL_RE.finditer(text):
                    called = match.group(1)
                    if called in _RUST_KEYWORD_CALLS or called == macro_name:
                        continue
                    key = (caller, called)
                    if key not in ctx.pending_call_set:
                        ctx.pending_call_set.add(key)
                        ctx.pending_calls.append(key)
            return

        for child in node.children:
            self._collect_calls(child, ctx, caller, var_types, owner, raw_types)

    def _stdlib_closure_bindings(
        self,
        call_node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]],
    ) -> Optional[Dict[str, str]]:
        """Element raw type given to closures of ``iter().map(|w| ..)`` etc."""
        function_node = call_node.child_by_field_name("function")
        if function_node is None or function_node.type != "field_expression":
            return None
        method = self._node_text(
            function_node.child_by_field_name("field"), ctx.content_bytes
        )
        if not method:
            return None
        receiver = function_node.child_by_field_name("value")
        if receiver is None:
            return None
        recv_raw = self._expression_raw_type(
            receiver, ctx, owner, raw_types or {}, var_types or {}
        )
        if not recv_raw:
            return None
        # Iterator produced by a previous adapter call (``it.map(..)``).
        iter_element = self._stdlib_iter_element_from_raw(recv_raw)
        if iter_element is None and method in _RUST_UNWRAP_METHODS:
            # ``maybe.map(|w| w.pay())`` / ``result.and_then(..)``.
            base, args = self._stdlib_parts(recv_raw)
            if base in ("Option", "Some", "Result") and args:
                iter_element = self._known_concrete_arg(args[0])
        if iter_element is None:
            iter_element = self._stdlib_element_raw(recv_raw, method)
        if not iter_element:
            return None
        if method in ("fold", "reduce", "find_map"):
            return {"_self_arg_index": "1", "element": iter_element}
        return {"_self_arg_index": "0", "element": iter_element}

    def _collect_calls_with_closures(
        self,
        arguments_node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str],
        raw_types: Dict[str, str],
        bindings: Dict[str, str],
    ) -> None:
        element_raw = bindings.get("element")
        if not element_raw:
            return
        arg_index = int(bindings.get("_self_arg_index", "0"))
        for child in arguments_node.children:
            if child.type != "closure_expression":
                self._collect_calls(
                    child, ctx, caller, var_types, owner, raw_types
                )
                continue
            # ``args_node.child_count`` includes parens/commas; use named list.
            try:
                named_index = list(arguments_node.named_children).index(child)
            except ValueError:
                named_index = 0
            local_vars = dict(var_types)
            local_raws = dict(raw_types)
            if named_index == arg_index:
                params = child.child_by_field_name("parameters")
                self._bind_rust_closure_params(
                    params, element_raw, ctx, local_vars, local_raws
                )
            body = child.child_by_field_name("body")
            if body is not None:
                self._collect_calls(
                    body, ctx, caller, local_vars, owner, local_raws
                )

    def _bind_rust_closure_params(
        self,
        params_node,
        element_raw: str,
        ctx: "_Context",
        var_types: Dict[str, str],
        raw_types: Dict[str, str],
    ) -> None:
        if params_node is None:
            return
        named = list(params_node.named_children)
        if len(named) == 1 and (
            element_raw.startswith("(") and element_raw.endswith(")")
            or element_raw.startswith("tuple")
        ):
            self._bind_for_pattern(
                named[0], element_raw, ctx, var_types, raw_types
            )
            return
        if len(named) == 1:
            pattern = named[0]
            if pattern.type == "parameter":
                pattern = pattern.child_by_field_name("pattern") or pattern
            if pattern is not None:
                self._bind_for_pattern(
                    pattern, element_raw, ctx, var_types, raw_types
                )
            return
        # ``|(k, v)|`` tuple pattern arrives as one named tuple_pattern child.
        if named:
            self._bind_for_pattern(named[0], element_raw, ctx, var_types, raw_types)

    def _record_call(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        raw_types: Optional[Dict[str, str]] = None,
    ) -> None:
        function_node = node.child_by_field_name("function")
        if function_node is None:
            return
        called = self._resolve_callee(function_node, ctx, var_types, owner, raw_types)
        if not called or called in _RUST_KEYWORD_CALLS:
            return
        key = (caller, called)
        if key not in ctx.pending_call_set:
            ctx.pending_call_set.add(key)
            ctx.pending_calls.append(key)

    def _resolve_callee(
        self,
        function_node,
        ctx: "_Context",
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        raw_types: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        node_type = function_node.type
        if node_type == "identifier":
            name = self._node_text(function_node, ctx.content_bytes)
            if name in ("Self", "self"):
                return name
            # ``use a::charge as pay; pay(x)`` -> resolve alias to the
            # imported name so same-named symbols in other modules stay
            # separate.
            return ctx.use_aliases.get(name, name)
        if node_type == "scoped_identifier":
            path = ctx.text(function_node).strip()
            segments = [seg for seg in path.split("::") if seg]
            if not segments:
                return None
            if len(segments) == 1:
                return segments[0]
            owner_seg = segments[-2]
            if owner_seg == "Self":
                owner_seg = owner or "Self"
            owner_seg = ctx.use_aliases.get(owner_seg, owner_seg)
            # Symbol names use ``Owner.method``; map ``Owner::method`` and
            # ``crate::a::Owner::method`` onto the last two segments.
            return f"{owner_seg}.{segments[-1]}"
        if node_type == "field_expression":
            field_name = self._node_text(function_node.child_by_field_name("field"), ctx.content_bytes)
            value_node = function_node.child_by_field_name("value")
            if not field_name or value_node is None:
                return None
            if field_name in _RUST_SEQUENCE_ITER_METHODS and self._is_sequence_container_expr(
                value_node, ctx, owner, raw_types, var_types
            ):
                # Stdlib iterator constructor on a typed Vec/slice
                # (`items.iter()`, `items.into_iter()`): not an in-repo
                # method call, so no pending ref.
                return None
            if field_name in _RUST_UNWRAP_METHODS and self._is_result_option_expr(
                value_node, ctx, owner, raw_types, var_types
            ):
                # ``Result::unwrap`` / ``Option::expect`` are stdlib calls.
                return None
            receiver_text = ctx.text(value_node).strip()
            if receiver_text == "self":
                if owner:
                    direct = f"{owner}.{field_name}"
                    if direct in ctx.symbol_lookup:
                        return direct
                    for trait_name in ctx.impl_traits.get(owner, []):
                        trait_method = f"{trait_name}.{field_name}"
                        if trait_method in ctx.symbol_lookup:
                            return trait_method
                    return direct
                return field_name
            if value_node.type == "self":
                if owner:
                    direct = f"{owner}.{field_name}"
                    if direct in ctx.symbol_lookup:
                        return direct
                    for trait_name in ctx.impl_traits.get(owner, []):
                        trait_method = f"{trait_name}.{field_name}"
                        if trait_method in ctx.symbol_lookup:
                            return trait_method
                    return direct
                return field_name
            if value_node.type == "field_expression":
                inner_value = value_node.child_by_field_name("value")
                inner_field = self._node_text(
                    value_node.child_by_field_name("field"), ctx.content_bytes
                )
                if inner_value is not None and inner_value.type == "self" and owner and inner_field:
                    field_type = (ctx.field_types.get(owner) or {}).get(inner_field)
                    if field_type:
                        return f"{field_type}.{field_name}"
                    return None
            recv_raw = self._expression_raw_type(
                value_node, ctx, owner, raw_types, var_types
            )
            std_base, _std_args = self._stdlib_parts(recv_raw)
            if std_base in _RUST_STDLIB_CONTAINERS and (
                field_name in _RUST_UNWRAP_METHODS
                or field_name in _RUST_ITER_ADAPTER_METHODS
                or field_name in _RUST_STDLIB_ACCESSOR_METHODS
            ):
                # Stdlib Option/Vec/Map calls are not in-repo symbols.
                return None
            if recv_raw and recv_raw.startswith("iter<") and (
                field_name in _RUST_ITER_ADAPTER_METHODS
                or field_name in _RUST_STDLIB_ACCESSOR_METHODS
            ):
                # Chained iterator adapters (``iter().map(..).count()``).
                return None
            inferred = var_types.get(receiver_text) or self._infer_receiver_type(
                value_node, ctx, owner, raw_types, var_types
            )
            if inferred:
                direct = f"{inferred}.{field_name}"
                if direct in ctx.symbol_lookup:
                    return direct
                # Trait default/signature methods implemented by the type.
                for trait_name in ctx.impl_traits.get(inferred, []):
                    trait_method = f"{trait_name}.{field_name}"
                    if trait_method in ctx.symbol_lookup:
                        return trait_method
            # Unknown receiver: never fall back to a bare method name (it
            # would suffix-match an unrelated type elsewhere).
            return f"{inferred}.{field_name}" if inferred else None
        if node_type == "generic_function":
            inner = function_node.child_by_field_name("function")
            if inner is not None:
                return self._resolve_callee(inner, ctx, var_types, owner, raw_types)
        return None

    def _infer_receiver_type(
        self,
        value_node,
        ctx: "_Context",
        owner: Optional[str] = None,
        raw_types: Optional[Dict[str, str]] = None,
        var_types: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        if value_node is None:
            return None
        if value_node.type in ("index_expression", "reference_expression"):
            raw = self._index_result_raw(value_node, ctx, owner, raw_types, var_types)
            if raw:
                cleaned = self._clean_type_name(raw)
                if cleaned:
                    return ctx.use_aliases.get(cleaned, cleaned)
            return None
        if value_node.type == "try_expression":
            # ``make()?`` yields the Ok/Some inner type of a Result/Option.
            inner = value_node.named_children[0] if value_node.named_children else None
            if inner is None:
                return None
            raw = self._expression_raw_type(
                inner, ctx, owner, raw_types, var_types
            )
            inner_name = self._unwrap_result_option(raw)
            if inner_name:
                concrete = self._clean_concrete_type(inner_name)
                if concrete:
                    return ctx.use_aliases.get(concrete, concrete)
            return self._infer_receiver_type(
                inner, ctx, owner, raw_types, var_types
            )
        if value_node.type == "call_expression":
            function_node = value_node.child_by_field_name("function")
            if function_node is None:
                return None
            if function_node.type == "scoped_identifier":
                path = ctx.text(function_node).strip()
                if "::" in path:
                    prefix = path.rsplit("::", 1)[0]
                    if prefix in ("Self",):
                        return owner
                    name = prefix.split("::")[-1]
                    return ctx.use_aliases.get(name, name)
            if function_node.type == "field_expression":
                method = self._node_text(
                    function_node.child_by_field_name("field"), ctx.content_bytes
                )
                if method in _RUST_UNWRAP_METHODS:
                    # ``make().unwrap()`` / ``maybe.expect(...)``: unwrap the
                    # receiver's Result/Option generic argument.
                    recv = function_node.child_by_field_name("value")
                    raw = self._expression_raw_type(
                        recv, ctx, owner, raw_types, var_types
                    )
                    inner_name = self._unwrap_result_option(raw)
                    if inner_name:
                        concrete = self._clean_concrete_type(inner_name)
                        if concrete:
                            return ctx.use_aliases.get(concrete, concrete)
                    if raw:
                        # A Result/Option wrapper with an unknown/generic inner
                        # type must not degrade into the container type itself.
                        return None
                    if recv is not None and recv.type in (
                        "call_expression", "field_expression", "identifier",
                        "try_expression",
                    ):
                        return self._infer_receiver_type(
                            recv, ctx, owner, raw_types, var_types
                        )
                    return None
                recv = function_node.child_by_field_name("value")
                if recv is not None:
                    recv_raw = self._expression_raw_type(
                        recv, ctx, owner, raw_types, var_types
                    )
                    stdlib_ret = self._stdlib_return_raw(recv_raw, method)
                    if stdlib_ret is not None:
                        inner = self._stdlib_iter_element_from_raw(stdlib_ret)
                        if inner is None and stdlib_ret.startswith("Option<") and stdlib_ret.endswith(">"):
                            inner = stdlib_ret[len("Option<"):-1].strip()
                        if inner and not inner.startswith("("):
                            concrete = self._clean_concrete_type(inner)
                            if concrete:
                                return ctx.use_aliases.get(concrete, concrete)
                        return None
                raw = self._method_return_raw(
                    value_node, ctx, owner, raw_types, var_types
                )
                concrete = self._clean_concrete_type(raw)
                if concrete:
                    return ctx.use_aliases.get(concrete, concrete)
                return None
            # Function returning a known constructor type in this file.
            if function_node.type == "identifier":
                name = self._node_text(function_node, ctx.content_bytes)
                if name:
                    inferred = ctx.fn_return_types.get(name)
                    if inferred:
                        return ctx.use_aliases.get(inferred, inferred)
                    return None
            return None
        if value_node.type == "field_expression":
            field_name = self._node_text(
                value_node.child_by_field_name("field"), ctx.content_bytes
            )
            receiver = value_node.child_by_field_name("value")
            if not field_name or receiver is None:
                return None
            owner_type = self._receiver_type_for(
                receiver, ctx, owner, raw_types, var_types
            )
            if not owner_type:
                return None
            raw_field = (ctx.raw_field_types.get(owner_type) or {}).get(field_name)
            if raw_field:
                concrete = self._clean_concrete_type(raw_field)
                if concrete:
                    return ctx.use_aliases.get(concrete, concrete)
                return None
            field_type = (ctx.field_types.get(owner_type) or {}).get(field_name)
            if field_type and field_type not in _RUST_GENERIC_CONTAINERS:
                return ctx.use_aliases.get(field_type, field_type)
            return None
        if value_node.type == "struct_expression":
            name_node = value_node.child_by_field_name("name")
            if name_node is not None:
                return self._node_text(name_node, ctx.content_bytes)
        if value_node.type == "identifier":
            # Unit structs / unit enum variants are values, not struct
            # literals: ``let m = Money; m.charge();``. Only treat an
            # upper-case name that is a known local symbol or an imported
            # type as the receiver's type (avoid ``let y = x``).
            name = self._node_text(value_node, ctx.content_bytes)
            if name and name[:1].isupper() and (
                name in ctx.symbol_lookup or name in ctx.use_aliases
            ):
                return ctx.use_aliases.get(name, name)
        return None

    def _receiver_type_for(
        self,
        node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]],
    ) -> Optional[str]:
        """Concrete type of a receiver expression (``self``, local, nested)."""
        if node is None:
            return None
        if node.type == "self" or ctx.text(node).strip() == "self":
            return owner
        if node.type == "identifier":
            name = self._node_text(node, ctx.content_bytes)
            if name:
                if var_types and name in var_types:
                    return var_types[name]
                if raw_types and name in raw_types:
                    concrete = self._clean_concrete_type(raw_types[name])
                    if concrete:
                        return ctx.use_aliases.get(concrete, concrete)
        return self._infer_receiver_type(
            node, ctx, owner, raw_types, var_types
        )

    def _expression_raw_type(
        self,
        node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]],
    ) -> Optional[str]:
        """Raw declared/inferred type of an expression (call, field, var)."""
        if node is None:
            return None
        if node.type == "identifier":
            name = self._node_text(node, ctx.content_bytes)
            if not name:
                return None
            raw = (raw_types or {}).get(name) or (var_types or {}).get(name)
            if raw:
                return raw
            for candidate in (
                ctx.raw_fn_return_types.get(name),
                ctx.fn_return_types.get(name),
            ):
                if candidate:
                    return candidate
            return None
        if node.type == "try_expression":
            inner = node.named_children[0] if node.named_children else None
            raw = self._expression_raw_type(
                inner, ctx, owner, raw_types, var_types
            )
            return self._unwrap_result_option(raw)
        if node.type == "call_expression":
            function_node = node.child_by_field_name("function")
            if function_node is None:
                return None
            if function_node.type == "field_expression":
                method = self._node_text(
                    function_node.child_by_field_name("field"), ctx.content_bytes
                )
                if method in _RUST_UNWRAP_METHODS:
                    recv = function_node.child_by_field_name("value")
                    raw = self._expression_raw_type(
                        recv, ctx, owner, raw_types, var_types
                    )
                    return self._unwrap_result_option(raw)
                recv = function_node.child_by_field_name("value")
                if recv is not None:
                    recv_raw = self._expression_raw_type(
                        recv, ctx, owner, raw_types, var_types
                    )
                    stdlib_ret = self._stdlib_return_raw(recv_raw, method)
                    if stdlib_ret is not None:
                        return stdlib_ret
                return self._method_return_raw(
                    node, ctx, owner, raw_types, var_types
                )
            if function_node.type == "identifier":
                name = self._node_text(function_node, ctx.content_bytes)
                if name:
                    return ctx.raw_fn_return_types.get(name) or ctx.fn_return_types.get(name)
            if function_node.type == "scoped_identifier":
                path = ctx.text(function_node).strip()
                if "::" in path:
                    key = path.rsplit("::", 1)[-1]
                    owner_seg = path.rsplit("::", 2)[-2] if path.count("::") >= 1 else None
                    if owner_seg:
                        full = f"{owner_seg}.{key}"
                        raw = ctx.raw_fn_return_types.get(full) or ctx.fn_return_types.get(full)
                        if raw:
                            return raw
                    return ctx.raw_fn_return_types.get(key) or ctx.fn_return_types.get(key)
            return None
        if node.type == "field_expression":
            field_name = self._node_text(
                node.child_by_field_name("field"), ctx.content_bytes
            )
            value_node = node.child_by_field_name("value")
            if not field_name or value_node is None:
                return None
            owner_type = self._receiver_type_for(
                value_node, ctx, owner, raw_types, var_types
            )
            if not owner_type:
                return None
            raw_field = (ctx.raw_field_types.get(owner_type) or {}).get(field_name)
            if raw_field:
                return raw_field
            return (ctx.field_types.get(owner_type) or {}).get(field_name)
        return None

    @staticmethod
    def _stdlib_parts(raw: Optional[str]) -> Tuple[Optional[str], List[str]]:
        """``std::collections::HashMap<K, V>`` -> ``("HashMap", ["K", "V"])``."""
        if not raw:
            return None, []
        text = RustParsingStrategy._strip_ref_prefix(raw).strip()
        if not text:
            return None, []
        if text.startswith("[") and text.endswith("]"):
            return "[]", [text[1:-1]]
        if "(" in text[:1] or text.startswith("("):
            return "tuple", []
        base = text.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
        args: List[str] = []
        start = text.find("<")
        end = text.rfind(">")
        if start != -1 and end > start:
            inner = text[start + 1:end]
            depth = 0
            seg = 0
            for idx, ch in enumerate(inner):
                if ch in "<([":
                    depth += 1
                elif ch in ">)]":
                    depth -= 1
                elif ch == "," and depth == 0:
                    args.append(inner[seg:idx].strip())
                    seg = idx + 1
            if inner[seg:].strip():
                args.append(inner[seg:].strip())
        return base, args

    @staticmethod
    def _known_concrete_arg(arg: Optional[str]) -> Optional[str]:
        """Reject generic type params (``T``) and trait objects as concrete."""
        if not arg:
            return None
        text = RustParsingStrategy._strip_ref_prefix(arg).strip()
        if not text or text.startswith(("dyn ", "impl ")):
            return None
        if len(text) == 1 and text.isupper():
            return None
        return text

    def _stdlib_element_raw(
        self, raw: Optional[str], method: str
    ) -> Optional[str]:
        """Element raw type for a stdlib iterator/Option/collection call.

        Returns None for unknown/generic elements (``Vec<T>``).
        """
        base, args = self._stdlib_parts(raw)
        if not base or not args:
            return None
        if base in ("Option", "Some"):
            return self._known_concrete_arg(args[0])
        if base == "Result":
            return self._known_concrete_arg(args[0])
        if base in ("Vec", "VecDeque", "[]", "HashSet", "BTreeSet"):
            return self._known_concrete_arg(args[0])
        if base in ("HashMap", "BTreeMap") and len(args) >= 2:
            key = self._known_concrete_arg(args[0])
            value = self._known_concrete_arg(args[1])
            if method in ("values", "values_mut", "into_values"):
                return value
            if method in ("keys", "into_keys"):
                return key
            if method in ("first", "last", "get", "get_mut", "remove"):
                return value
            return None
        return None

    def _stdlib_return_raw(self, raw: Optional[str], method: str) -> Optional[str]:
        """Raw result type of accessor methods on stdlib containers."""
        base, args = self._stdlib_parts(raw)
        if not base or not args:
            return None
        if method in _RUST_UNWRAP_METHODS and base in ("Option", "Some", "Result"):
            return self._known_concrete_arg(args[0])
        if base in ("Option", "Some"):
            inner = self._known_concrete_arg(args[0])
            if inner is None:
                return None
            if method in ("as_ref", "as_mut", "iter"):
                return f"Option<{inner}>" if method != "iter" else f"iter<{inner}>"
            return None
        if base == "Result":
            inner = self._known_concrete_arg(args[0])
            if inner is None:
                return None
            if method == "ok":
                return f"Option<{inner}>"
            if method == "err" and len(args) > 1:
                err = self._known_concrete_arg(args[1])
                return f"Option<{err}>" if err else None
            if method in ("as_ref", "as_mut"):
                return f"Result<{inner}, E>"
            return None
        if base in ("Vec", "VecDeque"):
            element = self._known_concrete_arg(args[0])
            if element is None:
                return None
            if method in ("first", "last", "get", "pop"):
                return f"Option<{element}>"
            if method in ("iter", "iter_mut", "into_iter"):
                return f"iter<{element}>"
            return None
        if base == "[]":
            element = self._known_concrete_arg(args[0])
            if element is None:
                return None
            if method in ("iter",):
                return f"iter<{element}>"
            if method in ("first", "last", "get"):
                return f"Option<{element}>"
            return None
        if base in ("HashMap", "BTreeMap") and len(args) >= 2:
            key = self._known_concrete_arg(args[0])
            value = self._known_concrete_arg(args[1])
            if value is None and key is None:
                return None
            if method in ("get", "get_mut", "remove") and value:
                return f"Option<{value}>"
            if method in ("values", "values_mut", "into_values") and value:
                return f"iter<{value}>"
            if method in ("keys", "into_keys") and key:
                return f"iter<{key}>"
            if method == "iter" and key and value:
                return f"iter<({key}, {value})>"
            return None
        if base in ("HashSet", "BTreeSet"):
            element = self._known_concrete_arg(args[0])
            if element and method == "iter":
                return f"iter<{element}>"
            if element and method == "get":
                return f"Option<{element}>"
            return None
        return None

    @staticmethod
    def _stdlib_iter_element_from_raw(raw: Optional[str]) -> Optional[str]:
        """Element type encoded in ``iter<Wallet>`` / ``iter<(K, V)>``."""
        if not raw:
            return None
        text = raw.strip()
        if not text.startswith("iter<") or not text.endswith(">"):
            return None
        return text[len("iter<"):-1].strip() or None

    def _is_result_option_expr(
        self,
        node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]],
    ) -> bool:
        raw = self._expression_raw_type(node, ctx, owner, raw_types, var_types)
        base = self._strip_ref_prefix(raw).strip() if raw else ""
        if not base:
            return False
        base_name = base.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
        return base_name in ("Result", "Option")

    @staticmethod
    def _unwrap_result_option(raw: Optional[str]) -> Optional[str]:
        """``Result<Wallet, E>`` / ``Option<Wallet>`` -> ``Wallet``."""
        if not raw:
            return None
        text = RustParsingStrategy._strip_ref_prefix(raw).strip()
        start = text.find("<")
        end = text.rfind(">")
        if start == -1 or end <= start:
            return None
        base = text[:start].strip().rsplit("::", 1)[-1].strip()
        if base not in ("Result", "Option"):
            return None
        inner = text[start + 1:end].strip()
        depth = 0
        first_end = len(inner)
        for idx, ch in enumerate(inner):
            if ch in "<([":
                depth += 1
            elif ch in ">)]":
                depth -= 1
            elif ch == "," and depth == 0:
                first_end = idx
                break
        first = inner[:first_end].strip()
        if len(first) == 1 and first.isupper():
            # Generic type parameter ``T``: unknown concrete type.
            return None
        return first or None

    def _method_return_raw(
        self,
        call_node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]],
    ) -> Optional[str]:
        """Raw return type of ``recv.method()`` from ``fn_return_types``."""
        function_node = call_node.child_by_field_name("function")
        if function_node is None or function_node.type != "field_expression":
            return None
        method = self._node_text(
            function_node.child_by_field_name("field"), ctx.content_bytes
        )
        receiver = function_node.child_by_field_name("value")
        if not method or receiver is None:
            return None
        recv_type = self._receiver_type_for(
            receiver, ctx, owner, raw_types, var_types
        )
        if recv_type:
            key = f"{recv_type}.{method}"
            raw = ctx.raw_fn_return_types.get(key)
            if raw:
                return raw
            cleaned = ctx.fn_return_types.get(key)
            if cleaned:
                return cleaned
        # Short-name fallback only when unambiguous (single definition).
        sources = ctx.fn_return_sources.get(method)
        if sources and len(sources) == 1:
            raw = ctx.raw_fn_return_types.get(method)
            if raw:
                return raw
            return ctx.fn_return_types.get(method)
        return None

    def _clean_concrete_type(self, raw: Optional[str]) -> Optional[str]:
        """Clean a type for receiver inference, rejecting trait objects and
        generic containers (``Option<Wallet>`` / ``Vec<Wallet>`` are not
        receivers themselves)."""
        if not raw:
            return None
        stripped = self._strip_ref_prefix(raw)
        if stripped.startswith(("dyn ", "impl ")):
            return None
        cleaned = self._clean_type_name(raw)
        if not cleaned:
            return None
        if cleaned in _RUST_GENERIC_CONTAINERS:
            return None
        return cleaned

    def _index_result_raw(
        self,
        value_node,
        ctx: "_Context",
        owner: Optional[str] = None,
        raw_types: Optional[Dict[str, str]] = None,
        var_types: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Return the raw generic argument type for an indexed value.

        ``v[0]`` where ``v: Vec<T>`` / ``&[T]`` / ``&Vec<T>`` yields ``T``.
        """
        if value_node is None:
            return None
        if value_node.type == "reference_expression":
            value_node = value_node.child_by_field_name("value")
            if value_node is None:
                return None
        if value_node.type != "index_expression":
            return None
        named = value_node.named_children
        if not named:
            return None
        container_raw = self._container_raw_type(
            named[0], ctx, owner, raw_types, var_types
        )
        if not container_raw:
            return None
        base_raw = self._strip_ref_prefix(container_raw)
        if base_raw.startswith("[") and base_raw.endswith("]"):
            inner = base_raw[1:-1].strip()
            return inner if inner else None
        base_name = base_raw.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
        if base_name != "Vec":
            return None
        return self._extract_generic_arg(base_raw)

    def _container_raw_type(
        self,
        node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        if raw_types is None:
            raw_types = {}
        if node.type == "identifier":
            name = self._node_text(node, ctx.content_bytes)
            return raw_types.get(name) if name else None
        if node.type == "call_expression":
            function_node = node.child_by_field_name("function")
            if function_node is not None and function_node.type == "field_expression":
                return self._method_return_raw(
                    node, ctx, owner, raw_types, var_types
                )
            return None
        if node.type == "field_expression":
            field_name = self._node_text(node.child_by_field_name("field"), ctx.content_bytes)
            value_node = node.child_by_field_name("value")
            if not field_name or value_node is None:
                return None
            owner_type = self._receiver_type_for(
                value_node, ctx, owner, raw_types, var_types
            )
            if not owner_type:
                return None
            raw_field = (ctx.raw_field_types.get(owner_type) or {}).get(field_name)
            if raw_field:
                return raw_field
            return (ctx.field_types.get(owner_type) or {}).get(field_name)
        return None

    def _collect_for_expression(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        raw_types: Dict[str, str],
        owner: Optional[str],
    ) -> None:
        """Type-bound ``for`` loop variables from the iterable's element type.

        The loop body runs with a copied binding scope so the loop variable
        never leaks past the ``for``.
        """
        pattern = node.child_by_field_name("pattern")
        value_node = node.child_by_field_name("value")
        body = node.child_by_field_name("body")
        if value_node is not None:
            self._collect_calls(
                value_node, ctx, caller, var_types, owner, raw_types
            )
        loop_var_types = dict(var_types)
        loop_raw_types = dict(raw_types)
        if pattern is not None and value_node is not None:
            item_raw = self._for_iterable_item_raw(
                value_node, ctx, owner, raw_types, var_types
            )
            if item_raw:
                self._bind_for_pattern(
                    pattern, item_raw, ctx, loop_var_types, loop_raw_types
                )
        if body is not None:
            self._collect_calls(
                body, ctx, caller, loop_var_types, owner, loop_raw_types
            )

    def _bind_for_pattern(
        self,
        pattern,
        item_raw: str,
        ctx: "_Context",
        var_types: Dict[str, str],
        raw_types: Dict[str, str],
    ) -> None:
        if pattern is None:
            return
        if pattern.type == "tuple_pattern":
            parts = self._split_top_level_tuple(item_raw)
            if not parts:
                return
            for idx, child in enumerate(pattern.named_children):
                if idx >= len(parts):
                    break
                self._bind_for_pattern(
                    child, parts[idx], ctx, var_types, raw_types
                )
            return
        if pattern.type in ("mut_pattern", "ref_pattern"):
            name = self._pattern_binding_name(pattern, ctx)
            self._bind_for_identifier(name, item_raw, ctx, var_types, raw_types)
            return
        if pattern.type != "identifier":
            return
        name = self._node_text(pattern, ctx.content_bytes)
        self._bind_for_identifier(name, item_raw, ctx, var_types, raw_types)

    def _bind_for_identifier(
        self,
        name: Optional[str],
        item_raw: str,
        ctx: "_Context",
        var_types: Dict[str, str],
        raw_types: Dict[str, str],
    ) -> None:
        if not name or name == "_":
            return
        cleaned = self._clean_for_element(item_raw)
        if not cleaned:
            return
        var_types[name] = ctx.use_aliases.get(cleaned, cleaned)
        raw_types[name] = item_raw

    def _for_iterable_item_raw(
        self,
        value_node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Dict[str, str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Raw element type yielded by a ``for`` iterable expression."""
        if value_node is None:
            return None
        if value_node.type == "reference_expression":
            inner = value_node.child_by_field_name("value")
            return self._for_iterable_item_raw(
                inner, ctx, owner, raw_types, var_types
            )
        if value_node.type == "parenthesized_expression":
            for child in value_node.named_children:
                return self._for_iterable_item_raw(
                    child, ctx, owner, raw_types, var_types
                )
            return None
        if value_node.type == "call_expression":
            function_node = value_node.child_by_field_name("function")
            if function_node is not None and function_node.type == "field_expression":
                method = self._node_text(
                    function_node.child_by_field_name("field"), ctx.content_bytes
                )
                receiver = function_node.child_by_field_name("value")
                if method in _RUST_SEQUENCE_ITER_METHODS:
                    return self._sequence_element_raw(
                        receiver, ctx, owner, raw_types, var_types
                    )
                if method == "enumerate":
                    inner = self._for_iterable_item_raw(
                        receiver, ctx, owner, raw_types, var_types
                    )
                    if inner:
                        return f"(usize, {inner})"
            return None
        container_raw = self._scrutinee_raw_type(
            value_node, ctx, owner, raw_types, var_types
        )
        return self._element_raw_from_container_raw(container_raw)

    def _sequence_element_raw(
        self,
        node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Dict[str, str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        if node is None:
            return None
        if node.type == "reference_expression":
            inner = node.child_by_field_name("value")
            return self._sequence_element_raw(
                inner, ctx, owner, raw_types, var_types
            )
        container_raw = self._scrutinee_raw_type(
            node, ctx, owner, raw_types, var_types
        )
        return self._element_raw_from_container_raw(container_raw)

    def _element_raw_from_container_raw(
        self, container_raw: Optional[str]
    ) -> Optional[str]:
        if not container_raw:
            return None
        base = self._strip_ref_prefix(container_raw).strip()
        if not base:
            return None
        if base.startswith("[") and base.endswith("]"):
            inner = base[1:-1].strip()
            # Array ``[T; N]`` vs slice ``[T]``: keep the element before ';'.
            if ";" in inner:
                inner = inner.split(";", 1)[0].strip()
            return inner or None
        base_name = base.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
        if base_name not in _RUST_SEQUENCE_CONTAINERS:
            return None
        inner = self._extract_generic_arg(base)
        return inner.strip() if inner else None

    def _clean_for_element(self, raw: Optional[str]) -> Optional[str]:
        """Concrete element type for a ``for`` binding; unknown/nested
        generics (``T``, ``Box<dyn X>``, ``Option<Wallet>``) are not guessed."""
        if not raw:
            return None
        stripped = self._strip_ref_prefix(raw).strip()
        if not stripped:
            return None
        if stripped.startswith(("dyn ", "impl ")):
            return None
        if "<" in stripped or ">" in stripped:
            return None
        if stripped.startswith("("):
            return None
        cleaned = self._clean_type_name(stripped)
        if not cleaned or cleaned == "_":
            return None
        if cleaned in _RUST_GENERIC_CONTAINERS:
            return None
        if len(cleaned) == 1 and cleaned.isupper():
            # Generic type parameter convention (``T``, ``U``, ...).
            return None
        return cleaned

    @staticmethod
    def _split_top_level_tuple(raw: str) -> Optional[List[str]]:
        text = raw.strip()
        if not (text.startswith("(") and text.endswith(")")):
            return None
        inner = text[1:-1]
        parts: List[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(inner):
            if ch in "<([{":
                depth += 1
            elif ch in ">)]}":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append(inner[start:idx].strip())
                start = idx + 1
        tail = inner[start:].strip()
        if tail:
            parts.append(tail)
        return parts or None

    def _is_sequence_container_expr(
        self,
        node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Optional[Dict[str, str]],
        var_types: Optional[Dict[str, str]],
    ) -> bool:
        raw = self._scrutinee_raw_type(
            node, ctx, owner, raw_types or {}, var_types or {}
        )
        base = self._strip_ref_prefix(raw).strip() if raw else ""
        if base:
            if base.startswith("[") and base.endswith("]"):
                return True
            base_name = base.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
            return base_name in _RUST_SEQUENCE_CONTAINERS
        if node is not None and node.type == "identifier" and var_types:
            name = self._node_text(node, ctx.content_bytes)
            if name and var_types.get(name) in _RUST_SEQUENCE_CONTAINERS:
                return True
        return False

    def _bind_let_condition(
        self,
        condition,
        ctx: "_Context",
        var_types: Dict[str, str],
        raw_types: Dict[str, str],
        owner: Optional[str],
    ) -> None:
        """Bind ``if let Some(m) = v`` / ``while let Some(m) = v`` patterns."""
        pattern = condition.child_by_field_name("pattern")
        value = condition.child_by_field_name("value")
        if pattern is None or value is None:
            return
        raw = self._scrutinee_raw_type(value, ctx, owner, raw_types, var_types)
        binding = self._pattern_binding(pattern, raw, ctx)
        if binding:
            name, inner_raw, cleaned = binding
            var_types[name] = ctx.use_aliases.get(cleaned, cleaned)
            raw_types[name] = inner_raw

    def _collect_match_arms(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        raw_types: Dict[str, str],
        owner: Optional[str],
    ) -> None:
        """Type-bound ``match`` arms: ``Some(m) =>`` / ``Ok(m) =>`` bind
        ``m`` to the inner ``T`` of the scrutinee's ``Option<T>`` /
        ``Result<T, E>``; each arm scans with its own binding scope."""
        value_node = node.child_by_field_name("value")
        body = node.child_by_field_name("body")
        if value_node is not None:
            self._collect_calls(value_node, ctx, caller, var_types, owner, raw_types)
        if body is None:
            return
        raw = self._scrutinee_raw_type(value_node, ctx, owner, raw_types, var_types) if value_node is not None else None
        for arm in body.children:
            if arm.type != "match_arm":
                continue
            arm_var_types = dict(var_types)
            arm_raw_types = dict(raw_types)
            pattern = arm.child_by_field_name("pattern")
            condition = arm.child_by_field_name("condition")
            binding = None
            if pattern is not None and raw:
                inner_pattern = pattern
                if pattern.type == "match_pattern":
                    if condition is None:
                        condition = pattern.child_by_field_name("condition")
                    inner_pattern = None
                    for child in pattern.named_children:
                        if child.type == "tuple_struct_pattern":
                            inner_pattern = child
                            break
                        if child.type == "or_pattern":
                            # `Some(m) | None` / alternate bindings: skip
                            inner_pattern = None
                            break
                if inner_pattern is not None and inner_pattern.type == "tuple_struct_pattern":
                    binding = self._pattern_binding(inner_pattern, raw, ctx)
            if binding:
                name, inner_raw, cleaned = binding
                arm_var_types[name] = ctx.use_aliases.get(cleaned, cleaned)
                arm_raw_types[name] = inner_raw
            # Guards can reference the arm's bindings (`Some(m) if m.ok()`).
            if condition is not None:
                self._collect_calls(condition, ctx, caller, arm_var_types, owner, arm_raw_types)
            arm_value = arm.child_by_field_name("value")
            if arm_value is not None:
                self._collect_calls(
                    arm_value, ctx, caller, arm_var_types, owner, arm_raw_types
                )

    def _scrutinee_raw_type(
        self,
        value_node,
        ctx: "_Context",
        owner: Optional[str],
        raw_types: Dict[str, str],
        var_types: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        """Raw type of a ``match``/``let...else`` scrutinee, keeping refs."""
        if value_node is None:
            return None
        if value_node.type == "reference_expression":
            inner = value_node.child_by_field_name("value")
            raw_inner = self._scrutinee_raw_type(
                inner, ctx, owner, raw_types, var_types
            )
            return f"&{raw_inner}" if raw_inner else None
        if value_node.type == "parenthesized_expression":
            for child in value_node.named_children:
                raw_inner = self._scrutinee_raw_type(
                    child, ctx, owner, raw_types, var_types
                )
                if raw_inner:
                    return raw_inner
            return None
        return self._container_raw_type(
            value_node, ctx, owner, raw_types, var_types
        )

    def _pattern_binding(
        self,
        pattern,
        raw: Optional[str],
        ctx: "_Context",
    ) -> Optional[Tuple[str, str, str]]:
        """Resolve ``Some(m)`` / ``Ok(m)`` against a raw scrutinee type.

        Returns ``(bound_name, inner_raw_type, inner_cleaned_type)`` or
        ``None`` when the pattern or container type does not determine a
        concrete inner type.
        """
        if not raw or pattern.type != "tuple_struct_pattern":
            return None
        type_node = pattern.child_by_field_name("type")
        if type_node is None:
            return None
        variant = self._node_text(type_node, ctx.content_bytes)
        if variant not in ("Some", "Ok"):
            return None
        base_raw = self._strip_ref_prefix(raw)
        base_name = base_raw.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
        if variant == "Some" and base_name != "Option":
            return None
        if variant == "Ok" and base_name != "Result":
            return None
        inner_raw = self._extract_generic_arg(base_raw)
        if not inner_raw:
            return None
        if variant == "Ok":
            inner_raw = self._first_generic_arg(inner_raw)
        if not inner_raw:
            return None
        cleaned = self._clean_type_name(inner_raw)
        if not cleaned:
            return None
        bound_name = None
        for child in pattern.named_children:
            if child == type_node:
                continue
            if child.type == "tuple_struct_pattern":
                # Nested pattern: `Some(Some(m))`, `Ok(Some(m))`, ...
                return self._pattern_binding(child, inner_raw, ctx)
            if child.type == "ref_pattern":
                # `Some(ref m)` / `Some(ref mut m)`: m is a reference to the
                # inner value; the cleaned receiver type is the same.
                bound_name = self._pattern_binding_name(child, ctx)
            elif child.type == "mut_pattern":
                bound_name = self._pattern_binding_name(child, ctx)
            elif child.type == "identifier":
                bound_name = self._node_text(child, ctx.content_bytes)
            else:
                return None
            break
        if not bound_name:
            return None
        return bound_name, inner_raw, cleaned

    def _pattern_binding_name(self, pattern, ctx: "_Context") -> Optional[str]:
        """Bound identifier inside ``mut_pattern`` / ``ref_pattern``."""
        node = pattern
        while node is not None:
            if node.type == "identifier":
                return self._node_text(node, ctx.content_bytes)
            nested = node.named_children
            if not nested:
                return None
            node = nested[-1]
        return None

    @staticmethod
    def _first_generic_arg(args: str) -> Optional[str]:
        """First top-level generic argument (``Result<T, E>`` -> ``T``)."""
        depth = 0
        for idx, ch in enumerate(args):
            if ch in "<([":
                depth += 1
            elif ch in ">)]":
                depth -= 1
            elif ch == "," and depth == 0:
                first = args[:idx].strip()
                return first or None
        return args.strip() or None

    @staticmethod
    def _strip_ref_prefix(raw: str) -> str:
        raw = raw.strip()
        changed = True
        while changed:
            changed = False
            for prefix in ("&", "mut "):
                if raw.startswith(prefix):
                    raw = raw[len(prefix):].strip()
                    changed = True
            if raw.startswith("'"):
                # &'a T / &'a mut T
                raw = re.sub(r"^'[A-Za-z_][A-Za-z0-9_]*\s*", "", raw).strip()
                changed = True
        return raw

    @staticmethod
    def _extract_generic_arg(raw: str) -> Optional[str]:
        start = raw.find("<")
        end = raw.rfind(">")
        if start == -1 or end <= start:
            return None
        inner = raw[start + 1:end].strip()
        return inner or None

    def _collect_rust_struct_fields(self, body_node, ctx: "_Context", owner: str) -> None:
        cb = ctx.content_bytes
        fields: Dict[str, str] = {}
        raw_fields: Dict[str, str] = {}
        for child in body_node.children:
            if child.type != "field_declaration":
                continue
            name_node = child.child_by_field_name("name")
            type_node = child.child_by_field_name("type")
            if name_node is None or type_node is None:
                continue
            fname = self._node_text(name_node, cb)
            raw_type = ctx.text(type_node).strip()
            # Take the last path segment of the outer type; generics map to
            # their container (Vec<T> -> Vec), which simply won't resolve.
            cleaned = self._clean_type_name(raw_type)
            if fname and cleaned:
                fields[fname] = cleaned
                raw_fields[fname] = raw_type
        ctx.field_types[owner] = fields
        ctx.raw_field_types[owner] = raw_fields

    def _collect_rust_generic_bounds(
        self, node, ctx: "_Context"
    ) -> Tuple[Set[str], Dict[str, str]]:
        """Generic type parameters and concrete same-file type bounds.

        ``fn go<T: Wallet>(w: T)`` / ``impl<T> Boxed<T> where T: Wallet``
        record ``T -> Wallet`` when ``Wallet`` is declared in this file.
        Trait bounds on in-file traits map to that trait (``T: Pay`` ->
        ``Pay.pay``); unknown bounds stay unresolved.
        """
        params: Set[str] = set()
        bounds: Dict[str, str] = {}
        if node is None:
            return params, bounds
        type_params = node.child_by_field_name("type_parameters")
        if type_params is None:
            for child in node.children:
                if child.type == "type_parameters":
                    type_params = child
                    break
        if type_params is not None:
            for child in type_params.named_children:
                if child.type != "type_parameter":
                    continue
                name = self._node_text(
                    child.child_by_field_name("name"), ctx.content_bytes
                )
                if not name:
                    continue
                params.add(name)
                concrete = self._concrete_bound_name(
                    child.child_by_field_name("bounds"), ctx
                )
                if concrete:
                    bounds[name] = concrete
        for child in node.children:
            if child.type != "where_clause":
                continue
            for predicate in child.named_children:
                if predicate.type != "where_predicate":
                    continue
                left = self._node_text(
                    predicate.child_by_field_name("left"), ctx.content_bytes
                )
                if not left:
                    continue
                params.add(left)
                concrete = self._concrete_bound_name(
                    predicate.child_by_field_name("bounds"), ctx
                )
                if concrete:
                    bounds[left] = concrete
        return params, bounds

    def _concrete_bound_name(self, bounds_node, ctx: "_Context") -> Optional[str]:
        if bounds_node is None:
            return None
        for child in bounds_node.named_children:
            if child.type in (
                "lifetime", "removed_trait_bound", "generic_type",
                "higher_ranked_trait_bound",
            ):
                continue
            text = ctx.text(child).strip()
            if not text or text.startswith("'") or "?" in text or "<" in text:
                continue
            name = text.rsplit("::", 1)[-1].strip()
            cleaned = self._clean_type_name(name)
            if cleaned and cleaned in ctx.known_types:
                return cleaned
        return None

    @staticmethod
    def _substitute_generic_bounds(
        raw: Optional[str], bounds: Dict[str, str]
    ) -> Optional[str]:
        if not raw or not bounds:
            return raw
        result = raw
        for param, bound in bounds.items():
            result = re.sub(rf"\b{re.escape(param)}\b", bound, result)
        return result

    def _resolve_generic_param_types(
        self,
        param_types: Dict[str, str],
        raw_param_types: Dict[str, str],
        generic_params: Set[str],
        generic_bounds: Dict[str, str],
        ctx: "_Context",
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Replace generic parameter receivers with their concrete bound.

        Unbound generic parameters (``fn go<T>(w: T)``) have unknown
        receivers and are dropped instead of emitting a bogus ``T.method``.
        """
        if not generic_params:
            return param_types, raw_param_types
        resolved_types = dict(param_types)
        resolved_raw = dict(raw_param_types)
        for pname in list(resolved_types) + [
            name for name in resolved_raw if name not in resolved_types
        ]:
            raw = resolved_raw.get(pname, resolved_types.get(pname))
            substituted = self._substitute_generic_bounds(raw, generic_bounds)
            raw_changed = substituted != raw and substituted is not None
            source = substituted if raw_changed else raw
            cleaned = self._clean_type_name(source) if source else ""
            if cleaned in generic_params and cleaned not in generic_bounds:
                resolved_types.pop(pname, None)
                resolved_raw.pop(pname, None)
                continue
            if raw_changed:
                resolved_raw[pname] = substituted
                if cleaned:
                    resolved_types[pname] = ctx.use_aliases.get(cleaned, cleaned)
                else:
                    resolved_types.pop(pname, None)
        return resolved_types, resolved_raw

    def _collect_rust_type_names(self, node, ctx: "_Context") -> None:
        if node is None:
            return
        if node.type in ("struct_item", "enum_item", "trait_item", "type_item"):
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            if name:
                ctx.known_types.add(name)
        for child in node.children:
            self._collect_rust_type_names(child, ctx)

    def _collect_rust_param_types(self, node, ctx: "_Context") -> Dict[str, str]:
        params: Dict[str, str] = {}
        cb = ctx.content_bytes
        params_node = node.child_by_field_name("parameters")
        if params_node is None:
            return params
        for child in params_node.children:
            if child.type != "parameter":
                continue
            pattern = child.child_by_field_name("pattern")
            type_node = child.child_by_field_name("type")
            if pattern is None or type_node is None:
                continue
            pname = self._node_text(pattern, cb)
            raw_type = ctx.text(type_node).strip()
            cleaned = self._clean_type_name(raw_type)
            if pname and cleaned:
                params[pname] = ctx.use_aliases.get(cleaned, cleaned)
        return params

    def _collect_rust_param_raw_types(self, node, ctx: "_Context") -> Dict[str, str]:
        params: Dict[str, str] = {}
        params_node = node.child_by_field_name("parameters")
        if params_node is None:
            return params
        for child in params_node.children:
            if child.type != "parameter":
                continue
            pattern = child.child_by_field_name("pattern")
            type_node = child.child_by_field_name("type")
            if pattern is None or type_node is None:
                continue
            pname = self._node_text(pattern, ctx.content_bytes)
            raw_type = ctx.text(type_node).strip()
            if pname and raw_type:
                params[pname] = raw_type
        return params

    def _record_rust_use_alias(self, path: str, ctx: "_Context") -> None:
        if " as " in path:
            target, alias = path.split(" as ", 1)
            alias = alias.strip()
            target = target.strip().rstrip(";").strip()
            if alias and target:
                ctx.use_aliases[alias] = target.split("::")[-1].strip()
        # Grouped imports: ``use a::{charge as pay, fee};`` — record each
        # item's alias / plain name so bare calls resolve.
        if "{" in path and "}" in path:
            prefix, _, rest = path.partition("{")
            inner = path.split("{", 1)[1].rsplit("}", 1)[0]
            prefix = prefix.rstrip(":").strip()
            for raw_item in inner.split(","):
                item = raw_item.strip()
                if not item:
                    continue
                if " as " in item:
                    orig, alias = item.split(" as ", 1)
                    orig = orig.strip()
                    alias = alias.strip()
                    if orig and alias:
                        ctx.use_aliases.setdefault(alias, orig.split("::")[-1].strip())
                else:
                    simple_item = item.split("::")[-1].strip()
                    if simple_item:
                        ctx.use_aliases.setdefault(simple_item, simple_item)
            return
        # Also map simple imported names through any alias chain.
        target = path.split(" as ", 1)[0].strip()
        if "{" in target:
            return
        simple = target.split("::")[-1].strip()
        if simple and simple not in ctx.use_aliases:
            ctx.use_aliases[simple] = simple


    @staticmethod
    def _clean_type_name(raw: str) -> str:
        raw = raw.strip()
        for prefix in ("&mut ", "&", "mut ", "dyn ", "impl "):
            if raw.startswith(prefix):
                raw = raw[len(prefix):].strip()
        # Drop generic args and path prefixes
        base = raw.split("<", 1)[0].strip()
        base = base.rsplit("::", 1)[-1].strip()
        # Smart pointers (`Box<Money>`, `Rc<Money>`, `Arc<Money>`) deref to
        # their inner type, so `Box<Money>` as a receiver resolves Money.
        if base in ("Box", "Rc", "Arc") and "<" in raw:
            inner = raw.split("<", 1)[1].rsplit(">", 1)[0].strip()
            if inner and not inner.startswith("dyn ") and not inner.startswith("impl "):
                return RustParsingStrategy._clean_type_name(inner)
        if base in ("Self", "str", "bool", "i8", "i16", "i32", "i64", "i128",
                    "u8", "u16", "u32", "u64", "u128", "f32", "f64", "usize",
                    "isize", "char"):
            return ""
        return base

    # ── Helpers ───────────────────────────────────────────────────

    @staticmethod
    def _node_text(node, content_bytes: bytes) -> Optional[str]:
        if node is None:
            return None
        return content_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace").strip()

    def _first_line(self, node, content_bytes: bytes) -> str:
        text = content_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
        first = text.splitlines()[0] if text else ""
        return first.strip()


class _Context:
    def __init__(
        self,
        content_bytes: bytes,
        file_path: str,
        symbols: Dict[str, SymbolInfo],
        functions: List[str],
        classes: List[str],
        imports: List[str],
        pending_calls: List[Tuple[str, str]],
        pending_call_set: Set[Tuple[str, str]],
    ) -> None:
        self.content_bytes = content_bytes
        self.file_path = file_path
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.symbol_lookup: Dict[str, str] = {}
        self.pending_calls = pending_calls
        self.pending_call_set = pending_call_set
        self.field_types: Dict[str, Dict[str, str]] = {}
        self.raw_field_types: Dict[str, Dict[str, str]] = {}
        self.use_aliases: Dict[str, str] = {}
        self.fn_return_types: Dict[str, str] = {}
        self.raw_fn_return_types: Dict[str, str] = {}
        self.fn_return_sources: Dict[str, Set[str]] = {}
        self.impl_traits: Dict[str, List[str]] = {}
        self.known_types: Set[str] = set()

    def text(self, node) -> str:
        return self.content_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def symbol_id(self, name: str) -> str:
        normalized = self.file_path.replace("\\", "/").lstrip("/")
        if normalized.startswith("./"):
            normalized = normalized[2:]
        return f"{normalized}::{name}"
