"""
Java parsing strategy using tree-sitter - Optimized single-pass version.
"""

import logging
import re
from typing import Dict, List, Tuple, Optional, Set
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo

logger = logging.getLogger(__name__)

import tree_sitter
from tree_sitter_java import language


class JavaParsingStrategy(ParsingStrategy):
    """Java-specific parsing strategy - Single Pass Optimized."""

    # Sentinel stored in ``var_types`` for a receiver whose element type is
    # explicitly unknown (raw ``List``, ``List<?>``, ``List<Object>``).
    _UNKNOWN_TYPE = ""
    # Declared in-file types that may serve as a generic type-parameter bound.
    _BOUND_CLASS_KINDS = frozenset({"class", "record", "enum"})

    def __init__(self):
        self.java_language = tree_sitter.Language(language())

    def get_language_name(self) -> str:
        return "java"

    def get_supported_extensions(self) -> List[str]:
        return ['.java']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Java file using tree-sitter with single-pass optimization."""
        symbols = {}
        functions = []
        classes = []
        imports = []
        package = None
        
        # Symbol lookup index for O(1) access
        symbol_lookup = {}  # name -> symbol_id mapping

        parser = tree_sitter.Parser(self.java_language)

        # Encode once and share with the parser. Tree-sitter's
        # start_byte/end_byte offsets index into this exact buffer;
        # slicing a Python str with those offsets is only correct for
        # pure-ASCII content and silently corrupts symbol names when
        # files contain non-ASCII characters. See TraversalContext.text.
        content_bytes = content.encode('utf-8')
        context = TraversalContext(
            content=content,
            content_bytes=content_bytes,
            file_path=file_path,
            symbols=symbols,
            functions=functions,
            classes=classes,
            imports=imports,
            symbol_lookup=symbol_lookup
        )

        try:
            tree = parser.parse(content_bytes)

            # Extract package info first
            for node in tree.root_node.children:
                if node.type == 'package_declaration':
                    package = self._extract_java_package(node, content_bytes)
                    break

            self._collect_java_type_kinds(
                tree.root_node, content_bytes, None, context.declared_type_kinds,
            )
            self._collect_java_members(tree.root_node, context, None)
            self._collect_java_field_types(tree.root_node, context, None)
            self._traverse_node_single_pass(tree.root_node, context)

            self._finalize_pending_calls(context)

        except Exception as e:
            logger.warning(f"Error parsing Java file {file_path}: {e}")

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports,
            package=package
        )
        if context.pending_calls:
            file_info.pending_calls = context.pending_calls

        return symbols, file_info

    def _traverse_node_single_pass(self, node, context: 'TraversalContext',
                                  current_class: Optional[str] = None,
                                  current_method: Optional[str] = None,
                                  var_types: Optional[Dict[str, str]] = None):
        """Single-pass traversal that extracts symbols and analyzes calls."""
        if var_types is None:
            var_types = {}

        # Handle type declarations: class, interface, enum, record
        if node.type in ('class_declaration', 'interface_declaration', 'enum_declaration', 'record_declaration'):
            name = self._get_java_class_name(node, context.content_bytes)
            if name:
                # Qualify nested types as Outer.Inner so identically named
                # inner classes in different outer classes do not collide.
                full_type_name = f"{current_class}.{name}" if current_class else name
                symbol_id = self._create_symbol_id(context.file_path, full_type_name)
                symbol_info = SymbolInfo(
                    type=self._java_type_kind(node.type),
                    file=context.file_path,
                    line=self._declaration_line(node),
                    end_line=node.end_point[0] + 1,
                    signature=self._get_java_type_signature(node, context.content_bytes),
                )
                context.symbols[symbol_id] = symbol_info
                context.symbol_lookup[full_type_name] = symbol_id
                context.symbol_lookup.setdefault(name, symbol_id)
                context.classes.append(full_type_name)
                context.class_fields.setdefault(full_type_name, {})
                context.class_methods.setdefault(full_type_name, set())
                supertypes = self._get_java_supertypes(node, context.content_bytes)
                if supertypes:
                    context.class_supertypes[full_type_name] = supertypes

                # Traverse the body with the nested type as current class.
                class_bounds = self._java_type_parameter_bounds(node, context)
                context.type_param_bounds_stack.append(class_bounds)
                try:
                    for child in node.children:
                        self._traverse_node_single_pass(child, context, current_class=full_type_name, current_method=current_method, var_types=var_types)
                finally:
                    context.type_param_bounds_stack.pop()
                return

        # Handle constructors (same naming as the enclosing type).
        elif node.type == 'constructor_declaration':
            name = self._get_java_method_name(node, context.content_bytes)
            if name and current_class:
                full_name = f"{current_class}.{name}"
                symbol_id = self._create_symbol_id(context.file_path, full_name)
                symbol_info = SymbolInfo(
                    type="constructor",
                    file=context.file_path,
                    line=self._declaration_line(node),
                    end_line=node.end_point[0] + 1,
                    signature=self._get_java_method_signature(node, context.content_bytes),
                )
                context.symbols[symbol_id] = symbol_info
                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup.setdefault(name, symbol_id)
                context.functions.append(full_name)
                ctor_bounds = self._java_type_parameter_bounds(node, context)
                context.type_param_bounds_stack.append(ctor_bounds)
                try:
                    ctor_vars = self._collect_java_params(node, context)
                    for child in node.children:
                        self._traverse_node_single_pass(child, context, current_class=current_class,
                                                       current_method=symbol_id, var_types=ctor_vars)
                finally:
                    context.type_param_bounds_stack.pop()
                return

        # Handle method declarations
        elif node.type == 'method_declaration':
            name = self._get_java_method_name(node, context.content_bytes)
            if name:
                # Build full method name with class context
                if current_class:
                    full_name = f"{current_class}.{name}"
                    context.class_methods.setdefault(current_class, set()).add(name)
                else:
                    full_name = name

                symbol_id = self._create_symbol_id(context.file_path, full_name)
                symbol_info = SymbolInfo(
                    type="method",
                    file=context.file_path,
                    line=self._declaration_line(node),
                    end_line=node.end_point[0] + 1,
                    signature=self._get_java_method_signature(node, context.content_bytes)
                )
                context.symbols[symbol_id] = symbol_info
                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup.setdefault(name, symbol_id)  # Also index by method name alone
                context.functions.append(full_name)
                method_bounds = self._java_type_parameter_bounds(node, context)
                context.type_param_bounds_stack.append(method_bounds)
                try:
                    method_vars = self._collect_java_params(node, context)

                    # Traverse method body with updated context
                    for child in node.children:
                        self._traverse_node_single_pass(child, context, current_class=current_class,
                                                       current_method=symbol_id, var_types=method_vars)
                finally:
                    context.type_param_bounds_stack.pop()
                return

        elif node.type == 'field_declaration' and current_class:
            self._record_java_field_types(node, context, current_class)
            for child in node.children:
                self._traverse_node_single_pass(child, context, current_class=current_class,
                                               current_method=current_method, var_types=var_types)
            return

        elif node.type in ('formal_parameters',):
            self._record_java_parameter_types(node, context, var_types)
            return

        elif node.type == 'local_variable_declaration':
            self._record_java_local_types(node, context, current_class, var_types)
            for child in node.children:
                self._traverse_node_single_pass(child, context, current_class=current_class,
                                               current_method=current_method, var_types=var_types)
            return

        elif node.type == 'lambda_expression':
            lambda_vars = self._lambda_param_types(
                node, context, current_class, var_types,
            )
            if lambda_vars:
                scoped_vars = dict(var_types)
                scoped_vars.update(lambda_vars)
            else:
                scoped_vars = var_types
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_class=current_class,
                    current_method=current_method, var_types=scoped_vars,
                )
            return

        elif node.type == 'enhanced_for_statement':
            self._record_java_enhanced_for(node, context, current_class, var_types)
            for child in node.children:
                self._traverse_node_single_pass(child, context, current_class=current_class,
                                               current_method=current_method, var_types=var_types)
            return

        elif node.type == 'assignment_expression':
            if current_class and current_method:
                self._record_java_field_assignment(node, context, current_class, var_types)

        # Handle method invocations and constructor calls
        elif node.type in ('method_invocation', 'object_creation_expression'):
            if current_method:
                if node.type == 'method_invocation':
                    called_names = self._resolve_java_invocation_targets(
                        node, context, current_class, var_types, current_method
                    )
                else:
                    constructed = self._get_constructed_type_name(node, context.content_bytes)
                    called_names = [constructed] if constructed else []
                for called_method in called_names:
                    if not called_method:
                        continue
                    if called_method in context.symbol_lookup:
                        symbol_id = context.symbol_lookup[called_method]
                        symbol_info = context.symbols[symbol_id]
                        if current_method not in symbol_info.called_by:
                            symbol_info.called_by.append(current_method)
                    elif current_class:
                        suffix = f".{called_method}"
                        matches = [
                            sid for name, sid in context.symbol_lookup.items()
                            if name.endswith(suffix)
                        ]
                        if len(matches) == 1:
                            symbol_info = context.symbols[matches[0]]
                            if current_method not in symbol_info.called_by:
                                symbol_info.called_by.append(current_method)
                    # Always queue as pending so cross-file refs get resolved
                    # against the global index when building the refs table.
                    self._queue_java_call(context, current_method, called_method)
                # Traverse children: the receiver/arguments may contain calls.
                # (For method_invocation the object subtree is also traversed
                # by the generic child loop below.)

        # Handle import declarations
        elif node.type == 'import_declaration':
            import_text = context.text(node)
            # Parse the import path with a regex: naive .replace('import','')
            # mangles packages containing "import" (e.g. com.important...).
            match = re.match(r'^\s*import\s+(static\s+)?([\w.*]+)\s*;', import_text)
            if match:
                if match.group(1):
                    context.static_imports.append(match.group(2))
                context.imports.append(match.group(2))

        # Continue traversing children for other node types
        for child in node.children:
            self._traverse_node_single_pass(child, context, current_class=current_class,
                                           current_method=current_method, var_types=var_types)

    # Helpers below take ``content_bytes`` (the exact UTF-8 buffer fed
    # to tree-sitter) instead of the ``str`` form so that non-ASCII
    # content cannot drift the slice boundary. See TraversalContext.text
    # for the correctness rationale.

    @staticmethod
    def _slice(content_bytes: bytes, start: int, end: int) -> str:
        return content_bytes[start:end].decode('utf-8', errors='replace')

    def _get_java_class_name(self, node, content_bytes: bytes) -> Optional[str]:
        for child in node.children:
            if child.type == 'identifier':
                return self._slice(content_bytes, child.start_byte, child.end_byte)
        return None

    def _get_java_method_name(self, node, content_bytes: bytes) -> Optional[str]:
        for child in node.children:
            if child.type == 'identifier':
                return self._slice(content_bytes, child.start_byte, child.end_byte)
        return None

    def _get_java_method_signature(self, node, content_bytes: bytes) -> str:
        start_line = self._declaration_line(node) - 1
        raw = self._slice(content_bytes, node.start_byte, node.end_byte)
        lines = raw.split("\n")
        offset = start_line - node.start_point[0]
        candidate = lines[offset] if 0 <= offset < len(lines) else (lines[0] if lines else "")
        return candidate.strip()

    @staticmethod
    def _java_type_kind(node_type: str) -> str:
        return {
            "class_declaration": "class",
            "interface_declaration": "interface",
            "enum_declaration": "enum",
            "record_declaration": "record",
        }.get(node_type, "class")

    def _declaration_line(self, node) -> int:
        """Return the 1-based line of the declaration name excluding annotations.

        Tree-sitter's Java grammar puts annotations in a leading ``modifiers``
        child. Starting the symbol at the annotation line makes
        ``get_edit_region``/``get_symbol_body`` include decorators; walk to
        the first child that is neither ``modifiers`` nor a comment.
        """
        for child in node.children:
            if child.type in ("modifiers", "line_comment", "block_comment"):
                continue
            return child.start_point[0] + 1
        return node.start_point[0] + 1

    def _get_java_type_signature(self, node, content_bytes: bytes) -> str:
        """Signature line for class/interface/enum/record, skipping annotations."""
        start_line = self._declaration_line(node) - 1
        raw = self._slice(content_bytes, node.start_byte, node.end_byte)
        lines = raw.split("\n")
        offset = start_line - node.start_point[0]
        candidate = lines[offset] if 0 <= offset < len(lines) else (lines[0] if lines else "")
        return candidate.split("{", 1)[0].strip()

    def _extract_java_package(self, node, content_bytes: bytes) -> Optional[str]:
        for child in node.children:
            if child.type in ('scoped_identifier', 'identifier'):
                return self._slice(content_bytes, child.start_byte, child.end_byte)
        return None

    def _get_called_method_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract called method name from method invocation node.

        Tree-sitter's ``method_invocation`` structure is
        ``object . name ( arguments )``. The method name is the last
        ``identifier`` child that appears after a dot.
        """
        last_identifier = None
        for child in node.children:
            if child.type == 'identifier':
                last_identifier = child
        if last_identifier is not None:
            # If there is no dot, the identifier is the method name
            # (unqualified call). If there is a dot, the last identifier
            # is still the method name.
            return self._slice(
                content_bytes, last_identifier.start_byte, last_identifier.end_byte,
            )
        # Nested member chain: walk field_access
        for child in node.children:
            if child.type == 'field_access':
                # Rightmost identifier inside field_access is the final field
                rightmost = None
                for sub in child.children:
                    if sub.type == 'identifier':
                        rightmost = sub
                if rightmost is not None:
                    return self._slice(
                        content_bytes, rightmost.start_byte, rightmost.end_byte,
                    )
        return None

    def _get_constructed_type_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract class name from ``new ClassName(...)`` expression."""
        for child in node.children:
            if child.type in ('type_identifier', 'scoped_type_identifier', 'generic_type'):
                text = self._slice(content_bytes, child.start_byte, child.end_byte)
                # Strip any generic suffix and namespace prefix
                text = text.split('<')[0].strip()
                return text.rsplit('.', 1)[-1]
        return None

    # ── Receiver type inference & call resolution ──────────────────

    def _simple_type(self, type_text: Optional[str]) -> Optional[str]:
        if not type_text:
            return None
        text = type_text.strip()
        for prefix in ("final ", "?", "@"):
            text = text.replace(prefix, " ").strip()
        text = text.split('<')[0].strip()
        text = text.rsplit('.', 1)[-1].strip()
        text = text.replace("[]", "").strip()
        if not text or not re.match(r'^[A-Za-z_]\w*$', text):
            return None
        return text

    def _type_text_from_node(self, node, content_bytes: bytes) -> Optional[str]:
        if node is None:
            return None
        text = self._slice(content_bytes, node.start_byte, node.end_byte)
        return self._simple_type(text)

    _COLLECTION_TYPE_NAMES = frozenset({
        "List", "ArrayList", "LinkedList", "Vector", "Stack",
        "Collection", "Iterable", "Set", "HashSet", "TreeSet",
        "LinkedHashSet", "Queue", "Deque", "ArrayDeque", "PriorityQueue",
    })
    _MAP_TYPE_NAMES = frozenset({
        "Map", "HashMap", "TreeMap", "LinkedHashMap", "ConcurrentHashMap",
        "ConcurrentMap", "SortedMap", "NavigableMap", "EnumMap",
        "Hashtable", "WeakHashMap", "IdentityHashMap",
    })
    _STREAM_TYPE_NAMES = frozenset({"Stream"})
    _OPTIONAL_TYPE_NAMES = frozenset({"Optional"})
    _ENTRY_TYPE_NAMES = frozenset({"Entry"})
    # JDK collection/map/Optional/Stream/Entry methods have no in-repo
    # declaration; never emit them as pending refs on a known JDK receiver.
    _COLLECTION_METHODS = frozenset({
        "forEach", "stream", "parallelStream", "get", "getFirst",
        "getLast", "getOrDefault", "removeIf", "iterator", "spliterator",
        "size", "isEmpty", "contains", "containsAll", "add", "addAll",
        "remove", "removeAll", "retainAll", "clear", "toArray", "sort",
        "listIterator", "subList",
    })
    _MAP_METHODS = frozenset({
        "forEach", "get", "getOrDefault", "put", "putAll", "putIfAbsent",
        "remove", "containsKey", "containsValue", "size", "isEmpty",
        "clear", "keySet", "values", "entrySet", "compute",
        "computeIfAbsent", "computeIfPresent", "merge", "replace",
        "replaceAll",
    })
    _OPTIONAL_METHODS = frozenset({
        "ifPresent", "ifPresentOrElse", "map", "flatMap", "filter",
        "or", "orElse", "orElseGet", "orElseThrow", "get", "isPresent",
        "isEmpty", "stream",
    })
    _STREAM_METHODS = frozenset({
        "map", "filter", "flatMap", "forEach", "forEachOrdered",
        "findFirst", "findAny", "orElse", "orElseGet", "orElseThrow",
        "collect", "toList", "toArray", "count", "distinct", "sorted",
        "limit", "skip", "peek", "anyMatch", "allMatch", "noneMatch",
        "reduce", "min", "max", "boxed", "parallel", "sequential",
        "unordered", "takeWhile", "dropWhile", "mapToInt", "mapToLong",
        "mapToDouble", "flatMapToInt", "flatMapToLong", "flatMapToDouble",
    })
    _ENTRY_METHODS = frozenset({"getKey", "getValue", "setValue"})
    # JDK collection/map methods whose return type is the element/value type.
    # These cannot be user-defined methods on a collection receiver, so their
    # own calls must not be emitted as pending refs.
    _COLLECTION_ELEMENT_METHODS = frozenset({
        "get", "getFirst", "getOrDefault", "getValue",
    })

    @staticmethod
    def _strip_type_prefix(text: str) -> str:
        return re.sub(
            r'^(?:(?:final|@[\w.]+(?:\s*\([^)]*\))?)\s+)*', '', text.strip(),
        ).strip()

    def _declared_type_text(self, raw_type: Optional[str], context: Optional['TraversalContext'] = None) -> Optional[str]:
        """Normalize a declaration's type text, keeping generic arguments.

        ``List<Wallet>`` remains ``List<Wallet>`` so element types can be
        recovered later; raw/unknown types still pass through as ``List``.
        Bare generic type parameters resolve to their declared in-file class
        bound when one is in scope.
        """
        if not raw_type:
            return None
        text = self._strip_type_prefix(raw_type)
        if not text or not self._simple_type(text):
            return None
        if context is not None:
            resolved = self._resolve_java_type_parameter(text, context)
            if resolved:
                return resolved
        return text

    def _resolve_java_type_parameter(self, type_text: str, context: 'TraversalContext') -> Optional[str]:
        """Map a bare type-parameter name to its declared bound, if known."""
        if self._simple_type(type_text) != type_text:
            return None
        for scope in reversed(context.type_param_bounds_stack):
            if type_text in scope:
                return scope[type_text] or None
        return None

    def _java_type_parameter_bounds(self, node, context: 'TraversalContext') -> Dict[str, str]:
        """Declared upper bounds of ``<T extends Wallet>`` known in this file.

        Only a single simple in-file class-like bound qualifies; unbounded
        parameters, generic bounds (``Comparable<T>``), intersection bounds
        and interface bounds stay untyped (empty string blocks outer scopes).
        """
        bounds: Dict[str, str] = {}
        cb = context.content_bytes
        for child in node.children:
            if child.type != 'type_parameters':
                continue
            for tp in child.children:
                if tp.type != 'type_parameter':
                    continue
                name = None
                bound_node = None
                for sub in tp.children:
                    if sub.type in ('type_identifier', 'identifier') and name is None:
                        name = self._slice(cb, sub.start_byte, sub.end_byte)
                    elif sub.type == 'type_bound':
                        bound_node = sub
                if not name:
                    continue
                resolved = ""
                if bound_node is not None:
                    named = [c for c in bound_node.named_children]
                    if len(named) == 1 and named[0].type in ('type_identifier', 'scoped_type_identifier'):
                        bound = self._simple_type(
                            self._slice(cb, named[0].start_byte, named[0].end_byte)
                        )
                        if bound and self._is_in_file_bound_class(bound, context):
                            resolved = bound
                bounds[name] = resolved
        return bounds

    def _is_in_file_bound_class(self, bound: str, context: 'TraversalContext') -> bool:
        kinds = context.declared_type_kinds
        exact = kinds.get(bound)
        if exact is not None:
            return exact in self._BOUND_CLASS_KINDS
        matches = [k for full, k in kinds.items() if full.rsplit('.', 1)[-1] == bound]
        return len(matches) == 1 and matches[0] in self._BOUND_CLASS_KINDS

    def _collect_java_type_kinds(
        self, node, content_bytes: bytes, current_class: Optional[str],
        kinds: Dict[str, str],
    ) -> None:
        if node.type in ('class_declaration', 'interface_declaration', 'enum_declaration', 'record_declaration'):
            name = self._get_java_class_name(node, content_bytes)
            if name:
                full_name = f"{current_class}.{name}" if current_class else name
                kinds[full_name] = self._java_type_kind(node.type)
                current_class = full_name
        for child in node.children:
            self._collect_java_type_kinds(child, content_bytes, current_class, kinds)

    def _collect_java_members(self, node, context: 'TraversalContext',
                              current_class: Optional[str]) -> None:
        """Pre-collect same-file method return types and supertypes.

        This runs before the single traversal so a call earlier in the file
        can resolve a method declared later in the same file (or its
        in-file supertypes). Return types are stored as normalized type
        texts; ``""`` marks a method known to return no usable object type
        (``void``/primitive), which must not be treated as "unknown callee".
        """
        cb = context.content_bytes
        if node.type in ('class_declaration', 'interface_declaration', 'enum_declaration', 'record_declaration'):
            name = self._get_java_class_name(node, cb)
            class_bounds = self._java_type_parameter_bounds(node, context)
            context.type_param_bounds_stack.append(class_bounds)
            try:
                if name:
                    full_name = f"{current_class}.{name}" if current_class else name
                    supertypes = self._get_java_supertypes(node, cb)
                    if supertypes:
                        context.class_supertypes.setdefault(full_name, supertypes)
                    context.method_return_types.setdefault(full_name, {})
                for child in node.children:
                    self._collect_java_members(child, context, full_name if name else current_class)
            finally:
                context.type_param_bounds_stack.pop()
            return
        if node.type == 'method_declaration' and current_class:
            name = self._get_java_method_name(node, cb)
            if name:
                method_bounds = self._java_type_parameter_bounds(node, context)
                context.type_param_bounds_stack.append(method_bounds)
                try:
                    type_node = node.child_by_field_name('type')
                    raw_type = (
                        self._slice(cb, type_node.start_byte, type_node.end_byte).strip()
                        if type_node is not None else ""
                    )
                    if raw_type in self._PRIMITIVE_TYPE_NAMES:
                        ret_type = ""
                    else:
                        ret_type = self._declared_type_text(raw_type, context) or ""
                    context.method_return_types.setdefault(current_class, {}).setdefault(
                        name, set()
                    ).add(ret_type)
                finally:
                    context.type_param_bounds_stack.pop()
            return
        for child in node.children:
            self._collect_java_members(child, context, current_class)

    def _collect_java_field_types(self, node, context: 'TraversalContext',
                                  current_class: Optional[str]) -> None:
        """Pre-collect same-file field declared types, keeping generics."""
        cb = context.content_bytes
        if node.type in ('class_declaration', 'interface_declaration', 'enum_declaration', 'record_declaration'):
            name = self._get_java_class_name(node, cb)
            class_bounds = self._java_type_parameter_bounds(node, context)
            context.type_param_bounds_stack.append(class_bounds)
            try:
                full_name = f"{current_class}.{name}" if (name and current_class) else (name or current_class)
                for child in node.children:
                    self._collect_java_field_types(child, context, full_name)
            finally:
                context.type_param_bounds_stack.pop()
            return
        if node.type == 'field_declaration' and current_class:
            type_node = node.child_by_field_name('type')
            raw_type = (
                self._slice(cb, type_node.start_byte, type_node.end_byte).strip()
                if type_node is not None else ""
            )
            declared = self._declared_type_text(raw_type, context)
            if declared:
                fields = context.class_field_types.setdefault(current_class, {})
                for child in node.children:
                    if child.type == 'variable_declarator':
                        name_node = child.child_by_field_name('name')
                        if name_node is not None:
                            fname = self._slice(cb, name_node.start_byte, name_node.end_byte)
                            fields[fname] = declared
            return
        for child in node.children:
            self._collect_java_field_types(child, context, current_class)

    _PRIMITIVE_TYPE_NAMES = frozenset({
        "void", "boolean", "byte", "short", "int", "long", "float", "double",
        "char",
    })

    def _type_parts(self, type_text: Optional[str]) -> Tuple[Optional[str], List[str]]:
        """Split ``Outer<A, B>`` into (``Outer``, [``A``, ``B``])."""
        if not type_text:
            return None, []
        text = self._strip_type_prefix(type_text)
        if not text:
            return None, []
        lt = text.find('<')
        if lt == -1:
            simple = self._simple_type(text)
            return simple, []
        if not text.rstrip().endswith('>'):
            return None, []
        outer = text[:lt].strip().rsplit('.', 1)[-1].strip()
        if not re.match(r'^[A-Za-z_]\w*$', outer):
            return None, []
        inner = text[lt + 1:text.rfind('>')]
        args: List[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(inner):
            if ch == '<':
                depth += 1
            elif ch == '>':
                depth -= 1
            elif ch == ',' and depth == 0:
                args.append(inner[start:idx].strip())
                start = idx + 1
        args.append(inner[start:].strip())
        return outer, args

    def _normalized_type_arg(self, arg: Optional[str],
                             context: Optional['TraversalContext'] = None) -> Optional[str]:
        if not arg:
            return None
        text = self._strip_type_prefix(arg)
        if not text or text.startswith('?') or '&' in text:
            return None
        simple = self._simple_type(text)
        if not simple or simple == 'Object':
            return None
        if '<' in text:
            return text
        if context is not None:
            if self._type_param_in_scope(simple, context):
                # A generic type parameter is only usable when it has a
                # resolved in-file bound; an unbounded one must not guess.
                return self._resolve_java_type_parameter(simple, context)
        return simple

    def _type_param_in_scope(self, name: str, context: 'TraversalContext') -> bool:
        for scope in reversed(context.type_param_bounds_stack):
            if name in scope:
                return True
        return False

    def _is_collection_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._type_parts(type_text)
        return outer in self._COLLECTION_TYPE_NAMES

    def _is_map_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._type_parts(type_text)
        return outer in self._MAP_TYPE_NAMES

    def _is_stream_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._type_parts(type_text)
        return outer in self._STREAM_TYPE_NAMES

    def _is_optional_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._type_parts(type_text)
        return outer in self._OPTIONAL_TYPE_NAMES

    def _is_jdk_container_type(self, type_text: Optional[str]) -> bool:
        outer, _args = self._type_parts(type_text)
        return (
            outer in self._COLLECTION_TYPE_NAMES
            or outer in self._MAP_TYPE_NAMES
            or outer in self._STREAM_TYPE_NAMES
            or outer in self._OPTIONAL_TYPE_NAMES
            or outer in self._ENTRY_TYPE_NAMES
        )

    def _is_jdk_container_method(self, method_name: Optional[str], receiver_type: Optional[str]) -> bool:
        """True when ``method_name`` is a JDK stdlib method on ``receiver_type``."""
        if not method_name or not receiver_type:
            return False
        outer, _args = self._type_parts(receiver_type)
        if outer in self._COLLECTION_TYPE_NAMES:
            return method_name in self._COLLECTION_METHODS
        if outer in self._MAP_TYPE_NAMES:
            return method_name in self._MAP_METHODS
        if outer in self._OPTIONAL_TYPE_NAMES:
            return method_name in self._OPTIONAL_METHODS
        if outer in self._STREAM_TYPE_NAMES:
            return method_name in self._STREAM_METHODS
        if outer in self._ENTRY_TYPE_NAMES:
            return method_name in self._ENTRY_METHODS
        return False

    def _collection_element_type(self, type_text: Optional[str],
                                 context: Optional['TraversalContext'] = None) -> Optional[str]:
        outer, args = self._type_parts(type_text)
        if outer not in self._COLLECTION_TYPE_NAMES or len(args) != 1:
            return None
        return self._normalized_type_arg(args[0], context)

    def _stream_element_type(self, type_text: Optional[str],
                             context: Optional['TraversalContext'] = None) -> Optional[str]:
        outer, args = self._type_parts(type_text)
        if outer not in self._STREAM_TYPE_NAMES or not args:
            return None
        return self._normalized_type_arg(args[0], context)

    def _optional_value_type(self, type_text: Optional[str],
                             context: Optional['TraversalContext'] = None) -> Optional[str]:
        outer, args = self._type_parts(type_text)
        if outer not in self._OPTIONAL_TYPE_NAMES or len(args) != 1:
            return None
        return self._normalized_type_arg(args[0], context)

    def _map_value_type(self, type_text: Optional[str],
                        context: Optional['TraversalContext'] = None) -> Optional[str]:
        outer, args = self._type_parts(type_text)
        if outer not in self._MAP_TYPE_NAMES or len(args) != 2:
            return None
        return self._normalized_type_arg(args[1], context)

    def _map_key_type(self, type_text: Optional[str],
                      context: Optional['TraversalContext'] = None) -> Optional[str]:
        outer, args = self._type_parts(type_text)
        if outer not in self._MAP_TYPE_NAMES or len(args) != 2:
            return None
        return self._normalized_type_arg(args[0], context)

    def _entry_types(self, type_text: Optional[str],
                     context: Optional['TraversalContext'] = None) -> Tuple[Optional[str], Optional[str]]:
        """For ``Map.Entry<K, V>`` (normalized to ``Entry``), return (K, V)."""
        outer, args = self._type_parts(type_text)
        if outer not in self._ENTRY_TYPE_NAMES or len(args) != 2:
            return None, None
        return (
            self._normalized_type_arg(args[0], context),
            self._normalized_type_arg(args[1], context),
        )

    def _container_element_type(self, type_text: Optional[str],
                                context: Optional['TraversalContext'] = None) -> Optional[str]:
        """Element/value type of a single-argument container (collection, stream, Optional)."""
        if not type_text:
            return None
        for extractor in (
            self._collection_element_type,
            self._stream_element_type,
            self._optional_value_type,
        ):
            element = extractor(type_text, context)
            if element:
                return element
        return None

    def _collect_java_params(self, node, context: 'TraversalContext') -> Dict[str, str]:
        params: Dict[str, str] = {}
        cb = context.content_bytes
        for child in node.children:
            if child.type == 'formal_parameters':
                for param in child.children:
                    if param.type != 'formal_parameter':
                        continue
                    type_node = param.child_by_field_name('type')
                    name_node = param.child_by_field_name('name')
                    raw_type = (
                        self._slice(cb, type_node.start_byte, type_node.end_byte)
                        if type_node is not None else None
                    )
                    type_name = self._declared_type_text(raw_type, context)
                    if type_name and name_node is not None:
                        pname = self._slice(cb, name_node.start_byte, name_node.end_byte)
                        params[pname] = type_name
        return params

    def _record_java_parameter_types(self, node, context: 'TraversalContext', var_types: Dict[str, str]) -> None:
        cb = context.content_bytes
        for param in node.children:
            if param.type != 'formal_parameter':
                continue
            type_node = param.child_by_field_name('type')
            name_node = param.child_by_field_name('name')
            raw_type = (
                self._slice(cb, type_node.start_byte, type_node.end_byte)
                if type_node is not None else None
            )
            type_name = self._declared_type_text(raw_type, context)
            if type_name and name_node is not None:
                pname = self._slice(cb, name_node.start_byte, name_node.end_byte)
                var_types[pname] = type_name

    def _record_java_field_types(self, node, context: 'TraversalContext', current_class: str) -> None:
        cb = context.content_bytes
        type_node = node.child_by_field_name('type')
        raw_type = (
            self._slice(cb, type_node.start_byte, type_node.end_byte).strip()
            if type_node is not None else ""
        )
        type_name = self._declared_type_text(raw_type, context)
        if not type_name:
            return
        # A declared generic container (e.g. ``List<Wallet> list = new
        # ArrayList<>()``) keeps its declared type: the diamond initializer
        # loses the element type, while the declaration carries it.
        keep_declared = bool(
            self._collection_element_type(type_name)
            or self._map_value_type(type_name)
        )
        fields = context.class_fields.setdefault(current_class, {})
        for child in node.children:
            if child.type == 'variable_declarator':
                name_node = child.child_by_field_name('name')
                if name_node is not None:
                    fname = self._slice(cb, name_node.start_byte, name_node.end_byte)
                    fields[fname] = type_name
                value_node = child.child_by_field_name('value')
                if value_node is not None and not keep_declared:
                    inferred = self._infer_java_expression_type(value_node, context, current_class, {})
                    if inferred and name_node is not None:
                        fname = self._slice(cb, name_node.start_byte, name_node.end_byte)
                        fields[fname] = inferred

    def _record_java_local_types(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> None:
        cb = context.content_bytes
        type_node = node.child_by_field_name('type')
        raw_type = self._slice(cb, type_node.start_byte, type_node.end_byte).strip() if type_node else ""
        declared_type = self._declared_type_text(raw_type, context) if raw_type != "var" else None
        for child in node.children:
            if child.type == 'variable_declarator':
                name_node = child.child_by_field_name('name')
                value_node = child.child_by_field_name('value')
                if name_node is None:
                    continue
                vname = self._slice(cb, name_node.start_byte, name_node.end_byte)
                inferred = declared_type or self._infer_java_expression_type(
                    value_node, context, current_class, var_types,
                )
                if inferred:
                    var_types[vname] = inferred
                elif raw_type == "var" and self._is_unknown_container_access(
                    value_node, context, current_class, var_types,
                ):
                    # Raw/wildcard container: element type is unknown; do not
                    # let the unique-method-name fallback guess a receiver.
                    var_types[vname] = self._UNKNOWN_TYPE

    def _record_java_enhanced_for(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> None:
        cb = context.content_bytes
        type_node = node.child_by_field_name('type')
        name_node = node.child_by_field_name('name')
        value_node = node.child_by_field_name('value')
        if name_node is None:
            return
        vname = self._slice(cb, name_node.start_byte, name_node.end_byte)
        raw_type = self._slice(cb, type_node.start_byte, type_node.end_byte).strip() if type_node else ""
        declared_type = self._declared_type_text(raw_type, context) if raw_type != "var" else None
        if declared_type:
            var_types[vname] = declared_type
            return
        raw_value = self._infer_java_expression_type(value_node, context, current_class, var_types)
        if raw_value:
            element_type = self._collection_element_type(raw_value)
            if element_type:
                var_types[vname] = element_type
                return
        if raw_type == "var" and raw_value and self._is_collection_type(raw_value):
            var_types[vname] = self._UNKNOWN_TYPE

    def _is_unknown_container_access(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> bool:
        if node is None or node.type != 'method_invocation':
            return False
        obj_node = node.child_by_field_name('object')
        if obj_node is None:
            return False
        cb = context.content_bytes
        name_node = node.child_by_field_name('name')
        method_name = (
            self._slice(cb, name_node.start_byte, name_node.end_byte)
            if name_node is not None else self._get_called_method_name(node, cb)
        )
        if method_name not in self._COLLECTION_ELEMENT_METHODS:
            return False
        recv_type = self._infer_java_expression_type(obj_node, context, current_class, var_types)
        if not recv_type:
            return False
        return self._is_collection_type(recv_type) or self._is_map_type(recv_type)

    def _is_jdk_collection_element_access(
        self,
        method_name: Optional[str],
        receiver_type: Optional[str],
    ) -> bool:
        if method_name not in self._COLLECTION_ELEMENT_METHODS:
            return False
        if not receiver_type:
            return False
        return self._is_collection_type(receiver_type) or self._is_map_type(receiver_type)

    def _record_java_field_assignment(
        self,
        node,
        context: 'TraversalContext',
        current_class: str,
        var_types: Dict[str, str],
    ) -> None:
        left = node.child_by_field_name('left')
        right = node.child_by_field_name('right')
        if left is None or right is None:
            return
        field_name = None
        if left.type == 'identifier':
            field_name = self._slice(context.content_bytes, left.start_byte, left.end_byte)
        elif left.type == 'field_access':
            obj = left.child_by_field_name('object')
            field = left.child_by_field_name('field')
            if obj is not None and obj.type == 'this' and field is not None:
                field_name = self._slice(context.content_bytes, field.start_byte, field.end_byte)
        if not field_name:
            return
        inferred = self._infer_java_expression_type(right, context, current_class, var_types)
        if inferred:
            context.class_fields.setdefault(current_class, {})[field_name] = inferred

    def _infer_java_expression_type(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        if node is None:
            return None
        cb = context.content_bytes
        if node.type == 'object_creation_expression':
            type_node = node.child_by_field_name('type')
            if type_node is not None:
                raw_type = self._slice(cb, type_node.start_byte, type_node.end_byte).strip()
                outer, args = self._type_parts(raw_type)
                if outer:
                    if args and any(a for a in args):
                        return f"{outer}<{', '.join(args)}>"
                    return outer
            return self._get_constructed_type_name(node, cb)
        if node.type == 'identifier':
            name = self._slice(cb, node.start_byte, node.end_byte)
            if not name:
                return None
            if name in var_types:
                return var_types[name] or None
            if current_class:
                fields = context.class_fields.get(current_class) or {}
                if name in fields:
                    return fields[name] or None
            return None
        if node.type == 'this':
            return current_class.split('.')[-1] if current_class else None
        if node.type == 'field_access':
            obj = node.child_by_field_name('object')
            field = node.child_by_field_name('field')
            if field is None:
                return None
            if obj is not None and obj.type == 'this' and current_class:
                fields = context.class_fields.get(current_class) or {}
                fname = self._slice(cb, field.start_byte, field.end_byte)
                return fields.get(fname)
            return None
        if node.type == 'cast_expression':
            type_node = node.child_by_field_name('type')
            return self._type_text_from_node(type_node, cb)
        if node.type == 'parenthesized_expression':
            for child in node.children:
                if child.type not in ('(', ')') and child.is_named:
                    return self._infer_java_expression_type(child, context, current_class, var_types)
        if node.type == 'method_invocation':
            obj_node = node.child_by_field_name('object')
            if obj_node is None:
                return None
            name_node = node.child_by_field_name('name')
            method_name = (
                self._slice(cb, name_node.start_byte, name_node.end_byte)
                if name_node is not None else self._get_called_method_name(node, cb)
            )
            recv_type = self._infer_java_expression_type(
                obj_node, context, current_class, var_types,
            )
            if not recv_type:
                return None
            return self._java_method_return_type(
                method_name, recv_type, node, context, current_class, var_types,
            )
        return None

    # ── Lambda / container receiver typing ─────────────────────────

    def _lambda_param_types(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Dict[str, str]:
        """Bind lambda parameter names to receiver element types.

        Element sources:
        - ``xs.forEach(w -> ...)`` where ``xs`` is ``List/Set/Collection/
          Iterable<Wallet>`` -> ``w: Wallet``
        - ``m.forEach((k, v) -> ...)`` where ``m`` is ``Map<K, V>`` ->
          ``k: K`, ``v: V``
        - ``o.ifPresent(w -> ...)`` / ``Optional.map/filter/flatMap`` ->
          ``w: T``
        - ``s.stream().filter(w -> ...).findFirst().ifPresent(w -> ...)``:
          Stream adapters keep the element type.
        - Explicit parameter types ``(Wallet w) -> ...`` always win.
        - Unbound/raw/wildcard/generic-``T`` containers produce no binding.
        """
        cb = context.content_bytes
        params_node = node.child_by_field_name('parameters')
        if params_node is None:
            for child in node.children:
                if child.type in ('formal_parameters', 'inferred_parameters'):
                    params_node = child
                    break
        if params_node is None:
            return {}

        # Explicitly typed parameters win regardless of the receiver.
        explicit: List[Optional[str]] = []
        explicit_names: List[str] = []
        if params_node.type == 'formal_parameters':
            for param in params_node.children:
                if param.type != 'formal_parameter':
                    continue
                name_node = param.child_by_field_name('name')
                if name_node is None:
                    continue
                explicit_names.append(
                    self._slice(cb, name_node.start_byte, name_node.end_byte)
                )
                type_node = param.child_by_field_name('type')
                raw_type = (
                    self._slice(cb, type_node.start_byte, type_node.end_byte).strip()
                    if type_node is not None else ""
                )
                declared = (
                    self._declared_type_text(raw_type, context)
                    if raw_type and raw_type != "var" else None
                )
                explicit.append(declared)
            if explicit_names and any(t for t in explicit):
                return {
                    name: t for name, t in zip(explicit_names, explicit) if t
                }
            inferred_count = len(explicit_names)
        elif params_node.type == 'inferred_parameters':
            inferred_count = 0
            for child in params_node.children:
                if child.type == 'identifier':
                    explicit_names.append(
                        self._slice(cb, child.start_byte, child.end_byte)
                    )
                    inferred_count += 1
        elif params_node.type == 'identifier':
            explicit_names = [self._slice(cb, params_node.start_byte, params_node.end_byte)]
            inferred_count = 1
        else:
            return {}
        if not explicit_names:
            return {}

        element_types = self._lambda_invocation_element_types(
            node, context, current_class, var_types, inferred_count,
        )
        if not element_types:
            return {}
        return {
            name: etype
            for name, etype in zip(explicit_names, element_types)
            if etype
        }

    def _lambda_invocation_element_types(
        self,
        lambda_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
        param_count: int,
    ) -> List[Optional[str]]:
        """Element type(s) for the lambda at the call site enclosing it."""
        cb = context.content_bytes
        parent = lambda_node.parent
        # Walk up through parenthesized/cast wrappers to the argument_list.
        while parent is not None and parent.type not in ('argument_list', 'method_invocation'):
            parent = parent.parent
        invocation = None
        if parent is not None and parent.type == 'argument_list':
            if parent.parent is not None and parent.parent.type == 'method_invocation':
                invocation = parent.parent
        elif parent is not None and parent.type == 'method_invocation':
            invocation = parent
        if invocation is None:
            return []

        obj_node = invocation.child_by_field_name('object')
        if obj_node is None:
            return []
        name_node = invocation.child_by_field_name('name')
        method_name = (
            self._slice(cb, name_node.start_byte, name_node.end_byte)
            if name_node is not None else self._get_called_method_name(invocation, cb)
        )
        if not method_name:
            return []

        recv_type = self._infer_java_expression_type(
            obj_node, context, current_class, var_types,
        )
        if not recv_type:
            return []

        if self._is_map_type(recv_type):
            if method_name == 'forEach' and param_count == 2:
                return [
                    self._map_key_type(recv_type, context),
                    self._map_value_type(recv_type, context),
                ]
            return []
        if self._is_optional_type(recv_type):
            if method_name in ('ifPresent', 'ifPresentOrElse', 'map', 'flatMap', 'filter'):
                return [self._optional_value_type(recv_type, context)]
            return []
        if self._is_stream_type(recv_type):
            if method_name in self._STREAM_METHODS and param_count == 1:
                return [self._stream_element_type(recv_type, context)]
            return []
        if self._is_collection_type(recv_type):
            if method_name in ('forEach', 'removeIf') and param_count == 1:
                return [self._collection_element_type(recv_type, context)]
            return []
        return []

    def _lambda_mapped_type(
        self,
        element_type: Optional[str],
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Inferred return type of a ``map(lambda)`` on a stream/optional.

        Binds the lambda's first parameter to ``element_type`` and resolves
        the expression body's type. Unknown element or body types return
        ``None`` (never guesses).
        """
        if not element_type or node is None:
            return None
        args_node = node.child_by_field_name('arguments')
        if args_node is None:
            return None
        for arg in args_node.named_children:
            if arg.type != 'lambda_expression':
                continue
            params_node = arg.child_by_field_name('parameters')
            if params_node is None:
                for child in arg.children:
                    if child.type in ('formal_parameters', 'inferred_parameters', 'identifier'):
                        params_node = child
                        break
            if params_node is None:
                return None
            param_name = None
            if params_node.type == 'identifier':
                param_name = context.text(params_node)
            else:
                for child in params_node.named_children:
                    if child.type == 'identifier':
                        param_name = context.text(child)
                        break
                    if child.type == 'formal_parameter':
                        name_node = child.child_by_field_name('name')
                        if name_node is not None:
                            param_name = context.text(name_node)
                            break
            if not param_name:
                return None
            body = arg.child_by_field_name('body')
            if body is None:
                for child in reversed(arg.children):
                    if child.type not in ('->', 'block') and child.is_named:
                        body = child
                        break
            if body is None or body.type == 'block':
                return None
            bound_vars = dict(var_types)
            bound_vars[param_name] = element_type
            return self._infer_java_expression_type(
                body, context, current_class, bound_vars,
            )
        return None

    def _java_method_return_type(
        self,
        method_name: Optional[str],
        recv_type: Optional[str],
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Return type of ``recv_type.method_name(...)`` when known.

        JDK container adapters use the receiver's generic arguments; same-file
        methods use their pre-collected declared return type. Returns None
        when unknown (never guesses).
        """
        if not method_name or not recv_type:
            return None
        cb = context.content_bytes
        outer, _args = self._type_parts(recv_type)
        # JDK container methods.
        if outer in self._COLLECTION_TYPE_NAMES:
            if method_name in ('get', 'getFirst', 'getLast'):
                return self._collection_element_type(recv_type, context)
            if method_name in ('stream', 'parallelStream'):
                element = self._collection_element_type(recv_type, context)
                return f"Stream<{element}>" if element else "Stream"
            return None
        if outer in self._MAP_TYPE_NAMES:
            if method_name == 'get':
                return self._map_value_type(recv_type, context)
            if method_name == 'getOrDefault':
                return self._map_value_type(recv_type, context)
            if method_name == 'keySet':
                key = self._map_key_type(recv_type, context)
                return f"Set<{key}>" if key else None
            if method_name == 'values':
                value = self._map_value_type(recv_type, context)
                return f"Collection<{value}>" if value else None
            if method_name == 'entrySet':
                key = self._map_key_type(recv_type, context)
                value = self._map_value_type(recv_type, context)
                if key or value:
                    return f"Entry<{key or '?'}, {value or '?'}>"
                return None
            return None
        if outer in self._OPTIONAL_TYPE_NAMES:
            if method_name in ('map', 'flatMap'):
                mapped = self._lambda_mapped_type(
                    self._optional_value_type(recv_type, context),
                    node, context, current_class, var_types,
                )
                return f"Optional<{mapped}>" if mapped else None
            if method_name in ('or', 'filter'):
                return None
            if method_name in ('orElse', 'orElseGet', 'orElseThrow', 'get'):
                return self._optional_value_type(recv_type, context)
            return None
        if outer in self._STREAM_TYPE_NAMES:
            element = self._stream_element_type(recv_type, context)
            if method_name in (
                'filter', 'sorted', 'distinct', 'limit', 'skip', 'peek',
                'parallel', 'sequential', 'unordered', 'takeWhile', 'dropWhile',
            ):
                return recv_type
            if method_name in ('findFirst', 'findAny'):
                return f"Optional<{element}>" if element else "Optional"
            if method_name == 'map':
                mapped = self._lambda_mapped_type(
                    element, node, context, current_class, var_types,
                )
                return f"Stream<{mapped}>" if mapped else None
            if method_name == 'flatMap':
                return None
            if method_name in ('forEach', 'forEachOrdered', 'toList', 'collect',
                               'count', 'anyMatch', 'allMatch', 'noneMatch', 'reduce'):
                return None
            return None
        if outer in self._ENTRY_TYPE_NAMES:
            key, value = self._entry_types(recv_type, context)
            if method_name == 'getKey':
                return key
            if method_name == 'getValue':
                return value
            return None

        # Same-file method declaration.
        simple = self._simple_type(recv_type)
        if simple:
            classes = [
                key for key in context.method_return_types
                if key == simple or key.endswith(f".{simple}")
            ]
            if current_class and current_class in context.method_return_types:
                prefix = f"{current_class}.{simple}"
                if prefix in context.method_return_types and prefix not in classes:
                    classes.append(prefix)
            for cls in classes:
                methods = context.method_return_types.get(cls) or {}
                if method_name in methods:
                    returns = methods[method_name]
                    if len(returns) == 1:
                        ret = next(iter(returns))
                        return ret or None
                    return None
                for sup in context.class_supertypes.get(cls) or []:
                    for sup_key in context.method_return_types:
                        if sup_key != sup and not sup_key.endswith(f".{sup}"):
                            continue
                        sup_methods = context.method_return_types.get(sup_key) or {}
                        if method_name in sup_methods:
                            returns = sup_methods[method_name]
                            if len(returns) == 1:
                                ret = next(iter(returns))
                                return ret or None
                            return None
        # Cross-file receiver type: defer the chain marker to the builder,
        # which resolves the callee's stored signature. Never guess for
        # standard-library leaf types or an anonymous/untyped receiver.
        if simple and simple not in self._NON_CHAIN_TYPE_NAMES and node is not None:
            obj_node = node.child_by_field_name('object')
            if obj_node is not None:
                return f"__chain__:{simple}.{method_name}"
        return None

    _NON_CHAIN_TYPE_NAMES = frozenset({
        "String", "Object", "Integer", "Long", "Double", "Float", "Short",
        "Byte", "Boolean", "Character", "Number", "StringBuilder",
        "StringBuffer", "Class", "Enum", "Void", "Math", "System",
        "Thread", "Exception", "RuntimeException", "Throwable", "Error",
    })

    def _get_java_supertypes(self, node, content_bytes: bytes) -> List[str]:
        result: List[str] = []
        for child in node.children:
            if child.type == 'superclass':
                for sub in child.children:
                    if sub.is_named:
                        name = self._simple_type(self._slice(content_bytes, sub.start_byte, sub.end_byte))
                        if name:
                            result.append(name)
            elif child.type == 'super_interfaces':
                for sub in child.children:
                    if sub.type == 'type_list':
                        for t in sub.children:
                            name = self._simple_type(self._slice(content_bytes, t.start_byte, t.end_byte))
                            if name:
                                result.append(name)
        return result

    def _resolve_java_invocation_targets(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        var_types: Dict[str, str],
        caller: Optional[str] = None,
    ) -> List[str]:
        cb = context.content_bytes
        obj_node = node.child_by_field_name('object')
        name_node = node.child_by_field_name('name')
        if name_node is not None:
            method_name = self._slice(cb, name_node.start_byte, name_node.end_byte)
        else:
            method_name = self._get_called_method_name(node, cb)
        if not method_name:
            return []

        if obj_node is None:
            # Unqualified call: it can only target the enclosing class, a
            # supertype or a static import — never an unrelated class in
            # another file. Resolved in _finalize_pending_calls once the
            # whole file's methods/supertypes are known.
            if current_class and caller:
                context.unqualified_calls.add((caller, current_class, method_name))
                return [method_name]
            return []

        if obj_node.type == 'identifier':
            raw_obj_name = self._slice(cb, obj_node.start_byte, obj_node.end_byte)
            if raw_obj_name in var_types and not var_types[raw_obj_name]:
                return []
        object_type = self._infer_java_expression_type(obj_node, context, current_class, var_types)
        if self._is_jdk_collection_element_access(method_name, object_type):
            # JDK collection/map element accessors (List.get, Map.getOrDefault,
            # ...) have no in-repo declaration; emitting them as pending would
            # leave bogus `List.get`/`Map.get` entries for call chains like
            # `items.get(0).pay()`.
            return []
        if self._is_jdk_container_method(method_name, object_type):
            # Other JDK container/stream/optional methods (stream, map,
            # forEach, findFirst, ifPresent, ...) likewise have no in-repo
            # declaration.
            return []
        receiver_name = None
        if obj_node.type == 'this':
            if current_class and caller:
                context.this_calls.add((caller, current_class, method_name))
            return []
        if obj_node.type == 'super':
            if current_class and caller:
                context.super_calls.add((caller, current_class, method_name))
            return []
        if object_type:
            receiver_name = self._simple_type(object_type) or object_type
        elif obj_node.type == 'identifier':
            raw = self._slice(cb, obj_node.start_byte, obj_node.end_byte)
            if raw[:1].isupper():
                receiver_name = raw

        if receiver_name:
            simple_receiver = receiver_name.rsplit('.', 1)[-1]
            return [f"{simple_receiver}.{method_name}"]

        # Receiver type unknown (e.g. untyped call chain): only resolve when
        # the method name is unique within this file; never emit a bare name.
        suffix = f".{method_name}"
        in_file_matches = [
            name for name, sid in context.symbol_lookup.items()
            if name.endswith(suffix)
            and context.symbols.get(sid) is not None
            and context.symbols[sid].type == "method"
        ]
        if len(in_file_matches) == 1:
            return [in_file_matches[0]]
        return []

    def _queue_java_call(self, context: 'TraversalContext', caller: str, called: str) -> None:
        key = (caller, called)
        if key not in context.pending_call_set:
            context.pending_call_set.add(key)
            context.pending_calls.append(key)

    def _finalize_pending_calls(self, context: 'TraversalContext') -> None:
        """Normalize pending targets against the complete file symbol table.

        Unqualified and ``this.`` calls resolve to the enclosing class (or a
        supertype / static import); ``super.`` calls resolve to a supertype;
        unknown targets are dropped so bare method names never leak into the
        global suffix index.
        """
        def _resolve_in_class(caller_class: str, method_name: str, explicit_self: bool) -> Optional[str]:
            simple_class = caller_class.split('.')[-1]
            own = context.class_methods.get(caller_class) or set()
            supers = context.class_supertypes.get(caller_class) or []
            if method_name in own or any(
                n.endswith(f".{simple_class}.{method_name}") for n in context.symbol_lookup
            ):
                return f"{simple_class}.{method_name}"
            if explicit_self:
                return f"{supers[0]}.{method_name}" if supers else f"{simple_class}.{method_name}"
            for supertype in supers:
                if method_name in (context.class_methods.get(supertype) or set()):
                    return f"{supertype}.{method_name}"
            if supers:
                # Inherited from a superclass declared in another file.
                return f"{supers[0]}.{method_name}"
            return None

        deferred_callers = {
            caller for caller, _cls, _m in (
                context.unqualified_calls | context.this_calls | context.super_calls
            )
        }
        normalized: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()

        def _emit(caller: str, target: str) -> None:
            key = (caller, target)
            if key not in seen:
                seen.add(key)
                normalized.append(key)

        for caller, called in context.pending_calls:
            if "." not in called and caller in deferred_callers:
                continue
            _emit(caller, called)

        for caller, caller_class, method_name in context.unqualified_calls:
            target = _resolve_in_class(caller_class, method_name, False)
            if target is None:
                for imported in context.static_imports:
                    if imported.endswith(f".{method_name}") or imported.endswith(".*"):
                        owner = imported.rsplit(".", 1)[0].rsplit(".", 1)[-1]
                        target = f"{owner}.{method_name}"
                        break
            if target:
                _emit(caller, target)
        for caller, caller_class, method_name in context.this_calls:
            target = _resolve_in_class(caller_class, method_name, True)
            if target:
                _emit(caller, target)
        for caller, caller_class, method_name in context.super_calls:
            supers = context.class_supertypes.get(caller_class) or []
            if not supers:
                continue
            target = None
            for supertype in supers:
                if method_name in (context.class_methods.get(supertype) or set()):
                    target = f"{supertype}.{method_name}"
                    break
            if target is None:
                target = f"{supers[0]}.{method_name}"
            _emit(caller, target)
        context.pending_calls[:] = normalized


class TraversalContext:
    """Context object to pass state during single-pass traversal.

    ``content_bytes`` is the UTF-8 encoding fed to tree-sitter and must
    be the source of truth for any text extraction: all
    ``start_byte``/``end_byte`` offsets returned by the parser index
    into this buffer. Slicing the ``str`` form with those offsets is a
    correctness bug on any file containing non-ASCII characters.
    """

    def __init__(self, content: str, content_bytes: bytes, file_path: str,
                 symbols: Dict, functions: List, classes: List, imports: List,
                 symbol_lookup: Dict):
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
        # Type inference state (per file) used to qualify receiver calls.
        self.class_fields: Dict[str, Dict[str, str]] = {}
        self.class_methods: Dict[str, Set[str]] = {}
        self.class_supertypes: Dict[str, List[str]] = {}
        self.static_imports: List[str] = []
        self.unqualified_calls: Set[Tuple[str, str, str]] = set()
        self.this_calls: Set[Tuple[str, str, str]] = set()
        self.super_calls: Set[Tuple[str, str, str]] = set()
        # Full/simple type name -> declaration kind, for bound validation.
        self.declared_type_kinds: Dict[str, str] = {}
        # Generic type-parameter bounds in scope: [{"T": "Wallet"}, ...]
        # (class scope pushed first, method scope on top; "" blocks outer).
        self.type_param_bounds_stack: List[Dict[str, str]] = []
        # Pre-collected same-file member info for return-chain inference:
        # class -> {method_name: {normalized return type or "" if void}}.
        self.method_return_types: Dict[str, Dict[str, Set[str]]] = {}
        # Pre-collected same-file field type texts (normalized, generics kept).
        self.class_field_types: Dict[str, Dict[str, str]] = {}
        # Method return type currently being traversed (for `return expr`).
        self.current_method_return_types: List[Optional[str]] = []

    def text(self, node) -> str:
        """Return the text covered by ``node`` as a Python ``str`` by
        slicing :attr:`content_bytes` with tree-sitter's byte offsets
        and decoding as UTF-8. ``errors='replace'`` keeps malformed
        byte sequences from crashing parse_file on edge-case inputs.
        """
        return self.content_bytes[node.start_byte:node.end_byte].decode(
            'utf-8', errors='replace',
        )