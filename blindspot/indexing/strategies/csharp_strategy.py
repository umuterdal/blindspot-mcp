"""
C# parsing strategy using tree-sitter with single-pass traversal.
"""

import logging
import re
import threading
from typing import Dict, List, Tuple, Optional, Set

import tree_sitter
from tree_sitter_c_sharp import language

from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo


logger = logging.getLogger(__name__)


class TraversalContext:
    """Lightweight traversal context to keep state in a single pass."""

    def __init__(
        self,
        content: str,
        content_bytes: bytes,
        file_path: str,
        symbols: Dict[str, SymbolInfo],
        functions: List[str],
        classes: List[str],
        imports: List[str],
        symbol_lookup: Dict[str, str],
    ):
        self.content = content
        self.content_bytes = content_bytes
        self.file_path = file_path
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.symbol_lookup = symbol_lookup
        self.pending_calls: List[Tuple[str, str]] = []
        self.pending_call_set: Set[Tuple[str, str]] = set()
        self.last_namespace: Optional[str] = None
        self.global_namespace_parts: List[str] = []
        # Receiver type inference state (per file).
        self.class_fields: Dict[str, Dict[str, str]] = {}
        self.class_methods: Dict[str, Set[str]] = {}
        self.class_bases: Dict[str, str] = {}
        self.type_aliases: Dict[str, str] = {}
        self.static_using_types: List[str] = []
        # method_return_types[(SimpleDeclaringType, MethodName)] = SimpleReturnType
        self.method_return_types: Dict[Tuple[Optional[str], str], str] = {}
        # Element type for generic/array returns: ``List<Money> MakeAll()``
        # -> ``Money`` (used for ``var x = MakeAll(); x[0]``).
        self.method_element_types: Dict[Tuple[Optional[str], str], str] = {}
        # Element type for fields: ``List<Money> _items`` -> ``Money``.
        self.class_field_elements: Dict[Tuple[str, str], str] = {}
        # Type parameter names per generic class: ``App.Box`` -> ``["T"]``.
        self.class_type_params: Dict[str, List[str]] = {}
        # Methods whose declared return type mentions a type parameter:
        # key -> (method_params, class_params, raw_return_type).
        self.generic_return_specs: Dict[
            Tuple[Optional[str], str], Tuple[List[str], List[str], str]
        ] = {}
        # Generic argument text for class fields: ``App.Box._b`` -> ``Box<T>``.
        self.class_field_generics: Dict[Tuple[str, str], str] = {}
        # Method names that have a generic-return spec somewhere.
        self.generic_return_names: Set[str] = set()
        # Names with conflicting unqualified return types (never infer via them).
        self.ambiguous_return_names: Set[str] = set()
        # Deferred resolution buckets for self/unqualified/base calls.
        self.this_calls: Set[Tuple[str, str, str]] = set()
        self.unqualified_calls: Set[Tuple[str, str, str]] = set()
        self.base_calls: Set[Tuple[str, str, str]] = set()


class CSharpParsingStrategy(ParsingStrategy):
    """C# parsing strategy using tree-sitter - single pass optimized."""

    _TYPE_KINDS = {
        "class_declaration": "class",
        "class": "class",
        "struct_declaration": "class",
        "struct": "class",
        "interface_declaration": "interface",
        "enum_declaration": "enum",
        "record_declaration": "class",
        "delegate_declaration": "delegate",
    }
    # BCL collection/map types whose LINQ/CollectionExtensions accessors
    # return the element/value type. These accessors have no in-repo
    # declaration, so they must neither emit pending refs nor break receiver
    # inference for chains like ``items.First().Pay()``.
    _COLLECTION_TYPE_NAMES = frozenset({
        "List", "IList", "IReadOnlyList", "IEnumerable", "ICollection",
        "IReadOnlyCollection", "IQueryable", "HashSet", "ISet",
        "IReadOnlySet", "SortedSet", "Queue", "Stack", "LinkedList",
        "Collection", "ObservableCollection", "ReadOnlyCollection",
        "ReadOnlyObservableCollection", "ConcurrentBag", "ConcurrentQueue",
        "ConcurrentStack", "BlockingCollection", "ImmutableList",
        "ImmutableArray", "ImmutableHashSet", "ImmutableQueue",
        "ImmutableStack", "ImmutableSortedSet", "ArrayList",
    })
    _MAP_TYPE_NAMES = frozenset({
        "Dictionary", "IDictionary", "IReadOnlyDictionary",
        "SortedDictionary", "SortedList", "ConcurrentDictionary",
        "ImmutableDictionary", "ImmutableSortedDictionary",
        "NameValueCollection", "Hashtable", "OrderedDictionary",
    })
    _COLLECTION_ELEMENT_METHODS = frozenset({
        "First", "FirstOrDefault", "Single", "SingleOrDefault",
        "Last", "LastOrDefault", "ElementAt", "ElementAtOrDefault",
    })
    _MAP_VALUE_ELEMENT_METHODS = frozenset({"GetValueOrDefault"})
    _UNKNOWN_TYPE = "__unknown__"

    def __init__(self):
        self.csharp_language = tree_sitter.Language(language())
        self._parser_local = threading.local()

    def _get_parser(self) -> tree_sitter.Parser:
        parser = getattr(self._parser_local, "parser", None)
        if parser is None:
            parser = tree_sitter.Parser(self.csharp_language)
            self._parser_local.parser = parser
        return parser

    def get_language_name(self) -> str:
        return "csharp"

    def get_supported_extensions(self) -> List[str]:
        return [".cs"]

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse C# file using tree-sitter with single-pass optimization."""
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        imports: List[str] = []

        sanitized_content = self._sanitize_content(content)
        content_bytes = sanitized_content.encode("utf8")
        parser = self._get_parser()

        try:
            tree = parser.parse(content_bytes)
        except Exception as exc:  # pragma: no cover - parser errors are rare
            logger.warning(f"Error parsing C# file {file_path}: {exc}")
            file_info = FileInfo(
                language=self.get_language_name(),
                line_count=content.count("\n") + 1,
                symbols={"functions": functions, "classes": classes},
                imports=imports,
            )
            return symbols, file_info

        symbol_lookup: Dict[str, str] = {}
        context = TraversalContext(
            content=sanitized_content,
            content_bytes=content_bytes,
            file_path=file_path,
            symbols=symbols,
            functions=functions,
            classes=classes,
            imports=imports,
            symbol_lookup=symbol_lookup,
        )

        base_namespace = self._extract_file_scoped_namespace(tree, context)
        context.global_namespace_parts = base_namespace
        # Return types must be known before method bodies are walked: a
        # caller declared above its callee (``Run`` calling ``MakeSelf``)
        # otherwise infers nothing for ``var x = MakeSelf()``.
        self._precollect_method_return_types(tree.root_node, context, base_namespace, [])

        self._traverse_node(
            tree.root_node,
            context=context,
            namespace_parts=base_namespace,
            type_stack=[],
            current_function=None,
        )
        self._finalize_pending_calls(context)

        namespace = None
        if context.symbol_lookup:
            # Best-effort: prefer first encountered namespace from imports parsing
            namespace = getattr(context, "last_namespace", None)

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=content.count("\n") + 1,
            symbols={"functions": functions, "classes": classes},
            imports=imports,
            package=namespace,
        )

        if context.pending_calls:
            file_info.pending_calls = context.pending_calls

        return symbols, file_info

    # Traversal helpers -------------------------------------------------
    def _traverse_node(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
        current_function: Optional[str],
        var_types: Optional[Dict[str, str]] = None,
    ) -> None:
        if var_types is None:
            var_types = {}
        if not namespace_parts and context.global_namespace_parts:
            namespace_parts = context.global_namespace_parts

        node_type = node.type

        if node_type == "using_directive":
            import_name = self._extract_using(node, context)
            if import_name and import_name not in context.imports:
                context.imports.append(import_name)
            self._record_csharp_using(node, context)
            return

        if node_type in {"namespace_declaration", "namespace", "file_scoped_namespace_declaration"}:
            ns_name = self._extract_named_child(node, "name", context)
            new_namespace = namespace_parts
            if ns_name:
                ns_clean = self._strip_generics(ns_name)
                if node_type == "file_scoped_namespace_declaration":
                    new_namespace = [seg for seg in ns_clean.split(".") if seg]
                    context.global_namespace_parts = new_namespace
                else:
                    new_namespace = namespace_parts + [ns_clean]
                context.last_namespace = ".".join(new_namespace)

            for child in node.children:
                self._traverse_node(child, context, new_namespace, type_stack, current_function, var_types)
            return

        if node_type in self._TYPE_KINDS:
            type_name = self._extract_named_child(node, "name", context)
            if type_name:
                clean_name = self._strip_generics(type_name)
                full_type_name = self._qualify_name(namespace_parts, type_stack + [clean_name])
                symbol_id = self._create_symbol_id(context.file_path, full_type_name)
                context.symbols[symbol_id] = SymbolInfo(
                    type=self._TYPE_KINDS[node_type],
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                )
                context.symbol_lookup[full_type_name] = symbol_id
                context.symbol_lookup[clean_name] = symbol_id
                context.classes.append(full_type_name)
                context.class_fields.setdefault(full_type_name, {})
                context.class_methods.setdefault(full_type_name, set())
                context.class_type_params[full_type_name] = (
                    self._csharp_type_parameter_names(node, context)
                )
                base_name = self._extract_csharp_base(node, context)
                if base_name:
                    context.class_bases[full_type_name] = base_name
                self._resolve_pending_calls(context)

                for child in node.children:
                    self._traverse_node(
                        child,
                        context,
                        namespace_parts,
                        type_stack + [clean_name],
                        current_function,
                        var_types,
                    )
                return

        if node_type == "method_declaration":
            method_name = self._extract_named_child(node, "name", context)
            if method_name:
                clean_name = self._strip_generics(method_name)
                full_type = self._qualify_name(namespace_parts, type_stack)
                full_name = self._qualify_name(namespace_parts, type_stack + [clean_name])
                symbol_kind = "method" if type_stack else "function"
                symbol_id = self._create_symbol_id(context.file_path, full_name)
                signature = self._extract_signature(node, context)

                context.symbols[symbol_id] = SymbolInfo(
                    type=symbol_kind,
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=signature,
                )

                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup[clean_name] = symbol_id
                if type_stack:
                    context.symbol_lookup[f"{type_stack[-1]}.{clean_name}"] = symbol_id
                if full_type:
                    context.symbol_lookup[f"{full_type}.{clean_name}"] = symbol_id
                    context.class_methods.setdefault(full_type, set()).add(clean_name)

                context.functions.append(full_name)
                self._record_csharp_method_return(node, context, full_type, clean_name)
                self._resolve_pending_calls(context)
                method_vars = self._collect_csharp_params(node, context)
                method_vars.update(var_types)

                for child in node.children:
                    self._traverse_node(
                        child,
                        context,
                        namespace_parts,
                        type_stack,
                        current_function=symbol_id,
                        var_types=method_vars,
                    )
                return

        if node_type in ("field_declaration", "property_declaration") and type_stack:
            self._record_csharp_field(node, context, namespace_parts, type_stack)
            for child in node.children:
                self._traverse_node(
                    child, context, namespace_parts, type_stack, current_function, var_types
                )
            return

        if node_type == "parameter_list":
            self._record_csharp_parameter_types(node, context, var_types)
            for child in node.children:
                self._traverse_node(
                    child, context, namespace_parts, type_stack, current_function, var_types
                )
            return

        if node_type in ("block", "switch_section", "switch_expression_arm"):
            # C# scopes locals and pattern variables to the enclosing block
            # / switch section / switch-expression arm; walk with a copy so
            # they do not leak out.
            scoped_vars = dict(var_types)
            for child in node.children:
                self._traverse_node(
                    child, context, namespace_parts, type_stack, current_function, scoped_vars
                )
            return

        if node_type == "if_statement":
            # Pattern variables from the condition are visible in the
            # condition itself and the consequence, but never in the else
            # branch or after the statement.
            cond_vars = dict(var_types)
            for index, child in enumerate(node.children):
                field = node.field_name_for_child(index)
                branch_vars = cond_vars if field in ("condition", "consequence") else var_types
                self._traverse_node(
                    child, context, namespace_parts, type_stack, current_function, branch_vars
                )
            return

        if node_type == "negated_pattern":
            # ``is not Wallet w`` binds ``w`` only when the value is *not* a
            # Wallet; do not let the declaration leak as a Wallet receiver.
            negated_vars = dict(var_types)
            for child in node.children:
                self._traverse_node(
                    child, context, namespace_parts, type_stack, current_function, negated_vars
                )
            return

        if node_type == "declaration_pattern":
            self._record_csharp_pattern_binding(node, context, var_types)

        if node_type in ("local_declaration_statement", "variable_declaration"):
            if node_type == "local_declaration_statement":
                for child in node.children:
                    self._traverse_node(
                        child, context, namespace_parts, type_stack, current_function, var_types
                    )
                return
            self._record_csharp_local(
                node, context, var_types,
                self._qualify_name(namespace_parts, type_stack),
            )
            for child in node.children:
                self._traverse_node(
                    child, context, namespace_parts, type_stack, current_function, var_types
                )
            return

        if node_type == "assignment_expression" and type_stack:
            self._record_csharp_assignment(node, context, namespace_parts, type_stack, var_types)

        if node_type == "constructor_declaration":
            ctor_name = type_stack[-1] if type_stack else self._extract_named_child(node, "name", context)
            if ctor_name:
                type_name = self._strip_generics(ctor_name)
                full_type = self._qualify_name(namespace_parts, type_stack)
                ctor_full_name = f"{full_type}.#ctor" if full_type else f"{type_name}.#ctor"
                symbol_id = self._create_symbol_id(context.file_path, ctor_full_name)
                signature = self._extract_signature(node, context)

                context.symbols[symbol_id] = SymbolInfo(
                    type="constructor",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=signature,
                )
                context.symbol_lookup[ctor_full_name] = symbol_id
                context.symbol_lookup[f"{type_name}.#ctor"] = symbol_id
                context.symbol_lookup[type_name] = context.symbol_lookup.get(type_name, symbol_id)
                context.functions.append(ctor_full_name)
                self._resolve_pending_calls(context)
                ctor_vars = self._collect_csharp_params(node, context)
                ctor_vars.update(var_types)

                for child in node.children:
                    self._traverse_node(
                        child,
                        context,
                        namespace_parts,
                        type_stack,
                        current_function=symbol_id,
                        var_types=ctor_vars,
                    )
                return

        if node_type == "local_function_statement":
            func_name = self._extract_named_child(node, "name", context)
            if func_name:
                clean_name = self._strip_generics(func_name)
                full_name = self._qualify_name(namespace_parts, type_stack + [clean_name])
                symbol_id = self._create_symbol_id(context.file_path, full_name)
                signature = self._extract_signature(node, context)

                context.symbols[symbol_id] = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=signature,
                )
                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup[clean_name] = symbol_id
                context.functions.append(full_name)
                self._resolve_pending_calls(context)
                local_vars = self._collect_csharp_params(node, context)
                local_vars.update(var_types)

                for child in node.children:
                    self._traverse_node(
                        child,
                        context,
                        namespace_parts,
                        type_stack,
                        current_function=symbol_id,
                        var_types=local_vars,
                    )
                return

        if current_function:
            if node_type == "invocation_expression":
                for called, alt_called in self._resolve_invocation_targets(
                    node, context, namespace_parts, type_stack, var_types, current_function
                ):
                    self._register_call(context, current_function, called, alt_called)
            elif node_type == "object_creation_expression":
                called, alt_called = self._resolve_object_creation_name(node, context, namespace_parts, type_stack)
                self._register_call(context, current_function, called, alt_called)

        for child in node.children:
            self._traverse_node(child, context, namespace_parts, type_stack, current_function, var_types)

    # Extraction utilities ----------------------------------------------
    def _extract_using(self, node, context: TraversalContext) -> Optional[str]:
        text = self._slice_bytes(context.content_bytes, node.start_byte, node.end_byte).strip()
        if not text.startswith("using"):
            return None
        text = text[len("using") :].strip()
        text = re.sub(r"^static\s+", "", text)
        text = text.rstrip(";").strip()
        return text or None

    def _extract_named_child(self, node, field_name: str, context: TraversalContext) -> Optional[str]:
        try:
            name_node = node.child_by_field_name(field_name)
        except Exception:
            name_node = None
        if name_node:
            return self._slice_bytes(context.content_bytes, name_node.start_byte, name_node.end_byte).strip()

        # Fallback: first identifier/generic_name inside the node.
        for child in node.children:
            if child.type in {"identifier", "generic_name", "qualified_name"}:
                return self._slice_bytes(context.content_bytes, child.start_byte, child.end_byte).strip()
        return None

    def _extract_signature(self, node, context: TraversalContext) -> Optional[str]:
        header = self._slice_bytes(context.content_bytes, node.start_byte, node.end_byte)
        if not header:
            return None
        # Trim after first '{' or '=>'
        brace_pos = header.find("{")
        arrow_pos = header.find("=>")
        cut_pos = len(header)
        if brace_pos != -1:
            cut_pos = min(cut_pos, brace_pos)
        if arrow_pos != -1:
            cut_pos = min(cut_pos, arrow_pos)
        header = header[:cut_pos].strip()
        first_line = header.splitlines()[0].strip()
        return first_line or None

    def _resolve_object_creation_name(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        type_node = node.child_by_field_name("type")
        if not type_node:
            return None, None
        raw = self._slice_bytes(context.content_bytes, type_node.start_byte, type_node.end_byte)
        raw = self._strip_generics(raw).strip()
        if not raw:
            return None, None

        segments = [seg for seg in raw.replace(" ", "").split(".") if seg]
        if not segments:
            return None, None

        mapped = context.type_aliases.get(segments[-1])
        if mapped:
            # ``using Bill = App.Billing.Money; new Bill()`` constructs the
            # aliased type; drop the alias qualifier so suffix resolution
            # finds ``Money.#ctor`` / ``Money``.
            segments = [mapped]
        primary = f"{'.'.join(segments)}.#ctor"
        alt = f"{segments[-1]}.#ctor" if len(segments) > 1 else None
        return primary, alt

    def _resolve_invocation_name(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        targets = self._resolve_invocation_targets(node, context, namespace_parts, type_stack, {})
        if not targets:
            return None, None
        primary, alt = targets[0]
        return primary, alt

    def _resolve_invocation_targets(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
        var_types: Dict[str, str],
        caller_id: Optional[str] = None,
    ) -> List[Tuple[Optional[str], Optional[str]]]:
        func_node = node.child_by_field_name("function")
        if not func_node:
            return []
        current_type = self._qualify_name(namespace_parts, type_stack) if type_stack else None

        if func_node.type == "identifier":
            member = self._slice_bytes(
                context.content_bytes, func_node.start_byte, func_node.end_byte
            ).strip()
            if not member:
                return []
            if current_type and caller_id:
                context.unqualified_calls.add((caller_id, current_type, member))
                return []
            return [(member, None)]

        if func_node.type == "member_access_expression":
            obj_node = func_node.child_by_field_name("expression")
            name_node = func_node.child_by_field_name("name")
            if name_node is None:
                raw = self._slice_bytes(
                    context.content_bytes, func_node.start_byte, func_node.end_byte
                )
                segments = [seg for seg in raw.replace(" ", "").split(".") if seg]
                if not segments:
                    return []
                return [(".".join(segments), None)]
            member = self._strip_generics(
                self._slice_bytes(
                    context.content_bytes, name_node.start_byte, name_node.end_byte
                ).strip()
            ).strip()
            if not member:
                return []

            if obj_node is not None and obj_node.type == "this":
                if current_type and caller_id:
                    context.this_calls.add((caller_id, current_type, member))
                return []
            if obj_node is not None and obj_node.type == "base":
                if current_type and caller_id:
                    context.base_calls.add((caller_id, current_type, member))
                return []

            receiver_type = self._infer_csharp_expression_type(
                obj_node, context, current_type, var_types
            )
            if receiver_type:
                if receiver_type == self._UNKNOWN_TYPE:
                    return []
                if self._is_csharp_collection_element_access(member, receiver_type):
                    # Stdlib LINQ/collection/map accessors (``List.First``,
                    # ``Dictionary.GetValueOrDefault``) have no in-repo
                    # declaration; never emit bogus pending refs for them.
                    return []
                if receiver_type.startswith("__chain__:"):
                    return [(f"__chain__:{receiver_type[len('__chain__:'):]}|{member}", None)]
                simple = context.type_aliases.get(receiver_type, receiver_type)
                simple = simple.rsplit(".", 1)[-1]
                return [(f"{simple}.{member}", None)]

            # Static/type receiver: `PricingService.Create()` or `PS.Create()`.
            if obj_node is not None and obj_node.type == "identifier":
                raw = self._slice_bytes(
                    context.content_bytes, obj_node.start_byte, obj_node.end_byte
                ).strip()
                if raw[:1].isupper():
                    mapped = context.type_aliases.get(raw, raw)
                    simple = mapped.rsplit(".", 1)[-1]
                    return [(f"{simple}.{member}", None)]

            # Unknown receiver: never emit a bare member name (it would
            # suffix-match an unrelated class). Resolve only when unique in
            # this file.
            suffix = f".{member}"
            matches = [
                name for name, sid in context.symbol_lookup.items()
                if name.endswith(suffix)
                and context.symbols.get(sid) is not None
                and context.symbols[sid].type in ("method", "function")
            ]
            if len(matches) == 1:
                owner = matches[0].rsplit(".", 1)[-2]
                return [(f"{owner}.{member}", None)]
            return []

        raw = self._slice_bytes(context.content_bytes, func_node.start_byte, func_node.end_byte)
        raw = self._strip_generics(raw).strip()
        if not raw:
            return []
        segments = [seg for seg in raw.replace(" ", "").split(".") if seg]
        if not segments:
            return []
        if len(segments) == 1:
            return [(segments[0], None)]
        qualifier = ".".join(segments[:-1])
        member = segments[-1]
        return [(f"{qualifier}.{member}", member)]

    # ── Receiver type inference helpers ────────────────────────────

    def _record_csharp_using(self, node, context: TraversalContext) -> None:
        cb = context.content_bytes
        raw = self._slice_bytes(cb, node.start_byte, node.end_byte).strip()
        text = raw[len("using"):].strip().rstrip(";").strip()
        if not text:
            return
        is_static = False
        if text.startswith("static "):
            is_static = True
            text = text[len("static "):].strip()
        if "=" in text:
            alias, target = text.split("=", 1)
            alias = alias.strip()
            target = target.strip()
            if alias and target:
                context.type_aliases[alias] = target.rsplit(".", 1)[-1]
            return
        if is_static and text:
            context.static_using_types.append(text.rsplit(".", 1)[-1])

    def _extract_csharp_base(self, node, context: TraversalContext) -> Optional[str]:
        for child in node.children:
            if child.type == "base_list":
                for sub in child.children:
                    if sub.is_named:
                        raw = self._slice_bytes(
                            context.content_bytes, sub.start_byte, sub.end_byte
                        )
                        simple = self._strip_generics(raw).strip().rsplit(".", 1)[-1]
                        if simple:
                            return simple
        return None

    def _simple_csharp_type(self, raw: Optional[str]) -> Optional[str]:
        if not raw:
            return None
        text = raw.strip()
        text = text.replace("?", "").replace("[]", "").strip()
        if text in ("var", "void", "string", "int", "bool", "double", "float",
                    "long", "short", "byte", "decimal", "object", "dynamic",
                    "char", "uint", "ulong", "ushort", "sbyte"):
            return None
        text = text.split("<")[0].strip()
        text = text.rsplit(".", 1)[-1].strip()
        if not re.match(r'^[A-Za-z_]\w*$', text):
            return None
        return text

    def _record_csharp_pattern_binding(
        self,
        node,
        context: TraversalContext,
        var_types: Dict[str, str],
    ) -> None:
        """Record ``o is Wallet w`` / ``case Wallet w:`` as ``w: Wallet``."""
        type_node = node.child_by_field_name("type")
        name_node = node.child_by_field_name("name")
        if type_node is None or name_node is None:
            return
        cb = context.content_bytes
        raw_type = self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
        type_name = self._simple_csharp_type(raw_type)
        if not type_name:
            return
        vname = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte).strip()
        if not vname:
            return
        var_types[vname] = context.type_aliases.get(type_name, type_name)

    def _record_csharp_parameter_types(
        self, node, context: TraversalContext, var_types: Dict[str, str]
    ) -> None:
        cb = context.content_bytes
        for child in node.children:
            if child.type != "parameter":
                continue
            type_node = child.child_by_field_name("type")
            name_node = child.child_by_field_name("name")
            if type_node is None or name_node is None:
                continue
            raw_type = self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
            type_name = self._simple_csharp_type(raw_type)
            if type_name:
                pname = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                var_types[pname] = context.type_aliases.get(type_name, type_name)
                element = self._csharp_element_type(raw_type)
                if element:
                    var_types["__elem__" + pname] = context.type_aliases.get(
                        element, element
                    )
                if "<" in (raw_type or ""):
                    var_types["__targs__" + pname] = raw_type.strip()

    def _collect_csharp_params(self, node, context: TraversalContext) -> Dict[str, str]:
        params: Dict[str, str] = {}
        cb = context.content_bytes
        for child in node.children:
            if child.type == "parameter_list":
                self._record_csharp_parameter_types(child, context, params)
            elif child.type == "parameter":
                type_node = child.child_by_field_name("type")
                name_node = child.child_by_field_name("name")
                if type_node is not None and name_node is not None:
                    raw_type = self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
                    type_name = self._simple_csharp_type(raw_type)
                    if type_name:
                        pname = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                        params[pname] = context.type_aliases.get(type_name, type_name)
                        element = self._csharp_element_type(raw_type)
                        if element:
                            params["__elem__" + pname] = context.type_aliases.get(
                                element, element
                            )
                        if "<" in (raw_type or ""):
                            params["__targs__" + pname] = raw_type.strip()
        return params

    def _record_csharp_field(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
    ) -> None:
        cb = context.content_bytes
        current_type = self._qualify_name(namespace_parts, type_stack)
        fields = context.class_fields.setdefault(current_type, {})
        if node.type == "property_declaration":
            type_node = node.child_by_field_name("type")
            name_node = node.child_by_field_name("name")
            if type_node is None or name_node is None:
                return
            raw_type = self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
            type_name = self._simple_csharp_type(raw_type)
            if type_name:
                fname = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                fields[fname] = context.type_aliases.get(type_name, type_name)
                if raw_type.strip():
                    context.class_field_generics[(current_type, fname)] = raw_type.strip()
                element = self._csharp_element_type(raw_type)
                if element:
                    context.class_field_elements[(current_type, fname)] = (
                        context.type_aliases.get(element, element)
                    )
            return
        for child in node.children:
            if child.type != "variable_declaration":
                continue
            type_node = child.child_by_field_name("type")
            raw_type = (
                self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
                if type_node is not None else ""
            )
            type_name = self._simple_csharp_type(raw_type)
            for decl in child.children:
                if decl.type != "variable_declarator":
                    continue
                name_node = decl.child_by_field_name("name")
                if name_node is None:
                    continue
                fname = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                value_node = self._csharp_declarator_value(decl, name_node)
                inferred = type_name or self._infer_csharp_expression_type(
                    value_node, context, current_type, {}
                )
                if inferred:
                    fields[fname] = context.type_aliases.get(inferred, inferred)
                if raw_type.strip():
                    context.class_field_generics[(current_type, fname)] = raw_type.strip()
                element = self._csharp_element_type(raw_type)
                if element:
                    context.class_field_elements[(current_type, fname)] = (
                        context.type_aliases.get(element, element)
                    )

    def _record_csharp_local(
        self,
        node,
        context: TraversalContext,
        var_types: Dict[str, str],
        current_type: Optional[str] = None,
    ) -> None:
        cb = context.content_bytes
        type_node = node.child_by_field_name("type")
        raw_type = (
            self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
            if type_node is not None else ""
        )
        type_name = self._simple_csharp_type(raw_type)
        for child in node.children:
            if child.type != "variable_declarator":
                continue
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            vname = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
            value_node = self._csharp_declarator_value(child, name_node)
            inferred = type_name or self._infer_csharp_expression_type(
                value_node, context, current_type, var_types
            )
            if inferred:
                var_types[vname] = context.type_aliases.get(inferred, inferred)
            raw_generic = raw_type.strip()
            if not raw_generic or raw_generic == "var":
                value_raw = self._csharp_expression_raw_type(
                    value_node, context, current_type, var_types
                )
                if value_raw and value_raw != self._UNKNOWN_TYPE:
                    raw_generic = value_raw
            if "<" in raw_generic:
                var_types["__targs__" + vname] = raw_generic
            element = self._csharp_element_type(raw_type) or (
                self._infer_csharp_expression_element_type(
                    value_node, context, current_type, var_types
                )
            )
            if element:
                var_types["__elem__" + vname] = context.type_aliases.get(element, element)

    def _record_csharp_method_return(
        self,
        node,
        context: TraversalContext,
        full_type: Optional[str],
        method_name: str,
    ) -> None:
        """Remember ``public Money Make()`` so ``var m = Make()`` infers Money."""
        returns_node = node.child_by_field_name("returns")
        if returns_node is None:
            return
        raw = self._slice_bytes(
            context.content_bytes, returns_node.start_byte, returns_node.end_byte
        )
        simple = self._simple_csharp_type(raw)
        if not simple:
            return
        # Generic return type: ``T Get<T>(...)`` / ``Box<T> Make()`` mentions a
        # declared type parameter. Record the raw shape so call sites with
        # explicit type arguments can substitute; never store ``T`` itself as
        # a concrete return type.
        method_params = self._csharp_type_parameter_names(node, context)
        class_params: List[str] = []
        if full_type:
            class_params = context.class_type_params.get(full_type) or []
            if not class_params:
                # Precollect already populated class type params.
                class_params = context.class_type_params.get(full_type, [])
        all_params = method_params + class_params
        mentions_param = bool(all_params) and any(
            re.search(rf"\b{re.escape(param)}\b", raw) for param in all_params
        )
        if mentions_param:
            if full_type:
                context.generic_return_specs[(full_type, method_name)] = (
                    method_params, class_params, raw.strip()
                )
            existing_spec = context.generic_return_specs.get((None, method_name))
            if existing_spec is None:
                context.generic_return_specs[(None, method_name)] = (
                    method_params, class_params, raw.strip()
                )
            elif existing_spec[2] != raw.strip():
                context.ambiguous_return_names.add(method_name)
                context.generic_return_specs.pop((None, method_name), None)
            context.generic_return_names.add(method_name)
            # Also drop any stale concrete return mapping.
            if full_type:
                context.method_return_types.pop((full_type, method_name), None)
            context.method_return_types.pop((None, method_name), None)
            return
        mapped = context.type_aliases.get(simple, simple)
        if full_type:
            context.method_return_types[(full_type, method_name)] = mapped
        existing = context.method_return_types.get((None, method_name))
        if existing is None:
            context.method_return_types[(None, method_name)] = mapped
        elif existing != mapped:
            # Two types declare the same method name with different return
            # types: unqualified inference by name alone would guess.
            context.ambiguous_return_names.add(method_name)
            context.method_return_types.pop((None, method_name), None)
        element = self._csharp_element_type(raw)
        if element:
            element = context.type_aliases.get(element, element)
            if full_type:
                context.method_element_types[(full_type, method_name)] = element
            context.method_element_types.setdefault((None, method_name), element)

    def _csharp_type_parts(self, raw_type: Optional[str]) -> Tuple[Optional[str], List[str]]:
        """Split ``Dictionary<string, Wallet>`` into (outer, args)."""
        if not raw_type:
            return None, []
        text = raw_type.strip().rstrip("?").strip()
        if not text or text.endswith("[]"):
            return None, []
        outer = text.split("<", 1)[0].strip().rsplit(".", 1)[-1]
        if not re.match(r'^[A-Za-z_]\w*$', outer):
            return None, []
        lt = text.find("<")
        if lt == -1 or not text.endswith(">"):
            return outer, []
        inner = text[lt + 1:text.rfind(">")]
        args: List[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(inner):
            if ch == "<":
                depth += 1
            elif ch == ">":
                depth -= 1
            elif ch == "," and depth == 0:
                args.append(inner[start:idx].strip())
                start = idx + 1
        args.append(inner[start:].strip())
        return outer, args

    def _is_csharp_collection_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._csharp_type_parts(type_text)
        return outer in self._COLLECTION_TYPE_NAMES

    def _is_csharp_map_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._csharp_type_parts(type_text)
        return outer in self._MAP_TYPE_NAMES

    def _csharp_element_type(self, raw: Optional[str]) -> Optional[str]:
        """Element type of ``List<Money>`` / ``Money[]`` / ``IEnumerable<Money>``.

        For maps (``Dictionary<string, Wallet>``) returns the value type.
        """
        if not raw:
            return None
        text = raw.strip().rstrip("?").strip()
        if text.endswith("[]"):
            inner = text[:-2].strip()
            return self._simple_csharp_type(inner)
        outer, args = self._csharp_type_parts(text)
        if outer in self._MAP_TYPE_NAMES and len(args) >= 2:
            return self._simple_csharp_type(args[1])
        if args:
            return self._simple_csharp_type(args[0])
        return None

    def _is_csharp_collection_element_access(
        self,
        method_name: Optional[str],
        receiver_type: Optional[str],
    ) -> bool:
        if not method_name or not receiver_type:
            return False
        if method_name in self._COLLECTION_ELEMENT_METHODS:
            return self._is_csharp_collection_type(receiver_type)
        if method_name in self._MAP_VALUE_ELEMENT_METHODS:
            return self._is_csharp_map_type(receiver_type)
        return False

    def _lookup_csharp_method_element(
        self,
        context: TraversalContext,
        receiver_type: Optional[str],
        method_name: str,
    ) -> Optional[str]:
        if receiver_type:
            owner = receiver_type.rsplit(".", 1)[-1]
            hit = context.method_element_types.get((owner, method_name))
            if hit is None:
                for (decl_type, name), value in context.method_element_types.items():
                    if (
                        name == method_name
                        and decl_type
                        and decl_type.rsplit(".", 1)[-1] == owner
                    ):
                        hit = value
                        break
            if hit is not None:
                return hit
        return context.method_element_types.get((None, method_name))

    def _precollect_method_return_types(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
    ) -> None:
        """Record method return types before walking any method body."""
        node_type = node.type
        if node_type in {"namespace_declaration", "namespace", "file_scoped_namespace_declaration"}:
            ns_name = self._extract_named_child(node, "name", context)
            new_namespace = namespace_parts
            if ns_name:
                ns_clean = self._strip_generics(ns_name)
                if node_type == "file_scoped_namespace_declaration":
                    new_namespace = [seg for seg in ns_clean.split(".") if seg]
                else:
                    new_namespace = namespace_parts + [ns_clean]
            for child in node.children:
                self._precollect_method_return_types(child, context, new_namespace, type_stack)
            return
        if node_type in self._TYPE_KINDS:
            type_name = self._extract_named_child(node, "name", context)
            next_stack = type_stack
            if type_name:
                clean = self._strip_generics(type_name)
                next_stack = type_stack + [clean]
                full_type_name = self._qualify_name(
                    namespace_parts, type_stack + [clean]
                )
                context.class_type_params[full_type_name] = (
                    self._csharp_type_parameter_names(node, context)
                )
            for child in node.children:
                self._precollect_method_return_types(child, context, namespace_parts, next_stack)
            return
        if node_type == "method_declaration" and type_stack:
            method_name = self._extract_named_child(node, "name", context)
            if method_name:
                full_type = self._qualify_name(namespace_parts, type_stack)
                self._record_csharp_method_return(
                    node, context, full_type, self._strip_generics(method_name)
                )
        for child in node.children:
            self._precollect_method_return_types(child, context, namespace_parts, type_stack)

    def _lookup_csharp_method_return(
        self,
        context: TraversalContext,
        receiver_type: Optional[str],
        method_name: str,
    ) -> Optional[str]:
        if receiver_type:
            owner = receiver_type.rsplit(".", 1)[-1]
            hit = context.method_return_types.get((owner, method_name))
            if hit is None:
                for (decl_type, name), value in context.method_return_types.items():
                    if (
                        name == method_name
                        and decl_type
                        and decl_type.rsplit(".", 1)[-1] == owner
                    ):
                        hit = value
                        break
            if hit is not None:
                return hit
        if method_name in context.ambiguous_return_names:
            return None
        return context.method_return_types.get((None, method_name))

    @staticmethod
    def _csharp_declarator_value(declarator, name_node):
        """Return the initializer expression of a ``variable_declarator``.

        tree-sitter-c-sharp exposes the name via the ``name`` field but the
        initializer has no ``value`` field, so fall back to the last named
        child that is not the name itself.
        """
        value_node = declarator.child_by_field_name("value")
        if value_node is not None:
            return value_node
        named = [c for c in declarator.children if c.is_named]
        if len(named) > 1 and named[-1] is not name_node:
            return named[-1]
        return None

    def _record_csharp_assignment(
        self,
        node,
        context: TraversalContext,
        namespace_parts: List[str],
        type_stack: List[str],
        var_types: Dict[str, str],
    ) -> None:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None:
            return
        cb = context.content_bytes
        current_type = self._qualify_name(namespace_parts, type_stack)
        field_name = None
        if left.type == "identifier":
            field_name = self._slice_bytes(cb, left.start_byte, left.end_byte)
        elif left.type == "member_access_expression":
            obj = left.child_by_field_name("expression")
            name_node = left.child_by_field_name("name")
            if obj is not None and obj.type == "this" and name_node is not None:
                field_name = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
        if not field_name:
            return
        inferred = self._infer_csharp_expression_type(right, context, current_type, var_types)
        if inferred:
            context.class_fields.setdefault(current_type, {})[field_name] = context.type_aliases.get(
                inferred, inferred
            )

    def _infer_csharp_expression_type(
        self,
        node,
        context: TraversalContext,
        current_type: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        if node is None:
            return None
        cb = context.content_bytes
        if node.type == "object_creation_expression":
            type_node = node.child_by_field_name("type")
            if type_node is not None:
                raw = self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
                simple = self._simple_csharp_type(raw)
                if simple:
                    return context.type_aliases.get(simple, simple)
            return None
        if node.type == "identifier":
            name = self._slice_bytes(cb, node.start_byte, node.end_byte)
            if name in var_types:
                return var_types[name]
            if name in context.type_aliases:
                return context.type_aliases[name]
            if current_type:
                raw_field = context.class_field_generics.get((current_type, name))
                if raw_field is not None:
                    class_params = context.class_type_params.get(current_type) or []
                    if class_params and any(
                        re.search(rf"\b{re.escape(p)}\b", raw_field)
                        for p in class_params
                    ):
                        return None
                fields = context.class_fields.get(current_type) or {}
                if name in fields:
                    return fields[name]
            return None
        if node.type == "this":
            return current_type
        if node.type == "as_expression":
            right = node.child_by_field_name("right")
            if right is None:
                return None
            raw = self._slice_bytes(cb, right.start_byte, right.end_byte)
            simple = self._simple_csharp_type(raw)
            return context.type_aliases.get(simple, simple) if simple else None
        if node.type == "member_access_expression":
            obj = node.child_by_field_name("expression")
            name_node = node.child_by_field_name("name")
            if obj is not None and obj.type == "this" and current_type and name_node is not None:
                fname = self._strip_generics(
                    self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                ).strip()
                raw_field = context.class_field_generics.get((current_type, fname))
                if raw_field is not None:
                    class_params = context.class_type_params.get(current_type) or []
                    if class_params and any(
                        re.search(rf"\b{re.escape(p)}\b", raw_field)
                        for p in class_params
                    ):
                        return None
                fields = context.class_fields.get(current_type) or {}
                return fields.get(fname)
            if name_node is not None:
                fname = self._strip_generics(
                    self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                ).strip()
                if fname:
                    obj_type = self._infer_csharp_expression_type(
                        obj, context, current_type, var_types
                    )
                    if obj_type and obj_type != self._UNKNOWN_TYPE and not obj_type.startswith("__chain__:"):
                        receiver_targs = self._csharp_expression_type_args(
                            obj, context, current_type, var_types
                        )
                        raw, unresolved = self._lookup_csharp_field_raw(
                            context, obj_type, fname, receiver_targs
                        )
                        if unresolved:
                            return self._UNKNOWN_TYPE
                        if raw:
                            simple = self._simple_csharp_type(raw)
                            return context.type_aliases.get(simple, simple) if simple else None
            return None
        if node.type == "invocation_expression":
            func = node.child_by_field_name("function")
            if func is None:
                return None
            raw_return = self._csharp_raw_invocation_return(
                node, context, current_type, var_types
            )
            if raw_return == self._UNKNOWN_TYPE:
                return self._UNKNOWN_TYPE
            if raw_return:
                raw_text = raw_return.strip()
                if raw_text.endswith("[]"):
                    inner = self._simple_csharp_type(raw_text[:-2])
                    return context.type_aliases.get(inner, inner) if inner else None
                outer, _args = self._csharp_type_parts(raw_text)
                if outer in self._COLLECTION_TYPE_NAMES or outer in self._MAP_TYPE_NAMES:
                    element = self._csharp_element_type(raw_text)
                    if element:
                        return context.type_aliases.get(element, element)
                simple = self._simple_csharp_type(raw_text)
                if simple:
                    return context.type_aliases.get(simple, simple)
            if func.type == "identifier":
                name = self._slice_bytes(cb, func.start_byte, func.end_byte).strip()
                if not name:
                    return None
                if current_type:
                    hit = context.method_return_types.get((current_type, name))
                    if hit is not None:
                        return hit
                hit = context.method_return_types.get((None, name))
                if hit is not None:
                    return hit
                if not current_type and name in context.ambiguous_return_names:
                    return None
                # Return type unknown locally: defer to the builder, which can
                # read it from the callee's stored signature.
                owner_prefix = current_type.rsplit(".", 1)[-1] if current_type else ""
                return f"__chain__:{owner_prefix + '.' if owner_prefix else ''}{name}"
            if func.type == "member_access_expression":
                obj = func.child_by_field_name("expression")
                name_node = func.child_by_field_name("name")
                if name_node is None:
                    return None
                member = self._strip_generics(
                    self._slice_bytes(cb, name_node.start_byte, name_node.end_byte).strip()
                ).strip()
                receiver = self._infer_csharp_expression_type(
                    obj, context, current_type, var_types
                )
                if receiver == self._UNKNOWN_TYPE:
                    return self._UNKNOWN_TYPE
                if receiver and member:
                    if receiver.startswith("__chain__:"):
                        # Extend the unresolved chain: ``a.Child()`` where
                        # ``a`` is itself a chained return value.
                        return f"{receiver}|{member}"
                    if self._is_csharp_collection_element_access(member, receiver):
                        # ``items.First()`` / ``map.GetValueOrDefault(k)``:
                        # the stdlib accessor returns the element/value type
                        # declared by the receiver's generic argument.
                        element = self._infer_csharp_expression_element_type(
                            obj, context, current_type, var_types
                        )
                        if element:
                            return element
                        return self._UNKNOWN_TYPE
                    if member in context.generic_return_names:
                        # Generic return shape could not be bound from the
                        # receiver's type arguments; never emit a chain guess.
                        return self._UNKNOWN_TYPE
                    hit = self._lookup_csharp_method_return(context, receiver, member)
                    if hit is not None:
                        return hit
                    if member in context.ambiguous_return_names:
                        return None
                    simple = receiver.rsplit(".", 1)[-1]
                    return f"__chain__:{simple}.{member}"
            return None
        if node.type == "parenthesized_expression":
            for child in node.children:
                if child.is_named:
                    return self._infer_csharp_expression_type(child, context, current_type, var_types)
        if node.type == "element_access_expression":
            expr = node.child_by_field_name("expression")
            if expr is None:
                expr = next((c for c in node.children if c.is_named), None)
            return self._infer_csharp_expression_element_type(
                expr, context, current_type, var_types
            )
        return None

    def _infer_csharp_expression_element_type(
        self,
        node,
        context: TraversalContext,
        current_type: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Element type of an indexed expression: ``list[0]`` / ``arr[1]``."""
        if node is None:
            return None
        cb = context.content_bytes
        if node.type == "identifier":
            name = self._slice_bytes(cb, node.start_byte, node.end_byte)
            elem = var_types.get("__elem__" + name)
            if elem:
                return context.type_aliases.get(elem, elem)
            if current_type:
                elem = context.class_field_elements.get((current_type, name))
                if elem:
                    return context.type_aliases.get(elem, elem)
            return None
        if node.type == "member_access_expression":
            obj = node.child_by_field_name("expression")
            name_node = node.child_by_field_name("name")
            if obj is not None and obj.type == "this" and current_type and name_node is not None:
                fname = self._strip_generics(
                    self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                ).strip()
                raw, unresolved = self._lookup_csharp_field_raw(
                    context, current_type, fname, None
                )
                if unresolved:
                    return None
                if raw:
                    return self._csharp_element_type(raw)
                return context.class_field_elements.get((current_type, fname))
            if name_node is not None:
                fname = self._strip_generics(
                    self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                ).strip()
                if fname:
                    obj_type = self._infer_csharp_expression_type(
                        obj, context, current_type, var_types
                    )
                    if obj_type and obj_type != self._UNKNOWN_TYPE and not obj_type.startswith("__chain__:"):
                        receiver_targs = self._csharp_expression_type_args(
                            obj, context, current_type, var_types
                        )
                        raw, unresolved = self._lookup_csharp_field_raw(
                            context, obj_type, fname, receiver_targs
                        )
                        if unresolved:
                            return None
                        if raw:
                            return self._csharp_element_type(raw)
            return None
        if node.type == "invocation_expression":
            func = node.child_by_field_name("function")
            if func is None:
                return None
            if func.type == "identifier":
                name = self._slice_bytes(cb, func.start_byte, func.end_byte).strip()
                if not name:
                    return None
                if current_type:
                    hit = context.method_element_types.get((current_type, name))
                    if hit is not None:
                        return hit
                return context.method_element_types.get((None, name))
            if func.type == "member_access_expression":
                obj = func.child_by_field_name("expression")
                name_node = func.child_by_field_name("name")
                if name_node is None:
                    return None
                member = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte).strip()
                receiver = self._infer_csharp_expression_type(
                    obj, context, current_type, var_types
                )
                if receiver == self._UNKNOWN_TYPE:
                    return None
                if receiver and member:
                    if self._is_csharp_collection_element_access(member, receiver):
                        return None
                    raw_return = self._csharp_raw_invocation_return(
                        node, context, current_type, var_types
                    )
                    if raw_return == self._UNKNOWN_TYPE:
                        return None
                    if raw_return and ("<" in raw_return or raw_return.endswith("[]")):
                        element = self._csharp_element_type(raw_return)
                        if element:
                            return element
                    return self._lookup_csharp_method_element(context, receiver, member)
            return None
        if node.type == "object_creation_expression":
            type_node = node.child_by_field_name("type")
            if type_node is not None:
                raw = self._slice_bytes(cb, type_node.start_byte, type_node.end_byte)
                return self._csharp_element_type(raw)
        return None

    def _register_call(
        self,
        context: TraversalContext,
        caller: str,
        called: Optional[str],
        alt_called: Optional[str] = None,
    ) -> None:
        resolved_name: Optional[str] = None
        for candidate in (called, alt_called):
            if not candidate:
                continue
            if candidate in context.symbol_lookup:
                symbol_id = context.symbol_lookup[candidate]
                symbol_info = context.symbols.get(symbol_id)
                if symbol_info and caller not in symbol_info.called_by:
                    symbol_info.called_by.append(caller)
                resolved_name = self._qualified_symbol_name(symbol_id) or candidate
                break

            # Try suffix match: helpful for short type/method names.
            suffix_matches = [
                sid for name, sid in context.symbol_lookup.items()
                if name.endswith(f".{candidate}")
            ]
            if len(suffix_matches) == 1:
                target_id = suffix_matches[0]
                symbol_info = context.symbols.get(target_id)
                if symbol_info and caller not in symbol_info.called_by:
                    symbol_info.called_by.append(caller)
                resolved_name = self._qualified_symbol_name(target_id) or candidate
                break

        key_name = resolved_name or called
        if key_name:
            key = (caller, key_name)
            if key not in context.pending_call_set:
                context.pending_call_set.add(key)
                context.pending_calls.append(key)

    def _finalize_pending_calls(self, context: TraversalContext) -> None:
        """Resolve self/unqualified/base call buckets after the file is parsed.

        Unqualified calls inside a type may target the enclosing type, a
        base class or a ``using static`` type — never an arbitrary class in
        another file. Unknown ones are dropped rather than leaking a bare
        method name into the global suffix index.
        """
        def simple(type_name: str) -> str:
            return type_name.rsplit(".", 1)[-1]

        def class_methods_of(type_name: str) -> Set[str]:
            return context.class_methods.get(type_name) or set()

        def resolve_in_type(type_name: str, member: str, explicit_self: bool) -> Optional[str]:
            key = f"{type_name}.{member}"
            if member in class_methods_of(type_name):
                return f"{simple(type_name)}.{member}"
            if key in context.symbol_lookup:
                return f"{simple(type_name)}.{member}"
            base = context.class_bases.get(type_name)
            if base:
                return f"{simple(base)}.{member}"
            if explicit_self:
                return f"{simple(type_name)}.{member}"
            return None

        normalized: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()
        deferred_callers = {
            caller for caller, _owner, _member in (
                context.this_calls | context.unqualified_calls | context.base_calls
            )
        }
        for caller, called in context.pending_calls:
            if "." not in called and caller in deferred_callers:
                # handled below from the per-caller buckets
                continue
            key = (caller, called)
            if key not in seen:
                seen.add(key)
                normalized.append(key)

        # Map caller symbol id -> enclosing (namespace-qualified) type.
        prefix = context.file_path.replace("\\", "/").lstrip("/")
        if prefix.startswith("./"):
            prefix = prefix[2:]
        file_prefix = f"{prefix}::"
        caller_types: Dict[str, str] = {}
        for symbol_id, info in context.symbols.items():
            if info.type not in ("method", "constructor", "function"):
                continue
            short = symbol_id[len(file_prefix):] if symbol_id.startswith(file_prefix) else symbol_id
            if "." in short:
                caller_types[symbol_id] = short.rsplit(".", 1)[0]

        def emit(caller: str, target: str) -> None:
            key = (caller, target)
            if key not in seen:
                seen.add(key)
                normalized.append(key)

        for caller, owner, member in context.this_calls:
            target = resolve_in_type(owner, member, True)
            if target:
                emit(caller, target)
        for caller, owner, member in context.unqualified_calls:
            target = resolve_in_type(owner, member, False)
            if not target and context.static_using_types:
                # ``using static App.Billing.Helpers;`` brings its methods
                # into scope unqualified. Resolve to the single static-import
                # type, or to the one that visibly declares the method.
                if len(context.static_using_types) == 1:
                    target = f"{context.static_using_types[0]}.{member}"
                else:
                    hits = [
                        f"{st}.{member}" for st in context.static_using_types
                        if f"{st}.{member}" in context.symbol_lookup
                    ]
                    if len(hits) == 1:
                        target = hits[0]
            if target:
                emit(caller, target)
        for caller, owner, member in context.base_calls:
            base = context.class_bases.get(owner)
            if base:
                emit(caller, f"{simple(base)}.{member}")

        context.pending_calls[:] = normalized

    @staticmethod
    def _qualified_symbol_name(symbol_id: str) -> Optional[str]:
        if not symbol_id or "::" not in symbol_id:
            return None
        return symbol_id.split("::", 1)[1] or None

    def _resolve_pending_calls(self, context: TraversalContext) -> None:
        """Refresh ``called_by`` for already-queued calls.

        The pending list itself is kept intact: the SQLite builder consumes
        it to insert ``refs`` rows, including for same-file calls that have
        become resolvable once the callee was declared.
        """
        for caller, called in list(context.pending_calls):
            if called in context.symbol_lookup:
                symbol_id = context.symbol_lookup[called]
                symbol_info = context.symbols.get(symbol_id)
                if symbol_info and caller not in symbol_info.called_by:
                    symbol_info.called_by.append(caller)
                continue

            suffix_matches = [
                sid for name, sid in context.symbol_lookup.items() if name.endswith(f".{called}")
            ]
            if len(suffix_matches) == 1:
                target_id = suffix_matches[0]
                symbol_info = context.symbols.get(target_id)
                if symbol_info and caller not in symbol_info.called_by:
                    symbol_info.called_by.append(caller)

    # Small string utilities --------------------------------------------
    def _strip_generics(self, name: str) -> str:
        """Remove generic argument lists from identifiers."""
        if "<" not in name:
            return name
        result = []
        depth = 0
        for ch in name:
            if ch == "<":
                depth += 1
                continue
            if ch == ">":
                depth = max(0, depth - 1)
                continue
            if depth == 0:
                result.append(ch)
        return "".join(result).strip()

    def _csharp_type_parameter_names(self, node, context: TraversalContext) -> List[str]:
        """Type parameter names declared on a class/method (``<T, U>``)."""
        type_params_node = node.child_by_field_name("type_parameters")
        if type_params_node is None:
            for child in node.children:
                if child.type == "type_parameter_list":
                    type_params_node = child
                    break
        if type_params_node is None:
            return []
        cb = context.content_bytes
        names: List[str] = []
        for child in type_params_node.children:
            if child.type != "type_parameter":
                continue
            name_node = child.child_by_field_name("name")
            if name_node is not None:
                name = self._slice_bytes(cb, name_node.start_byte, name_node.end_byte).strip()
            else:
                raw = self._slice_bytes(cb, child.start_byte, child.end_byte).strip()
                match = re.match(r"^([A-Za-z_]\w*)", raw)
                name = match.group(1) if match else ""
            if name:
                names.append(name)
        return names

    def _csharp_type_args_from_text(self, raw: str) -> List[str]:
        """Split ``<Wallet, int>`` / ``<Box<Wallet>>`` into raw argument texts."""
        text = (raw or "").strip()
        if not text:
            return []
        if text.startswith("<") and text.endswith(">"):
            inner = text[1:-1]
        else:
            inner = text
        args: List[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(inner):
            if ch in "<([":
                depth += 1
            elif ch in ">)]":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                args.append(inner[start:idx].strip())
                start = idx + 1
        last = inner[start:].strip()
        if last:
            args.append(last)
        return [arg for arg in args if arg]

    def _substitute_csharp_type_params(
        self,
        raw_type: str,
        type_params: List[str],
        bindings: Dict[str, str],
    ) -> Optional[str]:
        """Replace declared type parameter tokens; ``None`` if unbound."""
        if not raw_type:
            return None
        for param in type_params:
            if param not in bindings and re.search(rf"\b{re.escape(param)}\b", raw_type):
                return None
        text = raw_type
        for param in type_params:
            if param in bindings:
                value = bindings[param]
                text = re.sub(rf"\b{re.escape(param)}\b", lambda _m, v=value: v, text)
        return text.strip() or None

    def _csharp_expression_raw_type(
        self,
        node,
        context: TraversalContext,
        current_type: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Raw type text of an expression (keeps generic args when known)."""
        if node is None:
            return None
        cb = context.content_bytes
        if node.type == "object_creation_expression":
            type_node = node.child_by_field_name("type")
            if type_node is not None:
                return self._slice_bytes(cb, type_node.start_byte, type_node.end_byte).strip() or None
            return None
        if node.type == "identifier":
            name = self._slice_bytes(cb, node.start_byte, node.end_byte).strip()
            targs = var_types.get("__targs__" + name)
            if targs:
                return targs
            if name in var_types:
                return var_types[name]
            if current_type:
                raw = context.class_field_generics.get((current_type, name))
                if raw and not any(
                    re.search(rf"\b{re.escape(p)}\b", raw)
                    for p in (context.class_type_params.get(current_type) or [])
                ):
                    return raw
                fields = context.class_fields.get(current_type) or {}
                if name in fields:
                    return fields[name]
            return None
        if node.type == "member_access_expression":
            obj = node.child_by_field_name("expression")
            name_node = node.child_by_field_name("name")
            if name_node is None:
                return None
            fname = self._strip_generics(
                self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
            ).strip()
            if obj is not None and obj.type == "this" and current_type:
                raw = context.class_field_generics.get((current_type, fname))
                if raw:
                    return raw
                fields = context.class_fields.get(current_type) or {}
                return fields.get(fname)
            obj_type = self._infer_csharp_expression_type(obj, context, current_type, var_types)
            if not obj_type or obj_type == self._UNKNOWN_TYPE:
                return None
            targs = self._csharp_expression_type_args(obj, context, current_type, var_types)
            raw, unresolved = self._lookup_csharp_field_raw(context, obj_type, fname, targs)
            if unresolved:
                return self._UNKNOWN_TYPE
            return raw
        if node.type == "invocation_expression":
            return self._csharp_raw_invocation_return(node, context, current_type, var_types)
        if node.type == "as_expression":
            right = node.child_by_field_name("right")
            if right is not None:
                return self._slice_bytes(cb, right.start_byte, right.end_byte).strip() or None
            return None
        if node.type == "parenthesized_expression":
            for child in node.children:
                if child.is_named:
                    return self._csharp_expression_raw_type(child, context, current_type, var_types)
        return None

    def _csharp_expression_type_args(
        self,
        node,
        context: TraversalContext,
        current_type: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[List[str]]:
        raw = self._csharp_expression_raw_type(node, context, current_type, var_types)
        if not raw or raw == self._UNKNOWN_TYPE or "<" not in raw:
            return None
        _outer, args = self._csharp_type_parts(raw)
        return args or None

    def _lookup_csharp_field_raw(
        self,
        context: TraversalContext,
        obj_type: str,
        field_name: str,
        receiver_targs: Optional[List[str]],
    ) -> Tuple[Optional[str], bool]:
        """Return ``(substituted_raw_type, has_unbound_type_param)``."""
        owner = obj_type.rsplit(".", 1)[-1]
        decl_type = None
        if obj_type in context.class_fields:
            decl_type = obj_type
        else:
            for candidate in context.class_fields:
                if candidate.rsplit(".", 1)[-1] == owner:
                    decl_type = candidate
                    break
        if decl_type is None:
            return None, False
        raw = context.class_field_generics.get((decl_type, field_name))
        if raw is None:
            fields = context.class_fields.get(decl_type) or {}
            return fields.get(field_name), False
        class_params = context.class_type_params.get(decl_type) or []
        bindings: Dict[str, str] = {}
        if class_params and receiver_targs and len(receiver_targs) == len(class_params):
            bindings = dict(zip(class_params, receiver_targs))
        substituted = self._substitute_csharp_type_params(raw, class_params, bindings)
        if substituted is None:
            return None, True
        return substituted, False

    def _lookup_csharp_generic_return(
        self,
        context: TraversalContext,
        receiver_type: Optional[str],
        method_name: str,
    ) -> Tuple[Optional[Tuple[List[str], List[str], str]], Optional[str]]:
        """Find generic return spec and declaring type for a method name."""
        if receiver_type:
            owner = receiver_type.rsplit(".", 1)[-1]
            spec = context.generic_return_specs.get((receiver_type, method_name))
            if spec is not None:
                return spec, receiver_type
            for (decl_type, name), value in context.generic_return_specs.items():
                if (
                    name == method_name
                    and decl_type
                    and decl_type.rsplit(".", 1)[-1] == owner
                ):
                    return value, decl_type
            if method_name in context.ambiguous_return_names:
                return None, None
            spec = context.generic_return_specs.get((None, method_name))
            if spec is not None:
                return spec, None
            return None, None
        if method_name in context.ambiguous_return_names:
            return None, None
        spec = context.generic_return_specs.get((None, method_name))
        if spec is not None:
            return spec, None
        return None, None

    def _csharp_generic_name_parts(
        self, node, context: TraversalContext
    ) -> Tuple[Optional[str], List[str]]:
        cb = context.content_bytes
        name = None
        args: List[str] = []
        for child in node.children:
            if child.type == "identifier" and name is None:
                name = self._slice_bytes(cb, child.start_byte, child.end_byte).strip()
            elif child.type == "type_argument_list":
                raw = self._slice_bytes(cb, child.start_byte, child.end_byte).strip()
                args.extend(self._csharp_type_args_from_text(raw))
        return name, args

    def _csharp_raw_invocation_return(
        self,
        node,
        context: TraversalContext,
        current_type: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Raw/substituted return type of an invocation expression.

        Returns ``None`` when unknown (caller may use chain fallback) and
        ``_UNKNOWN_TYPE`` when the declaration is generic but the type
        argument cannot be bound (must not guess).
        """
        cb = context.content_bytes
        func = node.child_by_field_name("function")
        if func is None:
            return None
        if func.type == "identifier":
            name = self._slice_bytes(cb, func.start_byte, func.end_byte).strip()
            if not name:
                return None
            spec, _decl = self._lookup_csharp_generic_return(context, current_type, name)
            if spec is not None:
                return self._UNKNOWN_TYPE
            if name in context.generic_return_names:
                return self._UNKNOWN_TYPE
            if current_type:
                hit = context.method_return_types.get((current_type, name))
                if hit is not None:
                    return hit
            if name in context.ambiguous_return_names:
                return None
            hit = context.method_return_types.get((None, name))
            return hit
        if func.type == "generic_name":
            name, explicit_args = self._csharp_generic_name_parts(func, context)
            if not name:
                return None
            spec, _decl = self._lookup_csharp_generic_return(context, current_type, name)
            if spec is None:
                if name in context.generic_return_names and name in context.ambiguous_return_names:
                    return self._UNKNOWN_TYPE
                if current_type:
                    hit = context.method_return_types.get((current_type, name))
                    if hit is not None:
                        return hit
                return context.method_return_types.get((None, name))
            method_params, class_params, raw = spec
            bindings: Dict[str, str] = {}
            if method_params:
                if len(explicit_args) != len(method_params):
                    return self._UNKNOWN_TYPE
                bindings.update(zip(method_params, explicit_args))
            if class_params:
                return self._UNKNOWN_TYPE
            substituted = self._substitute_csharp_type_params(
                raw, method_params + class_params, bindings
            )
            if substituted is None:
                return self._UNKNOWN_TYPE
            return substituted
        if func.type == "member_access_expression":
            obj = func.child_by_field_name("expression")
            name_node = func.child_by_field_name("name")
            if name_node is None:
                return None
            explicit_args: List[str] = []
            if name_node.type == "generic_name":
                member, explicit_args = self._csharp_generic_name_parts(name_node, context)
                member = member or ""
            else:
                member = self._strip_generics(
                    self._slice_bytes(cb, name_node.start_byte, name_node.end_byte)
                ).strip()
            if not member:
                return None
            receiver = self._infer_csharp_expression_type(obj, context, current_type, var_types)
            if receiver == self._UNKNOWN_TYPE:
                return self._UNKNOWN_TYPE
            if not receiver:
                return None
            if receiver.startswith("__chain__:"):
                return None
            if self._is_csharp_collection_element_access(member, receiver):
                return None
            receiver_targs = self._csharp_expression_type_args(
                obj, context, current_type, var_types
            )
            spec, decl_type = self._lookup_csharp_generic_return(context, receiver, member)
            if spec is not None:
                method_params, class_params, raw = spec
                bindings: Dict[str, str] = {}
                if method_params:
                    if len(explicit_args) != len(method_params):
                        return self._UNKNOWN_TYPE
                    bindings.update(zip(method_params, explicit_args))
                if class_params:
                    if not receiver_targs or len(receiver_targs) != len(class_params):
                        return self._UNKNOWN_TYPE
                    bindings.update(zip(class_params, receiver_targs))
                substituted = self._substitute_csharp_type_params(
                    raw, method_params + class_params, bindings
                )
                if substituted is None:
                    return self._UNKNOWN_TYPE
                return substituted
            if member in context.generic_return_names:
                return self._UNKNOWN_TYPE
            hit = self._lookup_csharp_method_return(context, receiver, member)
            return hit
        return None

    def _slice_bytes(self, data: bytes, start: int, end: int) -> str:
        if start < 0 or end > len(data) or start >= end:
            return ""
        return data[start:end].decode("utf8", errors="ignore")

    def _qualify_name(self, namespace_parts: List[str], names: List[str]) -> str:
        segments = [seg for seg in namespace_parts if seg]
        segments.extend([seg for seg in names if seg])
        return ".".join(segments)

    def _sanitize_content(self, content: str) -> str:
        """Loosen preprocessor directives so tree-sitter can parse more code."""
        if not content:
            return content
        lines = content.splitlines()
        sanitized = []
        for line in lines:
            if line.lstrip().startswith("#"):
                sanitized.append("// " + line)
            else:
                sanitized.append(line)
        return "\n".join(sanitized)

    def _extract_file_scoped_namespace(self, tree, context: TraversalContext) -> List[str]:
        for child in tree.root_node.children:
            if child.type == "file_scoped_namespace_declaration":
                name = self._extract_named_child(child, "name", context)
                if name:
                    parts = [seg for seg in name.split(".") if seg]
                    context.last_namespace = ".".join(parts)
                    return parts
        return []
