"""
Kotlin parsing strategy using tree-sitter - single-pass optimized version.
"""

import logging
import re
from typing import Dict, List, Tuple, Optional, Set

import tree_sitter
from tree_sitter_kotlin import language

from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo

logger = logging.getLogger(__name__)

# Kotlin stdlib collection accessors whose result is the container's element
# type. Calling them on a typed container (`list: List<Wallet>`) is a stdlib
# call, not a receiver-method call, so the pending call is not emitted.
_KOTLIN_ELEMENT_ACCESSORS = frozenset({
    "get", "getFirst", "getLast", "getOrNull", "getOrElse", "getOrDefault",
    "getValue", "first", "firstOrNull", "last", "lastOrNull", "single",
    "singleOrNull", "elementAt", "elementAtOrNull", "component1",
})

# Stdlib container type names that carry generic element types.
_KOTLIN_CONTAINER_TYPES = frozenset({
    "List", "MutableList", "ArrayList", "Set", "MutableSet", "HashSet",
    "Map", "MutableMap", "HashMap", "LinkedHashMap", "Array",
    "Collection", "Iterable", "Sequence",
})


class KotlinParsingStrategy(ParsingStrategy):
    """Kotlin-specific parsing strategy - single pass optimized."""

    def __init__(self):
        self.kotlin_language = tree_sitter.Language(language())

    def get_language_name(self) -> str:
        return "kotlin"

    def get_supported_extensions(self) -> List[str]:
        return [".kt", ".kts"]

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Kotlin file using tree-sitter with single-pass optimization."""
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        imports: List[str] = []
        package: Optional[str] = None

        symbol_lookup: Dict[str, str] = {}
        pending_calls: List[Tuple[str, str]] = []
        pending_call_set: Set[Tuple[str, str]] = set()

        content_bytes = content.encode("utf8")
        parser = tree_sitter.Parser(self.kotlin_language)

        try:
            tree = parser.parse(content_bytes)

            package = self._extract_kotlin_package_fallback(content)
            imports.extend(self._extract_kotlin_imports_fallback(content))

            context = TraversalContext(
                content=content,
                content_bytes=content_bytes,
                lines=content.splitlines(),
                file_path=file_path,
                symbols=symbols,
                functions=functions,
                classes=classes,
                imports=imports,
                symbol_lookup=symbol_lookup,
                pending_calls=pending_calls,
                pending_call_set=pending_call_set,
            )

            self._traverse_node_single_pass(tree.root_node, context)
            if context.package:
                package = context.package
            self._finalize_pending_calls(context)

        except Exception as e:
            logger.warning(f"Error parsing Kotlin file {file_path}: {e}")

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports,
            package=package,
        )

        if pending_calls:
            file_info.pending_calls = pending_calls

        return symbols, file_info

    def _traverse_node_single_pass(
        self,
        node,
        context: "TraversalContext",
        current_class: Optional[str] = None,
        current_function: Optional[str] = None,
        var_types: Optional[Dict[str, str]] = None,
    ) -> None:
        if var_types is None:
            var_types = {}
        node_type = node.type

        if node_type in {"class_declaration", "object_declaration", "interface_declaration"}:
            name = self._get_kotlin_type_name(node, context.content_bytes)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                is_interface = node_type == "interface_declaration" or any(
                    child.type == "interface" for child in node.children
                )
                symbol_kind = "interface" if is_interface else "class"
                decl_line = self._kotlin_declaration_line(node, context)
                context.symbols[symbol_id] = SymbolInfo(
                    type=symbol_kind,
                    file=context.file_path,
                    line=decl_line,
                    end_line=node.end_point[0] + 1,
                    signature=self._kotlin_declaration_signature(node, context, decl_line),
                )
                context.symbol_lookup[name] = symbol_id
                context.classes.append(name)
                context.class_fields.setdefault(name, {})
                context.class_methods.setdefault(name, set())
                context.class_supertypes[name] = self._kotlin_supertypes(node, context)
                class_vars = self._collect_kotlin_ctor_params(node, context)
                class_vars.update(var_types)
                class_bounds = self._kotlin_type_parameter_bounds(node, context)
                context.type_param_bounds_stack.append(class_bounds)
                try:
                    for child in node.children:
                        self._traverse_node_single_pass(
                            child,
                            context,
                            current_class=name,
                            current_function=current_function,
                            var_types=class_vars,
                        )
                finally:
                    context.type_param_bounds_stack.pop()
                return

        if node_type == "function_declaration":
            name = self._get_kotlin_function_name(node, context)
            if name:
                if current_class:
                    full_name = f"{current_class}.{name}"
                    symbol_kind = "method"
                    context.class_methods.setdefault(current_class, set()).add(name)
                else:
                    # Top-level functions and extensions keep the bare name:
                    # the builder resolves `Type.ext()` to the unique
                    # top-level `fun Type.ext()` (disambiguating by receiver
                    # when several share the name).
                    full_name = name
                    symbol_kind = "function"

                symbol_id = self._create_symbol_id(context.file_path, full_name)
                decl_line = self._kotlin_declaration_line(node, context)
                context.symbols[symbol_id] = SymbolInfo(
                    type=symbol_kind,
                    file=context.file_path,
                    line=decl_line,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_kotlin_function_signature(node, context, decl_line),
                )
                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup[name] = symbol_id
                context.functions.append(full_name)
                fn_bounds = self._kotlin_type_parameter_bounds(node, context)
                context.type_param_bounds_stack.append(fn_bounds)
                try:
                    method_vars = self._collect_kotlin_params(node, context)
                    method_vars.update(var_types)

                    return_type = self._kotlin_function_return_type(node, context)
                    if return_type:
                        self._record_kotlin_return_type(
                            context, full_name, return_type
                        )
                        if not current_class:
                            self._record_kotlin_return_type(
                                context, name, return_type
                            )
                        receiver = self._kotlin_extension_receiver(node, context)
                        if receiver:
                            self._record_kotlin_return_type(
                                context, f"{receiver}.{name}", return_type
                            )
                            context.symbol_lookup.setdefault(
                                f"{receiver}.{name}", symbol_id
                            )

                    for child in node.children:
                        self._traverse_node_single_pass(
                            child,
                            context,
                            current_class=current_class,
                            current_function=symbol_id,
                            var_types=method_vars,
                        )
                finally:
                    context.type_param_bounds_stack.pop()
                return

        if node_type == "property_declaration":
            self._record_kotlin_property(node, context, current_class, var_types)
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_class, current_function, var_types
                )
            return

        if node_type == "function_value_parameters":
            self._record_kotlin_param_types(node, context, var_types)
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_class, current_function, var_types
                )
            return

        if node_type == "for_statement":
            # `for (w in items) { w.pay() }`: bind the loop variable to the
            # iterable's element type (`items: List<Wallet>`).
            iterable_name = None
            loop_var = None
            for child in node.children:
                if child.type == "variable_declaration":
                    loop_var = self._slice_bytes(
                        context.content_bytes, child.start_byte, child.end_byte
                    ).strip()
                elif child.type in ("identifier", "simple_identifier") and loop_var is not None:
                    iterable_name = self._slice_bytes(
                        context.content_bytes, child.start_byte, child.end_byte
                    ).strip()
            if loop_var and iterable_name and iterable_name in context.container_elements:
                loop_vars = dict(var_types)
                loop_vars[loop_var] = context.container_elements[iterable_name]
                for child in node.children:
                    self._traverse_node_single_pass(
                        child, context, current_class, current_function, loop_vars
                    )
                return

        scope_info = None
        if node_type == "call_expression" and current_function:
            scope_info = self._kotlin_scope_call_info(
                node, context, current_class, var_types
            )
            if scope_info is not None:
                lambda_node, receiver_type, receiver_style = scope_info
                if lambda_node is None:
                    return
                lambda_vars = dict(var_types)
                if receiver_style == "it" and receiver_type:
                    lambda_vars["it"] = receiver_type
                for child in node.children:
                    is_lambda = (
                        child.start_byte == lambda_node.start_byte
                        and child.end_byte == lambda_node.end_byte
                    )
                    use_vars = var_types
                    if is_lambda:
                        context.kotlin_scope_receivers.append((
                            lambda_node.start_byte, lambda_node.end_byte,
                            receiver_type, receiver_style,
                        ))
                        use_vars = lambda_vars
                    try:
                        self._traverse_node_single_pass(
                            child,
                            context,
                            current_class=current_class,
                            current_function=current_function,
                            var_types=use_vars,
                        )
                    finally:
                        if is_lambda:
                            context.kotlin_scope_receivers.pop()
                return

        if node_type == "call_expression" and current_function:
            calls = self._resolve_kotlin_call_targets(
                node, context, current_class, current_function, var_types
            )
            for called in calls:
                self._register_call(context, current_function, called)

        if node_type in {"import_header", "import_declaration", "import"}:
            import_path = self._extract_kotlin_import_from_node(node, context.content_bytes)
            if import_path and import_path not in context.imports:
                context.imports.append(import_path)
            self._record_kotlin_import(node, context)
        elif node_type == "type_alias":
            self._record_kotlin_type_alias(node, context)
        elif node_type == "package_header":
            pkg = self._extract_kotlin_package_from_node(node, context.content_bytes)
            if pkg:
                context.package = pkg

        for child in node.children:
            self._traverse_node_single_pass(
                child,
                context,
                current_class=current_class,
                current_function=current_function,
                var_types=var_types,
            )

    def _register_call(self, context: "TraversalContext", caller: str, called: str) -> None:
        resolved_name = called
        if called in context.symbol_lookup:
            symbol_id = context.symbol_lookup[called]
            symbol_info = context.symbols.get(symbol_id)
            if symbol_info and caller not in symbol_info.called_by:
                symbol_info.called_by.append(caller)
            # Queue the resolved qualified name as well so in-file calls also
            # land in the SQLite `refs` table (resolver reads refs, not
            # called_by).
            resolved_name = self._qualified_symbol_name(symbol_id) or called
        else:
            # Try matching declared methods like "Class.method"
            suffix = f".{called}"
            matches = [sid for name, sid in context.symbol_lookup.items() if name.endswith(suffix)]
            if len(matches) == 1:
                symbol_info = context.symbols.get(matches[0])
                if symbol_info and caller not in symbol_info.called_by:
                    symbol_info.called_by.append(caller)
                resolved_name = self._qualified_symbol_name(matches[0]) or called
            elif len(matches) > 1 and "." not in called:
                # Ambiguous bare name in this file: never guess.
                matches = []

        key = (caller, resolved_name)
        if key not in context.pending_call_set:
            context.pending_call_set.add(key)
            context.pending_calls.append(key)

    # ── Receiver type inference & call resolution ──────────────────

    def _record_kotlin_import(self, node, context: "TraversalContext") -> None:
        text = self._slice_bytes(
            context.content_bytes, node.start_byte, node.end_byte
        ).strip()
        text = re.sub(r"^import\s+", "", text)
        text = text.rstrip(";").strip()
        match = re.match(r"([\w.`]+)\s+as\s+([\w`]+)", text, flags=re.UNICODE)
        if match:
            context.import_aliases[match.group(2).strip("`")] = match.group(1).rsplit(".", 1)[-1].strip("`")
            return
        if "." in text:
            context.imported_simple_names[text.rsplit(".", 1)[-1].strip("`")] = text

    def _record_kotlin_type_alias(self, node, context: "TraversalContext") -> None:
        """``typealias Bill = Money`` / ``typealias Bill = com.x.Money<T>``.

        Map the alias to the aliased simple type name in ``import_aliases``
        so constructor calls and receiver chains resolve consistently.
        """
        text = self._slice_bytes(
            context.content_bytes, node.start_byte, node.end_byte
        ).strip()
        match = re.match(
            r"typealias\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*=\s*([A-Za-z_][\w.]*)",
            text,
        )
        if not match:
            return
        alias = match.group(1)
        target = match.group(2).rsplit(".", 1)[-1]
        context.import_aliases[alias] = context.import_aliases.get(target, target)

    def _simple_kotlin_type(self, raw: Optional[str]) -> Optional[str]:
        if not raw:
            return None
        text = raw.strip().rstrip("?").strip()
        text = text.split("<", 1)[0].strip()
        text = text.rsplit(".", 1)[-1].strip()
        if text in ("Unit", "Int", "Long", "String", "Boolean", "Double", "Float",
                    "Short", "Byte", "Char", "Any", "Nothing"):
            return None
        if not re.match(r'^[A-Za-z_]\w*$', text, flags=re.UNICODE):
            return None
        return text

    def _type_node_name(self, node, context: "TraversalContext") -> Optional[str]:
        if node is None:
            return None
        return self._simple_kotlin_type(
            self._slice_bytes(context.content_bytes, node.start_byte, node.end_byte)
        )

    def _kotlin_function_return_type(
        self, node, context: "TraversalContext"
    ) -> Optional[str]:
        """Return the declared ``: Type`` of a ``function_declaration``."""
        seen_params = False
        for child in node.children:
            if child.type == "function_value_parameters":
                seen_params = True
                continue
            if seen_params and child.type == ":":
                continue
            if seen_params and child.type in (
                "user_type", "nullable_type", "type_identifier",
            ):
                return self._type_node_name(child, context)
        return None

    def _kotlin_extension_receiver(
        self, node, context: "TraversalContext"
    ) -> Optional[str]:
        """Receiver type of ``fun Wallet.ext()`` (None for plain functions)."""
        name_node = node.child_by_field_name("name")
        for child in node.children:
            if child is name_node:
                break
            if child.type in ("user_type", "type_identifier"):
                raw = self._slice_bytes(
                    context.content_bytes, child.start_byte, child.end_byte
                ).strip()
                if raw.endswith(".Companion"):
                    # ``fun Wallet.Companion.make()``: the call target is
                    # ``Wallet.make``.
                    return self._simple_kotlin_type(raw[: -len(".Companion")])
                return self._type_node_name(child, context)
        return None

    def _record_kotlin_return_type(
        self, context: "TraversalContext", key: str, return_type: str
    ) -> None:
        existing = context.function_return_types.get(key)
        if existing and existing != return_type:
            context.function_return_conflicts.add(key)
            return
        context.function_return_types[key] = return_type

    def _kotlin_return_type_of(
        self, context: "TraversalContext", key: str
    ) -> Optional[str]:
        if key in context.function_return_conflicts:
            return None
        return context.function_return_types.get(key)

    def _collect_kotlin_ctor_params(self, node, context: "TraversalContext") -> Dict[str, str]:
        params: Dict[str, str] = {}
        for child in node.children:
            if child.type == "primary_constructor":
                for sub in child.children:
                    if sub.type == "class_parameters":
                        for param in sub.children:
                            if param.type != "class_parameter":
                                continue
                            type_node = None
                            name = None
                            for pchild in param.named_children:
                                if pchild.type in ("user_type", "nullable_type", "type_identifier"):
                                    type_node = pchild
                                elif pchild.type in ("identifier", "simple_identifier") and name is None:
                                    name = self._slice_bytes(
                                        context.content_bytes, pchild.start_byte, pchild.end_byte
                                    )
                            type_name = self._type_node_name(type_node, context)
                            if name and type_name:
                                params[name] = type_name
        return params

    def _collect_kotlin_params(self, node, context: "TraversalContext") -> Dict[str, str]:
        params: Dict[str, str] = {}
        for child in node.children:
            if child.type == "function_value_parameters":
                self._record_kotlin_param_types(child, context, params)
        return params

    def _kotlin_type_parameter_bounds(
        self, node, context: "TraversalContext"
    ) -> Dict[str, str]:
        """Declared upper bounds of ``<T : Wallet>`` known in this file.

        Only single bounds naming a type declared in this file qualify;
        unbounded parameters, generic bounds (``T : Comparable<T>``) and
        unknown names stay untyped.
        """
        bounds: Dict[str, str] = {}
        known = set(context.classes) | set(context.class_supertypes)
        for child in node.children:
            if child.type != "type_parameters":
                continue
            for tp in child.children:
                if tp.type != "type_parameter":
                    continue
                name = None
                bound_types: List[str] = []
                for sub in tp.named_children:
                    if sub.type in ("identifier", "simple_identifier") and name is None:
                        name = self._slice_bytes(
                            context.content_bytes, sub.start_byte, sub.end_byte
                        )
                    elif sub.type in ("user_type", "nullable_type", "type_identifier"):
                        bname = self._type_node_name(sub, context)
                        if bname:
                            bound_types.append(bname)
                if name and len(bound_types) == 1 and bound_types[0] in known:
                    bounds[name] = bound_types[0]
        return bounds

    def _resolve_kotlin_type_parameter(
        self, type_name: str, context: "TraversalContext"
    ) -> str:
        for scope in reversed(context.type_param_bounds_stack):
            if type_name in scope:
                return scope[type_name]
        return type_name

    def _record_kotlin_param_types(
        self, node, context: "TraversalContext", var_types: Dict[str, str]
    ) -> None:
        for param in node.children:
            if param.type != "parameter":
                continue
            name = None
            type_node = None
            for pchild in param.named_children:
                if pchild.type in ("identifier", "simple_identifier"):
                    if name is None:
                        name = self._slice_bytes(
                            context.content_bytes, pchild.start_byte, pchild.end_byte
                        )
                elif pchild.type in ("user_type", "nullable_type", "type_identifier"):
                    type_node = pchild
            type_name = self._type_node_name(type_node, context)
            if name and type_name:
                var_types[name] = self._resolve_kotlin_type_parameter(
                    type_name, context
                )
            # Collection parameters (`items: List<Wallet>`) yield their
            # element type for `items[0]` / `for (x in items)`.
            if name and type_node is not None:
                elem = self._kotlin_collection_element_type(type_node, context)
                if elem:
                    context.container_elements[name] = elem

    def _kotlin_collection_element_type(
        self, node, context: "TraversalContext"
    ) -> Optional[str]:
        """Element/value type of ``List<T>`` / ``Array<T>`` / ``Map<K, V>``."""
        raw = self._slice_bytes(
            context.content_bytes, node.start_byte, node.end_byte
        ).strip().rstrip("?").strip()
        if "<" not in raw or ">" not in raw:
            return None
        base = raw.split("<", 1)[0].strip().rsplit(".", 1)[-1]
        inner = raw.split("<", 1)[1].rsplit(">", 1)[0]
        args = [a.strip() for a in inner.split(",") if a.strip()]
        if not args:
            return None
        if base in ("Map", "MutableMap", "HashMap", "LinkedHashMap"):
            arg = args[-1]
        else:
            arg = args[0]
        arg = arg.rstrip("?").strip()
        if "<" in arg:
            # Nested generic (`List<List<Wallet>>`): element type is a
            # container, not a class — do not guess.
            return None
        return self._simple_kotlin_type(arg)

    def _record_kotlin_property(
        self,
        node,
        context: "TraversalContext",
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> None:
        cb = context.content_bytes
        var_decl = None
        value_node = None
        for child in node.named_children:
            if child.type == "variable_declaration":
                var_decl = child
            elif child.type not in ("modifiers",):
                value_node = child
        if var_decl is None:
            return
        name = None
        type_node = None
        for child in var_decl.named_children:
            if child.type in ("identifier", "simple_identifier") and name is None:
                name = self._slice_bytes(cb, child.start_byte, child.end_byte)
            elif child.type in ("user_type", "nullable_type", "type_identifier"):
                type_node = child
        if not name:
            return
        if type_node is not None:
            elem = self._kotlin_collection_element_type(type_node, context)
            if elem:
                context.container_elements[name] = elem
        inferred = self._type_node_name(type_node, context)
        if not inferred:
            inferred = self._infer_kotlin_expr_type(value_node, context, current_class, var_types)
        if inferred:
            if current_class:
                context.class_fields.setdefault(current_class, {})[name] = inferred
            else:
                var_types[name] = inferred

    def _kotlin_supertypes(self, node, context: "TraversalContext") -> List[str]:
        supers: List[str] = []
        for child in node.children:
            if child.type == "delegation_specifiers":
                for spec in child.children:
                    for sub in spec.named_children:
                        if sub.type == "constructor_invocation":
                            for n in sub.named_children:
                                if n.type == "user_type":
                                    name = self._type_node_name(n, context)
                                    if name:
                                        supers.append(name)
                                    break
                        elif sub.type == "user_type":
                            name = self._type_node_name(sub, context)
                            if name:
                                supers.append(name)
        return supers

    def _infer_kotlin_expr_type(
        self,
        node,
        context: "TraversalContext",
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        if node is None:
            return None
        cb = context.content_bytes
        if node.type == "call_expression":
            callee = self._get_call_expression_callee(node)
            if callee is not None and callee.type in ("identifier", "simple_identifier"):
                raw = self._slice_bytes(cb, callee.start_byte, callee.end_byte)
                # Constructor call `Service()` types as Service.
                if raw[:1].isupper():
                    return context.import_aliases.get(raw, raw)
                if current_class:
                    ret = self._kotlin_return_type_of(
                        context, f"{current_class}.{raw}"
                    )
                    if ret:
                        return context.import_aliases.get(ret, ret)
                ret = self._kotlin_return_type_of(context, raw)
                if ret:
                    return context.import_aliases.get(ret, ret)
                if raw[:1].islower():
                    # Cross-file free function: defer to the builder's
                    # stored-signature return chain.
                    return f"__chain__:{raw}"
                return None
            if callee is not None and callee.type == "navigation_expression":
                chain = self._kotlin_navigation_chain(callee, context)
                return self._resolve_kotlin_call_return_type(
                    chain, context, current_class, var_types
                )
            return None
        if node.type == "identifier":
            name = self._slice_bytes(cb, node.start_byte, node.end_byte)
            if name in var_types:
                return var_types[name]
            if current_class:
                fields = context.class_fields.get(current_class) or {}
                if name in fields:
                    return fields[name]
            if name in context.import_aliases:
                return context.import_aliases[name]
            return None
        if node.type == "index_expression":
            # `items[0]` -> element type of a `List<Wallet>` parameter.
            base = node.named_children[0] if node.named_children else None
            if base is not None and base.type in ("identifier", "simple_identifier"):
                base_name = self._slice_bytes(cb, base.start_byte, base.end_byte)
                elem = context.container_elements.get(base_name)
                if elem:
                    return context.import_aliases.get(elem, elem)
            return None
        if node.type == "navigation_expression":
            chain = self._kotlin_navigation_chain(node, context)
            if not chain:
                return None
            return self._resolve_kotlin_receiver_from_chain(chain, context, current_class, var_types)
        return None

    def _kotlin_navigation_chain(self, node, context: "TraversalContext") -> List[Tuple[str, str]]:
        """Flatten a navigation_expression into (node_type, text) segments."""
        parts: List[Tuple[str, str]] = []
        current = node
        while current is not None and current.type == "navigation_expression":
            children = current.named_children
            if len(children) < 2:
                break
            current = children[0]
            tail = children[-1]
            parts.append((tail.type, self._slice_bytes(
                context.content_bytes, tail.start_byte, tail.end_byte
            ).strip()))
        if current is not None:
            parts.append((current.type, self._slice_bytes(
                context.content_bytes, current.start_byte, current.end_byte
            ).strip()))
        parts.reverse()
        return parts

    def _resolve_kotlin_call_return_type(
        self,
        chain: List[Tuple[str, str]],
        context: "TraversalContext",
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Return type of a call chain such as ``w.ext()`` / ``make()``.

        Resolves the receiver type, looks up the callee's declared return
        type in ``context.function_return_types`` and maps aliases. Unknown or
        conflicting return types yield None (no guessing).
        """
        if not chain:
            return None
        last_type, last_text = chain[-1]
        if last_type not in ("identifier", "simple_identifier"):
            return None
        member = last_text
        if len(chain) == 1:
            # Bare call `make()` (top-level function or own method).
            if current_class:
                ret = self._kotlin_return_type_of(
                    context, f"{current_class}.{member}"
                )
                if ret:
                    return context.import_aliases.get(ret, ret)
            ret = self._kotlin_return_type_of(context, member)
            if ret:
                return context.import_aliases.get(ret, ret)
            return None
        receiver_type = self._resolve_kotlin_receiver_from_chain(
            chain[:-1], context, current_class, var_types
        )
        if not receiver_type:
            return None
        if "." in receiver_type:
            receiver_type = receiver_type.rsplit(".", 1)[-1]
        ret = self._kotlin_return_type_of(context, f"{receiver_type}.{member}")
        if ret:
            return context.import_aliases.get(ret, ret)
        # Cross-file extension/member: the receiver type is known in this
        # file but the callee's return type is not. Defer to the builder's
        # stored-signature chain: it resolves the receiver-qualified callee
        # (or the unique same-name function) and reads its return type.
        if receiver_type[:1].isupper():
            return f"__chain__:{receiver_type}.{member}"
        return None

    def _resolve_kotlin_receiver_from_chain(
        self,
        chain: List[Tuple[str, str]],
        context: "TraversalContext",
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        if not chain:
            return None
        base_type, base_text = chain[0]
        if base_type in ("this_expression", "this"):
            resolved: Optional[str] = current_class
        elif base_type == "super_expression":
            supers = context.class_supertypes.get(current_class or "", [])
            resolved = supers[0] if supers else None
        elif base_type == "call_expression":
            # `Service().charge()` or `make().charge()`; a collection
            # accessor call (`list.first()`, `list.get(0)`) yields the
            # container's element type.
            member = None
            receiver_name = None
            resolved = None
            if base_text.endswith(")") and "(" in base_text:
                head = base_text.split("(", 1)[0].strip()
                if "." in head:
                    receiver_name, member = head.rsplit(".", 1)
                    receiver_name = receiver_name.strip()
                    member = member.strip()
                elif head and head[:1].isupper():
                    resolved = context.import_aliases.get(head, head)
                elif head:
                    if current_class:
                        resolved = self._kotlin_return_type_of(
                            context, f"{current_class}.{head}"
                        )
                    if not resolved:
                        resolved = self._kotlin_return_type_of(context, head)
                if not resolved and not receiver_name and head[:1].islower():
                    resolved = f"__chain__:{head}"
                if not resolved and receiver_name:
                    owner = None
                    if receiver_name == "this":
                        owner = current_class
                    elif receiver_name in var_types:
                        owner = var_types[receiver_name]
                    elif receiver_name in context.import_aliases:
                        owner = context.import_aliases[receiver_name]
                    elif receiver_name in (context.class_fields.get(current_class or "") or {}):
                        owner = context.class_fields[current_class or ""][receiver_name]
                    elif receiver_name[:1].isupper():
                        owner = receiver_name
                    if owner:
                        resolved = self._kotlin_return_type_of(
                            context, f"{owner}.{member}"
                        )
                        if (
                            not resolved
                            and member
                            and owner[:1].isupper()
                            and not (
                                member in _KOTLIN_ELEMENT_ACCESSORS
                                and owner in _KOTLIN_CONTAINER_TYPES
                            )
                        ):
                            # Cross-file extension/member: defer to the
                            # builder's stored-signature return chain.
                            resolved = f"__chain__:{owner}.{member}"
            if (
                not resolved
                and receiver_name
                and member in _KOTLIN_ELEMENT_ACCESSORS
            ):
                elem = context.container_elements.get(receiver_name)
                resolved = (
                    context.import_aliases.get(elem, elem) if elem else None
                )
        else:
            name = base_text
            if base_type == "index_expression":
                # `wallets[0]` / `items[0]` -> element type of the container.
                container_name = name.split("[", 1)[0].strip()
                elem = context.container_elements.get(container_name)
                resolved = context.import_aliases.get(elem, elem) if elem else None
            elif name in var_types:
                resolved = var_types[name]
            elif name in context.import_aliases:
                resolved = context.import_aliases[name]
            elif name[:1].isupper():
                resolved = name
            elif current_class and name in (context.class_fields.get(current_class) or {}):
                resolved = context.class_fields[current_class][name]
            else:
                resolved = None
            if resolved:
                resolved = context.import_aliases.get(resolved, resolved)
        for idx, (seg_type, seg_text) in enumerate(chain[1:], start=1):
            if not resolved:
                return None
            if seg_type in ("identifier", "simple_identifier"):
                if resolved.startswith("__chain__:"):
                    resolved = f"{resolved}|{seg_text}"
                    continue
                if (
                    seg_text in _KOTLIN_ELEMENT_ACCESSORS
                    and resolved in _KOTLIN_CONTAINER_TYPES
                ):
                    # `list.first()` / `map.get(k)` on a typed container
                    # yields the element type recorded for that container.
                    prev_name = chain[idx - 1][1]
                    elem = context.container_elements.get(prev_name)
                    resolved = (
                        context.import_aliases.get(elem, elem) if elem else None
                    )
                    continue
                fields = context.class_fields.get(resolved) or {}
                resolved = fields.get(seg_text)
            else:
                return None
        return resolved

    def _kotlin_scope_call_info(
        self,
        node,
        context: "TraversalContext",
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[Tuple[object, Optional[str], str]]:
        """Detect Kotlin scope functions and return (lambda, receiver_type, style).

        Handles ``with(x) { ... }`` and ``x.apply/also/run/let/takeIf/takeUnless { ... }``.
        ``style`` is ``"this"`` when the lambda body exposes the receiver as
        ``this`` (with/apply/run) and ``"it"`` when it is exposed as ``it``.
        """
        lambda_node = None
        for child in node.named_children:
            if child.type in ("annotated_lambda", "lambda_literal"):
                lambda_node = child
                break
        if lambda_node is None:
            return None

        callee = self._get_call_expression_callee(node)
        if callee is None:
            return None
        cb = context.content_bytes

        if callee.type == "navigation_expression":
            chain = self._kotlin_navigation_chain(callee, context)
            if len(chain) < 2:
                return None
            member = chain[-1][1]
            if member in ("forEach", "map", "filter", "filterNot", "any", "all",
                          "find", "first", "firstOrNull", "last", "onEach"):
                # Collection element lambdas: `items.forEach { it.pay() }`
                # binds `it` to the element type of `List<Wallet>`.
                base_type, base_text = chain[0]
                if base_type in ("identifier", "simple_identifier"):
                    elem = context.container_elements.get(base_text)
                    if elem:
                        return lambda_node, context.import_aliases.get(elem, elem), "it"
                return None
            if member not in ("apply", "also", "let", "run", "takeIf", "takeUnless"):
                return None
            receiver_type = self._resolve_kotlin_receiver_from_chain(
                chain[:-1], context, current_class, var_types
            )
            style = "this" if member in ("apply", "run") else "it"
            return lambda_node, receiver_type, style

        if callee.type == "call_expression":
            inner_callee = self._get_call_expression_callee(callee)
            if inner_callee is None or inner_callee.type not in ("identifier", "simple_identifier"):
                return None
            name = self._slice_bytes(cb, inner_callee.start_byte, inner_callee.end_byte).strip()
            if name != "with":
                return None
            receiver_type = self._kotlin_scope_receiver_arg_type(
                callee, context, current_class, var_types
            )
            return lambda_node, receiver_type, "this"

        return None

    def _kotlin_scope_receiver_arg_type(
        self,
        call_node,
        context: "TraversalContext",
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Infer the receiver type of ``with(receiver) { ... }``."""
        for child in call_node.named_children:
            if child.type not in ("value_arguments", "type_arguments"):
                continue
            if child.type == "type_arguments":
                continue
            arg_node = None
            for arg in child.named_children:
                if arg.type == "value_argument":
                    named = arg.named_children
                    arg_node = named[0] if named else None
                    break
                if arg.type not in ("(", ")"):
                    arg_node = arg
                    break
            if arg_node is None:
                return None
            return self._infer_kotlin_expr_type(
                arg_node, context, current_class, var_types
            )
        return None

    def _active_kotlin_scope(
        self, context: "TraversalContext", position: int
    ) -> Optional[Tuple[Optional[str], str]]:
        for start, end, receiver_type, style in reversed(context.kotlin_scope_receivers):
            if start <= position < end:
                return receiver_type, style
        return None

    def _resolve_kotlin_call_targets(
        self,
        node,
        context: "TraversalContext",
        current_class: Optional[str],
        caller: str,
        var_types: Dict[str, str],
    ) -> List[str]:
        callee = self._get_call_expression_callee(node)
        if callee is None:
            return []
        cb = context.content_bytes

        if callee.type in ("identifier", "simple_identifier"):
            name = self._slice_bytes(cb, callee.start_byte, callee.end_byte).strip()
            if not name:
                return []
            if name == "with":
                # Kotlin stdlib scope function, never a callable symbol.
                return []
            if name in {"_", "as", "else", "for", "fun", "if", "in", "is", "override",
                        "return", "val", "var", "when", "while"}:
                return []
            if name[:1].isupper():
                # Constructor/type reference (e.g. `Service()`).
                mapped = context.import_aliases.get(name, name)
                return [mapped]
            scope = self._active_kotlin_scope(context, node.start_byte)
            if scope is not None and scope[1] == "this":
                receiver_type = scope[0]
                if receiver_type:
                    if "." in receiver_type:
                        receiver_type = receiver_type.rsplit(".", 1)[-1]
                    return [f"{receiver_type}.{name}"]
                # Unknown receiver: cannot resolve unqualified members.
                return []
            # Aliased top-level import: ``import a.charge as pay``.
            if name in context.import_aliases:
                return [context.import_aliases[name]]
            if current_class:
                own_methods = context.class_methods.get(current_class) or set()
                if name in own_methods:
                    return [f"{current_class}.{name}"]
                context.unqualified_calls.add((caller, current_class, name))
                return []
            return [name]

        if callee.type == "navigation_expression":
            chain = self._kotlin_navigation_chain(callee, context)
            if len(chain) < 2:
                return []
            member = chain[-1][1]
            if member in ("apply", "also", "let", "run", "takeIf", "takeUnless"):
                has_lambda = any(
                    child.type in ("annotated_lambda", "lambda_literal")
                    for child in node.named_children
                )
                if has_lambda:
                    # Kotlin stdlib scope function; never emit Type.scopeName.
                    return []
            base_type, base_text = chain[0]
            if base_type in ("this_expression", "this") and len(chain) == 2:
                scope = self._active_kotlin_scope(context, node.start_byte)
                if scope is not None and scope[1] == "this":
                    if scope[0]:
                        return [f"{scope[0].rsplit('.', 1)[-1]}.{member}"]
                    return []
                if current_class:
                    context.this_calls.add((caller, current_class, member))
                    return []
                return []
            if base_type == "super_expression":
                supers = context.class_supertypes.get(current_class or "", [])
                if supers:
                    return [f"{supers[0]}.{member}"]
                return []
            receiver_type = self._resolve_kotlin_receiver_from_chain(
                chain[:-1], context, current_class, var_types
            )
            if receiver_type:
                if receiver_type.startswith("__chain__:"):
                    return [f"{receiver_type}|{member}"]
                if (
                    member in _KOTLIN_ELEMENT_ACCESSORS
                    and receiver_type in _KOTLIN_CONTAINER_TYPES
                ):
                    # Kotlin stdlib collection accessor on a typed container
                    # (e.g. `list.first()` / `map.get(k)`): not a project
                    # symbol call, so no pending record.
                    return []
                if "." in receiver_type:
                    receiver_type = receiver_type.rsplit(".", 1)[-1]
                return [f"{receiver_type}.{member}"]
            # Static/object receiver like `Registry.get()` or `Foo::bar`:
            if len(chain) == 2 and base_text[:1].isupper():
                mapped = context.import_aliases.get(base_text, base_text)
                return [f"{mapped.rsplit('.', 1)[-1]}.{member}"]
            # Unknown receiver: do not emit a bare member name (it would
            # suffix-match an unrelated class).
            suffix = f".{member}"
            matches = [
                name for name, sid in context.symbol_lookup.items()
                if name.endswith(suffix)
                and context.symbols.get(sid) is not None
                and context.symbols[sid].type in ("method", "function")
            ]
            if len(matches) == 1:
                return [matches[0]]
            if len(matches) == 0 and "." in (base_text or ""):
                # e.g. `com.example.PricingService.create()` -> qualify.
                prefix = base_text.rsplit(".", 1)[-1]
                if prefix[:1].isupper():
                    return [f"{prefix}.{member}"]
            return []

        return []

    def _finalize_pending_calls(self, context: "TraversalContext") -> None:
        """Resolve this/unqualified calls after class methods are known."""
        def resolve_in_class(caller_class: str, member: str, explicit_this: bool) -> Optional[str]:
            if member in (context.class_methods.get(caller_class) or set()):
                return f"{caller_class.rsplit('.', 1)[-1]}.{member}"
            supers = context.class_supertypes.get(caller_class) or []
            if supers:
                return f"{supers[0].rsplit('.', 1)[-1]}.{member}"
            if explicit_this:
                return f"{caller_class.rsplit('.', 1)[-1]}.{member}"
            return None

        deferred_callers = {
            caller for caller, _cls, _m in (
                context.this_calls | context.unqualified_calls
            )
        }
        normalized: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()

        def emit(caller: str, target: str) -> None:
            key = (caller, target)
            if key not in seen:
                seen.add(key)
                normalized.append(key)

        for caller, called in context.pending_calls:
            if "." not in called and caller in deferred_callers:
                continue
            emit(caller, called)

        for caller, caller_class, member in context.this_calls:
            target = resolve_in_class(caller_class, member, True)
            if target:
                emit(caller, target)
        for caller, caller_class, member in context.unqualified_calls:
            target = resolve_in_class(caller_class, member, False)
            if target:
                emit(caller, target)
            elif not caller_class:
                emit(caller, member)
        context.pending_calls[:] = normalized
        context.pending_call_set.clear()
        context.pending_call_set.update(seen)

    @staticmethod
    def _qualified_symbol_name(symbol_id: str) -> Optional[str]:
        if not symbol_id or "::" not in symbol_id:
            return None
        return symbol_id.split("::", 1)[1] or None

    def _get_kotlin_type_name(self, node, content: str) -> Optional[str]:
        for child in node.children:
            if child.type in {"type_identifier", "simple_identifier", "identifier"}:
                return self._clean_identifier(self._slice_bytes(content, child.start_byte, child.end_byte))
        return None

    def _get_kotlin_function_name(self, node, context: "TraversalContext") -> Optional[str]:
        # Prefer AST field navigation (fast path).
        try:
            name_node = node.child_by_field_name("name")
        except Exception:
            name_node = None

        expected_from_line: Optional[str] = None
        if 0 <= node.start_point[0] < len(context.lines):
            expected_from_line = self._extract_fun_name_from_line(context.lines[node.start_point[0]])

        if name_node is not None:
            raw = self._slice_bytes(context.content_bytes, name_node.start_byte, name_node.end_byte)
            cleaned = self._clean_identifier(raw)
            if cleaned:
                if expected_from_line and expected_from_line != cleaned:
                    return expected_from_line
                if expected_from_line:
                    return cleaned
                if self._identifier_is_plausible_in_declaration_line(node, context, cleaned):
                    return cleaned

        # Fallback (rare): derive from the declaration line/header when the tree is malformed.
        if expected_from_line:
            return expected_from_line

        # Tree-sitter offsets index ``context.content_bytes``; slicing
        # the decoded ``str`` here corrupts the header whenever the file
        # has non-ASCII content before this node.
        header = self._slice_bytes(
            context.content_bytes, node.start_byte, node.end_byte,
        ).split("\n", 1)[0]
        expected_from_header = self._extract_fun_name_from_line(header)
        if expected_from_header:
            return expected_from_header
        return None

    def _kotlin_declaration_line(self, node, context: "TraversalContext") -> int:
        """1-based line of the declaration keyword, skipping leading annotations."""
        start_line = node.start_point[0]
        end_line = min(node.end_point[0], len(context.lines) - 1)
        for index in range(start_line, end_line + 1):
            stripped = context.lines[index].strip()
            if not stripped or stripped.startswith("@"):
                continue
            return index + 1
        return start_line + 1

    def _kotlin_declaration_signature(self, node, context: "TraversalContext", line_number: int) -> str:
        index = line_number - 1
        if 0 <= index < len(context.lines):
            return context.lines[index].strip()
        return ""

    def _get_kotlin_function_signature(self, node, context: "TraversalContext", line_number: Optional[int] = None) -> str:
        if line_number is not None:
            index = line_number - 1
            if 0 <= index < len(context.lines):
                return context.lines[index].strip()
        if 0 <= node.start_point[0] < len(context.lines):
            return context.lines[node.start_point[0]].strip()
        snippet = self._slice_bytes(
            context.content_bytes, node.start_byte, node.end_byte,
        )
        return snippet.split("\n", 1)[0].strip()

    def _extract_kotlin_package_from_node(self, node, content_bytes: bytes) -> Optional[str]:
        text = self._slice_bytes(content_bytes, node.start_byte, node.end_byte).strip()
        match = re.match(r"package\s+([\w.]+)", text, flags=re.UNICODE)
        return match.group(1) if match else None

    def _extract_kotlin_import_from_node(self, node, content: str) -> Optional[str]:
        text = self._slice_bytes(content, node.start_byte, node.end_byte).strip()
        if not text.startswith("import"):
            return None
        text = text[len("import") :].strip()
        # Drop alias: "import a.b.C as D"
        text = re.split(r"\s+as\s+", text, maxsplit=1)[0].strip()
        return text or None

    def _extract_kotlin_package_fallback(self, content: str) -> Optional[str]:
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("package "):
                # ``\w`` is Unicode-aware in Python regex so this accepts
                # non-ASCII package segments (e.g. ``com.örnek.service``).
                match = re.match(r"package\s+([\w.]+)", stripped, flags=re.UNICODE)
                return match.group(1) if match else None
            if stripped.startswith("@file:") or stripped.startswith(("import ", "//", "/*", "*")):
                # File-level annotations and imports may precede `package`.
                continue
            if stripped:
                # Stop scanning once code starts.
                break
        return None

    def _extract_kotlin_imports_fallback(self, content: str) -> List[str]:
        results: List[str] = []
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("import "):
                value = stripped[len("import") :].strip()
                value = re.split(r"\s+as\s+", value, maxsplit=1)[0].strip()
                if value:
                    results.append(value)
                continue
            if stripped.startswith("package ") or stripped.startswith("@file:"):
                continue
            if stripped and not stripped.startswith(("//", "/*", "*")):
                # Stop scanning once code starts.
                break
        # Preserve order, remove duplicates
        deduped: List[str] = []
        seen: Set[str] = set()
        for item in results:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return deduped

    def _get_called_function_name(self, node, content: str) -> Optional[str]:
        callee_node = self._get_call_expression_callee(node)
        if callee_node is None:
            return None

        identifiers = self._collect_identifiers_from_callee(callee_node, content)
        if not identifiers:
            return None

        called = self._normalize_called_identifier(identifiers)
        if called in {"_", "as", "else", "for", "fun", "if", "in", "is", "override", "return", "val", "var", "when", "while"}:
            return None
        return called

    def _clean_identifier(self, raw: str) -> Optional[str]:
        if not raw:
            return None
        cleaned = raw.strip()
        # Strip at the first non-identifier character. ``\w`` matches
        # Unicode letters/digits/underscore by default in Python regex,
        # which is required because Kotlin (like Java) allows Unicode
        # identifiers. The previous ``[A-Za-z0-9_]+`` pattern silently
        # truncated names like ``Günlükçü`` at the first non-ASCII byte.
        cleaned = re.split(r"[^\w]+", cleaned, maxsplit=1, flags=re.UNICODE)[0]
        return cleaned or None

    def _identifier_is_plausible_in_declaration_line(
        self,
        node,
        context: "TraversalContext",
        identifier: str,
    ) -> bool:
        if not (0 <= node.start_point[0] < len(context.lines)):
            return True
        line_text = context.lines[node.start_point[0]]
        if "fun" not in line_text:
            return True
        fun_index = line_text.find("fun")
        name_index = line_text.find(identifier)
        return name_index != -1 and name_index > fun_index

    def _get_call_expression_callee(self, call_node):
        # Kotlin call_expression named children typically look like:
        # - identifier + value_arguments
        # - navigation_expression + value_arguments
        # Prefer the first named child that isn't the arguments/suffix.
        for child in getattr(call_node, "named_children", []) or []:
            if child.type in {"value_arguments", "lambda_literal", "type_arguments"}:
                continue
            return child
        return None

    def _collect_identifiers_from_callee(self, node, content: str) -> List[str]:
        # Walk the callee subtree left-to-right and collect only identifier-ish nodes.
        identifiers: List[str] = []
        stack: List = [(node, 0)]

        content_bytes = content if isinstance(content, (bytes, bytearray)) else content.encode("utf8")
        while stack:
            current, child_index = stack.pop()
            if child_index == 0 and current.type in {"identifier", "simple_identifier", "type_identifier"}:
                raw = self._extract_word_token_bytes(content_bytes, current.start_byte, current.end_byte)
                cleaned = self._clean_identifier(raw.decode("utf8", errors="ignore"))
                if cleaned:
                    identifiers.append(cleaned)
                continue

            children = getattr(current, "named_children", None)
            if children is None:
                children = []

            if child_index < len(children):
                stack.append((current, child_index + 1))
                stack.append((children[child_index], 0))

        return identifiers

    def _normalize_called_identifier(self, identifiers: List[str]) -> str:
        # Prefer either "Type.method" (static/companion-like) or "method".
        if len(identifiers) == 1:
            return identifiers[0]
        if identifiers[-2][:1].isupper():
            return f"{identifiers[-2]}.{identifiers[-1]}"
        return identifiers[-1]

    def _extract_fun_name_from_line(self, line_text: str) -> Optional[str]:
        text = line_text.strip()
        fun_index = text.find("fun")
        if fun_index == -1:
            return None

        i = fun_index + 3
        while i < len(text) and text[i].isspace():
            i += 1

        # Skip type parameters: fun <T> name(...)
        if i < len(text) and text[i] == "<":
            depth = 0
            while i < len(text):
                ch = text[i]
                if ch == "<":
                    depth += 1
                elif ch == ">":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            while i < len(text) and text[i].isspace():
                i += 1

        # Backticked identifiers: fun `when`(...)
        if i < len(text) and text[i] == "`":
            i += 1
            end = text.find("`", i)
            if end != -1:
                return text[i:end]
            return None

        start = i
        while i < len(text) and (text[i].isalnum() or text[i] == "_"):
            i += 1
        # Extension function: `fun String.shout(...)` /
        # `fun Wallet.Companion.make(...)` — the declared name is the last
        # segment before `(`, skipping the receiver type path.
        while i < len(text) and text[i] == ".":
            i += 1
            start = i
            while i < len(text) and (text[i].isalnum() or text[i] == "_"):
                i += 1
        name = text[start:i]
        return name or None

    def _extract_word_token_bytes(self, content_bytes: bytes, start: int, end: int) -> bytes:
        # Some malformed trees yield truncated identifier spans; extend to word boundaries.
        start = max(0, min(start, len(content_bytes)))
        end = max(0, min(end, len(content_bytes)))
        if end < start:
            start, end = end, start

        while start > 0 and (
            chr(content_bytes[start - 1]).isalnum() or content_bytes[start - 1] == ord("_")
        ):
            start -= 1
        while end < len(content_bytes) and (
            chr(content_bytes[end]).isalnum() or content_bytes[end] == ord("_")
        ):
            end += 1
        return content_bytes[start:end]

    def _slice_bytes(self, content_or_bytes, start: int, end: int) -> str:
        data = content_or_bytes if isinstance(content_or_bytes, (bytes, bytearray)) else content_or_bytes.encode("utf8")
        start = max(0, min(start, len(data)))
        end = max(0, min(end, len(data)))
        if end < start:
            start, end = end, start
        return data[start:end].decode("utf8", errors="ignore")


class TraversalContext:
    """Context object to pass state during single-pass traversal."""

    def __init__(
        self,
        content: str,
        content_bytes: bytes,
        lines: List[str],
        file_path: str,
        symbols: Dict[str, SymbolInfo],
        functions: List[str],
        classes: List[str],
        imports: List[str],
        symbol_lookup: Dict[str, str],
        pending_calls: List[Tuple[str, str]],
        pending_call_set: Set[Tuple[str, str]],
    ):
        self.content = content
        self.content_bytes = content_bytes
        self.lines = lines
        self.file_path = file_path
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.symbol_lookup = symbol_lookup
        self.pending_calls = pending_calls
        self.pending_call_set = pending_call_set
        self.package: Optional[str] = None
        # Type inference/call resolution state.
        self.class_fields: Dict[str, Dict[str, str]] = {}
        self.class_methods: Dict[str, Set[str]] = {}
        self.class_supertypes: Dict[str, List[str]] = {}
        self.import_aliases: Dict[str, str] = {}
        self.imported_simple_names: Dict[str, str] = {}
        self.this_calls: Set[Tuple[str, str, str]] = set()
        self.unqualified_calls: Set[Tuple[str, str, str]] = set()
        self.kotlin_scope_receivers: List[Tuple[int, int, Optional[str], str]] = []
        # Container parameter/property name -> element type (`items: List<Wallet>`).
        self.container_elements: Dict[str, str] = {}
        # Function/method/extension return types keyed by unambiguous name:
        # `name` (top-level), `Class.name`, `Receiver.ext`.
        self.function_return_types: Dict[str, str] = {}
        self.function_return_conflicts: Set[str] = set()
        # Generic type-parameter bounds in scope: [{"T": "Wallet"}, ...]
        # (class scope pushed first, function scope on top).
        self.type_param_bounds_stack: List[Dict[str, str]] = []
