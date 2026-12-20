"""
JavaScript parsing strategy using tree-sitter.
"""

import logging
import re
from typing import Dict, List, Tuple, Optional, Set

import tree_sitter
from tree_sitter_javascript import language

from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo
from .js_import_paths import (
    current_project_root,
    follow_cjs_reexports,
    resolve_import_target,
    resolve_module_base,
)

logger = logging.getLogger(__name__)

# Synthetic module-level caller mirroring the PHP/TS strategies so top-level
# calls resolve through the refs table instead of leaking ``file:line``
# pseudo-callers.
FILE_SCOPE_NAME = "__file_scope__"

# Marker stored in ``variable_scopes`` for a local initialized from an
# imported call whose return type is unknown. Receiver resolution drops the
# qualifier so the resolver can fall back to the bare method name.
_OPAQUE_TYPE = "__opaque__"


class TraversalContext:
    """Mutable state shared across one JavaScript parse traversal."""

    def __init__(
        self,
        content: str,
        content_bytes: bytes,
        file_path: str,
        symbols: Dict[str, SymbolInfo],
        functions: List[str],
        classes: List[str],
        imports: List[str],
        exports: List[str],
        symbol_lookup: Dict[str, str],
        pending_calls: List[Tuple[str, str]],
        pending_call_set: Set[Tuple[str, str]],
        variable_scopes: List[Dict[str, str]],
        instance_fields: Dict[str, Dict[str, str]],
        project_root: Optional[str] = None,
    ):
        self.content = content
        self.content_bytes = content_bytes
        self.file_path = file_path
        self.project_root = project_root
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.exports = exports
        self.symbol_lookup = symbol_lookup
        self.pending_calls = pending_calls
        self.pending_call_set = pending_call_set
        self.variable_scopes = variable_scopes
        self.instance_fields = instance_fields
        # Import alias map: local binding -> original imported name.
        self.import_aliases: Dict[str, str] = {}
        # Local bindings introduced by import statements (named/default
        # bindings and namespace aliases), used to flag locals initialized
        # from imported factory calls whose return type is unknown.
        self.imported_bindings: Set[str] = set()
        self.imported_namespaces: Set[str] = set()
        # Imported binding name -> (module_base, symbol_name). Emits
        # module-qualified calls so same-named symbols in unrelated modules
        # never receive false caller edges.
        self.imported_targets: Dict[str, Tuple[str, str]] = {}
        # Namespace import local name -> module_base.
        self.imported_namespace_bases: Dict[str, str] = {}
        # File-local top-level declarations that shadow imports.
        self.local_decl_names: Set[str] = set()
        # Class -> base class name (for ``super`` resolution).
        self.class_bases: Dict[str, str] = {}
        # Class -> declared method names (source-order-independent
        # in-class bare call lookup).
        self.class_methods: Dict[str, Set[str]] = {}
        # Lazily created module-level pseudo-symbol (``__file_scope__``).
        self.file_scope_symbol_id: Optional[str] = None
        # Object-literal variables -> {prop: Type}
        # (`const o = { wallet: new Wallet() }` -> {"o": {"wallet": "Wallet"}}).
        self.object_props: Dict[str, Dict[str, str]] = {}
        # Function/method name (qualified, with bare fallback) -> declared or
        # inferred return type (explicit JSDoc ``@returns {Type}`` or
        # ``return new Type()`` / ``return Type.make()`` body inference).
        # ``None`` marks an ambiguous bare name (conflicting return types).
        self.function_return_types: Dict[str, Optional[str]] = {}


class JavaScriptParsingStrategy(ParsingStrategy):
    """JavaScript-specific parsing strategy using tree-sitter."""

    def __init__(self):
        self.js_language = tree_sitter.Language(language())

    def get_language_name(self) -> str:
        return "javascript"

    def get_supported_extensions(self) -> List[str]:
        return ['.js', '.jsx', '.mjs', '.cjs']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse JavaScript file using tree-sitter."""
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        imports: List[str] = []
        exports: List[str] = []
        symbol_lookup: Dict[str, str] = {}
        pending_calls: List[Tuple[str, str]] = []
        pending_call_set: Set[Tuple[str, str]] = set()
        variable_scopes: List[Dict[str, str]] = [{}]
        # class_name -> {prop_name -> type_name}. Populated pre-traversal
        # from each class's field definitions and constructor body so
        # ``this.<prop>.foo()`` calls inside methods resolve to the
        # owning class's method (classic Node.js DI). Scoped per
        # ``parse_file`` call so concurrent threads do not collide.
        instance_fields: Dict[str, Dict[str, str]] = {}

        parser = tree_sitter.Parser(self.js_language)
        # Encode once and share with tree-sitter. All start_byte/end_byte
        # offsets emitted by the parser index into this exact UTF-8
        # buffer; slicing the decoded ``str`` with those offsets
        # silently mangles symbol names and signatures whenever the file
        # contains non-ASCII bytes. Helpers below consume ``content_bytes``
        # directly and decode only when returning text to callers.
        content_bytes = content.encode('utf-8')
        tree = parser.parse(content_bytes)
        context = TraversalContext(
            content=content,
            content_bytes=content_bytes,
            file_path=file_path,
            symbols=symbols,
            functions=functions,
            classes=classes,
            imports=imports,
            exports=exports,
            symbol_lookup=symbol_lookup,
            pending_calls=pending_calls,
            pending_call_set=pending_call_set,
            variable_scopes=variable_scopes,
            instance_fields=instance_fields,
            project_root=current_project_root(),
        )
        self._precollect_imports(tree.root_node, context)
        self._collect_local_declarations(tree.root_node, context)
        self._precollect_function_return_types(tree.root_node, context)
        self._traverse_js_node(tree.root_node, context)

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports,
            exports=exports
        )

        if pending_calls:
            file_info.pending_calls = pending_calls

        return symbols, file_info

    # ── Traversal ─────────────────────────────────────────────────────

    def _traverse_js_node(
        self,
        node,
        context: TraversalContext,
        current_function: Optional[str] = None,
        current_class: Optional[str] = None,
    ):
        """Traverse JavaScript AST node and collect symbols and relationships."""
        content = context.content_bytes
        node_type = node.type

        if node_type == 'function_declaration':
            name = self._get_function_name(node, content)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_js_function_signature(node, content)
                )
                context.symbol_lookup[name] = symbol_id
                context.functions.append(name)
                function_id = f"{context.file_path}::{name}"
                self._traverse_function_body(
                    node, context, function_id, current_class
                )
            return

        if node_type == 'class_declaration':
            name = self._get_class_name(node, content)
            if name:
                self._register_class(node, context, name, current_function, current_class)
            return

        if node_type == 'class':
            name = self._get_class_name(node, content)
            if not name and node.parent is not None and node.parent.type == 'export_statement':
                if any(child.type == 'default' for child in node.parent.children):
                    name = 'default'
            if name:
                self._register_class(node, context, name, current_function, current_class)
            else:
                for child in node.children:
                    self._traverse_js_node(
                        child, context,
                        current_function=current_function,
                        current_class=current_class,
                    )
            return

        if node_type == 'function_expression' or node_type == 'function':
            name = self._get_function_name(node, content)
            is_default_export = (
                node.parent is not None
                and node.parent.type == 'export_statement'
                and any(child.type == 'default' for child in node.parent.children)
            )
            if not name and is_default_export:
                name = 'default'
            elif name and not is_default_export:
                # Named function expressions are not module exports; keep
                # calls attributed to the enclosing caller.
                name = None
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_js_function_signature(node, content),
                )
                context.symbol_lookup[name] = symbol_id
                context.functions.append(name)
                function_id = f"{context.file_path}::{name}"
                self._traverse_function_body(
                    node, context, function_id, current_class
                )
                return
            self._traverse_function_body(node, context, current_function, current_class)
            return

        if node_type == 'method_definition':
            method_name = self._get_method_name(node, content)
            parent_is_class_body = (
                node.parent is not None and node.parent.type == 'class_body'
            )
            if method_name and current_class and parent_is_class_body:
                full_name = f"{current_class}.{method_name}"
                symbol_id = self._create_symbol_id(context.file_path, full_name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="method",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_js_function_signature(node, content)
                )
                context.symbol_lookup[full_name] = symbol_id
                # Index the bare method name too, stripping any getter/setter
                # keyword so ``value`` still resolves while get/set symbols
                # stay distinct.
                bare_name = method_name.split(' ', 1)[-1]
                context.symbol_lookup.setdefault(bare_name, symbol_id)
                context.functions.append(full_name)
                context.class_methods.setdefault(current_class, set()).add(bare_name)
                function_id = f"{context.file_path}::{full_name}"
                self._traverse_function_body(
                    node, context, function_id, current_class
                )
            else:
                # Object-literal / non-class method: do not register as a
                # class method, but traverse the body with the enclosing
                # caller so calls are still captured.
                self._traverse_function_body(
                    node, context, current_function, current_class
                )
            return

        if node_type == 'field_definition':
            value_node = node.child_by_field_name('value')
            if value_node is None:
                for child in node.children:
                    if child.type in ('arrow_function', 'function_expression', 'function'):
                        value_node = child
                        break
            if value_node is None:
                return
            parent_is_class_body = (
                node.parent is not None and node.parent.type == 'class_body'
            )
            field_name = self._get_field_name(node, content)
            if (
                parent_is_class_body
                and current_class
                and field_name
                and value_node.type in ('arrow_function', 'function_expression', 'function')
            ):
                full_name = f"{current_class}.{field_name}"
                symbol_id = self._create_symbol_id(context.file_path, full_name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="method",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_js_function_signature(node, content),
                )
                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup.setdefault(field_name, symbol_id)
                context.functions.append(full_name)
                context.class_methods.setdefault(current_class, set()).add(field_name)
                function_id = f"{context.file_path}::{full_name}"
                self._traverse_function_body(
                    value_node, context, function_id, current_class
                )
                return
            self._traverse_js_node(
                value_node, context,
                current_function=current_function,
                current_class=current_class,
            )
            return

        if node_type in ['lexical_declaration', 'variable_declaration']:
            for child in node.children:
                if child.type != 'variable_declarator':
                    self._traverse_js_node(
                        child, context,
                        current_function=current_function,
                        current_class=current_class,
                    )
                    continue

                name_node = child.child_by_field_name('name')
                value_node = child.child_by_field_name('value')
                if not name_node:
                    continue

                if current_function is not None:
                    # Inside a function: do not register nested arrows as
                    # module-level symbols. Mark identifier locals so
                    # callback detection does not treat them as references,
                    # capture local-variable types, and traverse with the
                    # enclosing caller.
                    if name_node.type == 'identifier':
                        local_name = self._get_node_text(name_node, content)
                        self._set_variable_type(
                            context.variable_scopes, local_name, 'local'
                        )
                        inferred = self._infer_expression_type(value_node, content, context)
                        if inferred:
                            self._set_variable_type(
                                context.variable_scopes, local_name,
                                self._normalize_type_ref(context, inferred),
                            )
                        elif value_node is not None and value_node.type == 'object':
                            obj_props = self._object_literal_props(
                                value_node, content, context
                            )
                            if obj_props:
                                context.object_props[local_name] = obj_props
                        elif self._is_imported_call(value_node, context):
                            self._set_variable_type(
                                context.variable_scopes, local_name, _OPAQUE_TYPE
                            )
                    elif name_node.type in ['array_pattern', 'object_pattern']:
                        self._capture_destructured_local_types(
                            name_node, value_node, context, current_class
                        )
                    if value_node:
                        self._traverse_js_node(
                            value_node, context,
                            current_function=current_function,
                            current_class=current_class,
                        )
                    continue

                if name_node.type in ['array_pattern', 'object_pattern']:
                    self._capture_destructured_local_types(
                        name_node, value_node, context, current_class
                    )
                    if value_node:
                        self._traverse_js_node(
                            value_node, context,
                            current_function=current_function,
                            current_class=current_class,
                        )
                    continue

                name = self._get_node_text(name_node, content)

                if value_node and value_node.type in ['arrow_function', 'function_expression', 'function']:
                    symbol_id = self._create_symbol_id(context.file_path, name)
                    signature = self._get_node_text(child, content).split('\n')[0].strip()
                    context.symbols[symbol_id] = SymbolInfo(
                        type="function",
                        file=context.file_path,
                        line=child.start_point[0] + 1,
                        end_line=child.end_point[0] + 1,
                        signature=signature
                    )
                    context.symbol_lookup[name] = symbol_id
                    context.functions.append(name)
                    function_id = f"{context.file_path}::{name}"
                    self._traverse_function_body(
                        value_node, context, function_id, current_class
                    )
                elif value_node and value_node.type == 'class':
                    self._register_class(
                        value_node, context, name, current_function, current_class
                    )
                else:
                    inferred = self._infer_expression_type(value_node, content, context)
                    if inferred:
                        self._set_variable_type(
                            context.variable_scopes, name,
                            self._normalize_type_ref(context, inferred),
                        )
                    elif value_node is not None and value_node.type == 'object':
                        obj_props = self._object_literal_props(
                            value_node, content, context
                        )
                        if obj_props:
                            context.object_props[name] = obj_props
                    elif self._is_imported_call(value_node, context):
                        self._set_variable_type(
                            context.variable_scopes, name, _OPAQUE_TYPE
                        )
                    if value_node:
                        self._traverse_js_node(
                            value_node, context,
                            current_function=current_function,
                            current_class=current_class,
                        )
            return

        if node_type == 'arrow_function':
            self._traverse_function_body(
                node, context, current_function, current_class
            )
            return

        if node_type == 'call_expression':
            if self._handle_prototype_object_assign(node, context):
                return
            if self._handle_module_call(node, context):
                return
            caller = current_function or self._ensure_file_scope_symbol(context)
            called = self._resolve_called_function(
                node, context, current_class
            )
            if caller and called:
                self._register_call(context, caller, called)
            if caller:
                self._collect_callback_arguments(
                    node, context, caller, current_class
                )
            for child in node.children:
                self._traverse_js_node(
                    child, context,
                    current_function=current_function,
                    current_class=current_class,
                )
            return

        if node_type == 'new_expression':
            caller = self._edge_caller(context, current_function, current_class, node)
            class_name = self._resolve_new_class_name(node, context)
            if caller and class_name:
                self._register_call(context, caller, class_name)
            for child in node.children:
                self._traverse_js_node(
                    child, context,
                    current_function=current_function,
                    current_class=current_class,
                )
            return

        if node_type in ('jsx_opening_element', 'jsx_self_closing_element'):
            name_node = node.child_by_field_name('name')
            if name_node is not None:
                component = self._resolve_argument_reference(
                    name_node, context, current_class
                )
                if component:
                    head = component.split('.', 1)[0]
                    if head and head[0].islower() and head.isidentifier():
                        component = None
                if component:
                    component = self._resolve_import_local(context, component)
                    caller = self._edge_caller(context, current_function, current_class, node)
                    self._register_call(context, caller, component)
            for child in node.children:
                self._traverse_js_node(
                    child, context,
                    current_function=current_function,
                    current_class=current_class,
                )
            return

        if node_type == 'expression_statement':
            for child in node.children:
                if child.type == 'assignment_expression':
                    if self._handle_cjs_export(child, context):
                        return
                    if self._handle_prototype_method(child, context):
                        return
                    break
                call_node = self._unwrap_call_expression(child)
                if (
                    call_node is not None
                    and self._handle_prototype_object_assign(call_node, context)
                ):
                    return

        if node_type == 'import_statement':
            context.imports.append(self._get_node_text(node, content))
            self._collect_import_aliases(node, context)
            return

        if node_type == 'export_statement':
            context.exports.append(self._get_node_text(node, content))
            for child in node.children:
                self._traverse_js_node(
                    child, context,
                    current_function=current_function,
                    current_class=current_class,
                )
            return

        for child in node.children:
            self._traverse_js_node(
                child, context,
                current_function=current_function,
                current_class=current_class,
            )

    # ── Class registration & helpers ─────────────────────────────────

    def _register_class(
        self,
        node,
        context: TraversalContext,
        name: str,
        current_function: Optional[str],
        current_class: Optional[str],
    ) -> None:
        symbol_id = self._create_symbol_id(context.file_path, name)
        context.symbols[symbol_id] = SymbolInfo(
            type="class",
            file=context.file_path,
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
        )
        context.symbol_lookup[name] = symbol_id
        context.classes.append(name)
        base_name = self._extract_class_base_name(node, context)
        if base_name:
            context.class_bases[name] = base_name
        self._capture_class_instance_fields(
            node, context.content_bytes, name, context.instance_fields
        )
        self._collect_class_method_names(node, context, name)
        for child in node.children:
            self._traverse_js_node(
                child, context,
                current_function=current_function,
                current_class=name,
            )

    def _collect_class_method_names(
        self,
        class_node,
        context: TraversalContext,
        class_name: str,
    ) -> None:
        """Pre-pass: record declared method names so bare in-class calls
        resolve to ``Class.method`` regardless of source order."""
        methods = context.class_methods.setdefault(class_name, set())
        stack = [class_node]
        while stack:
            cur = stack.pop()
            if cur.type == 'class_body':
                for member in cur.children:
                    if member.type == 'method_definition':
                        method_name = self._get_method_name(
                            member, context.content_bytes
                        )
                        if method_name:
                            methods.add(method_name.split(' ', 1)[-1])
                continue
            for child in cur.children:
                stack.append(child)

    def _extract_class_base_name(self, node, context: TraversalContext) -> Optional[str]:
        for child in node.children:
            if child.type != 'class_heritage':
                continue
            stack = [child]
            while stack:
                cur = stack.pop(0)
                if cur.type == 'member_expression':
                    prop = cur.child_by_field_name('property')
                    if prop is None:
                        for sub in cur.children:
                            if sub.type in ('property_identifier', 'identifier'):
                                prop = sub
                                break
                    if prop is not None:
                        return self._get_node_text(prop, context.content_bytes)
                if cur.type == 'identifier':
                    return self._get_node_text(cur, context.content_bytes)
                for sub in cur.children:
                    stack.append(sub)
        return None

    def _traverse_function_body(
        self,
        node,
        context: TraversalContext,
        current_function: Optional[str],
        current_class: Optional[str],
    ) -> None:
        """Traverse a function-like node, marking parameters as locals."""
        param_names = self._collect_param_names(node, context)
        context.variable_scopes.append({n: 'param' for n in param_names})
        try:
            for child in node.children:
                self._traverse_js_node(
                    child, context,
                    current_function=current_function,
                    current_class=current_class,
                )
        finally:
            context.variable_scopes.pop()

    def _collect_param_names(self, node, context: TraversalContext) -> Set[str]:
        content = context.content_bytes
        names: Set[str] = set()
        params_node = node.child_by_field_name('parameters')
        if params_node is None:
            for child in node.children:
                if child.type == 'formal_parameters':
                    params_node = child
                    break
        if params_node is not None:
            for param in params_node.children:
                self._collect_pattern_identifiers(param, content, names)
        else:
            for child in node.children:
                if child.type == 'identifier':
                    names.add(self._get_node_text(child, content))
                    break
        return names

    def _collect_pattern_identifiers(self, pattern, content: bytes, names: Set[str]) -> None:
        if pattern is None:
            return
        if pattern.type == 'identifier':
            names.add(self._get_node_text(pattern, content))
            return
        if pattern.type == 'assignment_pattern':
            left = pattern.child_by_field_name('left')
            if left is None:
                for child in pattern.children:
                    if child.is_named:
                        left = child
                        break
            self._collect_pattern_identifiers(left, content, names)
            return
        if pattern.type == 'rest_pattern':
            for child in pattern.children:
                self._collect_pattern_identifiers(child, content, names)
            return
        if pattern.type in ('object_pattern', 'array_pattern'):
            for child in pattern.children:
                if child.type == 'pair_pattern':
                    value = child.child_by_field_name('value')
                    if value is None:
                        named = [c for c in child.children if c.is_named]
                        value = named[-1] if named else None
                    self._collect_pattern_identifiers(value, content, names)
                    continue
                if child.type == 'shorthand_property_identifier_pattern':
                    names.add(self._get_node_text(child, content))
                    continue
                self._collect_pattern_identifiers(child, content, names)

    def _get_field_name(self, node, content: bytes) -> Optional[str]:
        for child in node.children:
            if child.type in ('property_identifier', 'private_property_identifier'):
                return self._normalize_private_name(
                    self._get_node_text(child, content)
                )
        return None

    @staticmethod
    def _normalize_private_name(name: str) -> str:
        return name[1:] if name.startswith('#') else name

    def _ensure_file_scope_symbol(self, context: TraversalContext) -> str:
        if context.file_scope_symbol_id is not None:
            return context.file_scope_symbol_id
        symbol_id = self._create_symbol_id(context.file_path, FILE_SCOPE_NAME)
        context.symbols[symbol_id] = SymbolInfo(
            type="module",
            file=context.file_path,
            line=1,
            end_line=1,
            signature=f"<file scope {context.file_path}>",
            docstring=None,
        )
        context.symbol_lookup[FILE_SCOPE_NAME] = symbol_id
        context.file_scope_symbol_id = symbol_id
        return symbol_id

    def _edge_caller(
        self,
        context: TraversalContext,
        current_function: Optional[str],
        current_class: Optional[str],
        node,
    ) -> str:
        if current_function:
            return current_function
        if current_class:
            return f"{context.file_path}::{current_class}"
        return self._ensure_file_scope_symbol(context)

    # ── Imports / aliases ─────────────────────────────────────────────

    def _handle_module_call(self, node, context: TraversalContext) -> bool:
        """Capture ``require('./x')`` / dynamic ``import('./x')``."""
        function_node = node.child_by_field_name('function')
        if function_node is None and node.children:
            function_node = node.children[0]
        if function_node is None:
            return False
        if function_node.type == 'identifier':
            fn_name = self._get_node_text(function_node, context.content_bytes)
        elif function_node.type == 'import':
            fn_name = 'import'
        else:
            return False
        if fn_name not in ('require', 'import'):
            return False
        arguments_node = node.child_by_field_name('arguments')
        if arguments_node is None:
            for child in node.children:
                if child.type == 'arguments':
                    arguments_node = child
                    break
        if arguments_node is None:
            return False
        string_arg = None
        for arg in arguments_node.children:
            if arg.type == 'string':
                string_arg = arg
                break
        if string_arg is None:
            return False
        text = self._get_node_text(string_arg, context.content_bytes)
        if len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
            text = text[1:-1]
        if text:
            context.imports.append(text)
        return True

    def _precollect_imports(self, root_node, context: TraversalContext) -> None:
        """Record import bindings before the main traversal (imports are
        hoisted in ES modules). Re-visiting them during traversal is
        idempotent."""
        for child in root_node.children:
            if child.type == 'import_statement':
                self._collect_import_aliases(child, context)
        self._precollect_require_bindings(root_node, context)

    def _precollect_require_bindings(self, root_node, context: TraversalContext) -> None:
        """Record ``const x = require('./mod')`` namespace bindings and
        their destructured members before traversal.

        Call sites may precede the declaration in source order (function
        hoisting), and shorthand require bindings are also used by the
        callback collector.
        """
        content = context.content_bytes
        stack = [root_node]
        while stack:
            cur = stack.pop()
            if cur.type == 'variable_declarator':
                self._register_require_declarator(cur, context, content)
            for child in cur.children:
                stack.append(child)

    def _require_specifier(self, value_node, content: bytes) -> Optional[str]:
        """Return the literal specifier of ``require('./x')``, else None."""
        return self._module_call_specifier(value_node, content, ('require', 'import'))

    def _module_call_specifier(
        self,
        value_node,
        content: bytes,
        callees: Tuple[str, ...],
    ) -> Optional[str]:
        """Return the literal specifier of ``require('./x')`` /
        ``import('./x')`` (optionally awaited), else None."""
        if value_node is None:
            return None
        if value_node.type == 'await_expression':
            for child in value_node.children:
                if child.is_named:
                    value_node = child
                    break
        if value_node is None or value_node.type != 'call_expression':
            return None
        function_node = value_node.child_by_field_name('function')
        if function_node is None or function_node.type not in ('identifier', 'import'):
            return None
        if function_node.type == 'identifier':
            callee = self._get_node_text(function_node, content)
            if callee not in callees:
                return None
        elif 'import' not in callees:
            return None
        arguments_node = value_node.child_by_field_name('arguments')
        if arguments_node is None:
            for child in value_node.children:
                if child.type == 'arguments':
                    arguments_node = child
                    break
        if arguments_node is None:
            return None
        for arg in arguments_node.children:
            if arg.type == 'string':
                text = self._get_node_text(arg, content)
                if len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
                    text = text[1:-1]
                return text or None
        return None

    def _register_require_declarator(
        self,
        declarator_node,
        context: TraversalContext,
        content: bytes,
    ) -> None:
        """Resolve ``require('./mod')`` / ``await import('./mod')`` bindings
        (namespace + destructured).

        ``const svc = require('./mod')`` binds the module namespace;
        ``const { charge, fee: pay } = require('./mod')`` binds members.
        The resolved module base / target lets calls stay module-qualified
        even when several modules export the same name.
        """
        specifier = self._require_specifier(
            declarator_node.child_by_field_name('value'), content
        )
        if not specifier:
            return
        name_node = declarator_node.child_by_field_name('name')
        if name_node is None:
            return
        root = context.project_root
        file_path = context.file_path
        if not root:
            return
        if name_node.type == 'identifier':
            local = self._get_node_text(name_node, content)
            default_target = resolve_import_target(
                file_path, specifier, "default", root,
            )
            if default_target:
                # ``module.exports = function/class X`` (or ES default):
                # calling the binding calls X directly.
                context.imported_targets.setdefault(local, default_target)
                context.imported_bindings.add(local)
                return
            base = resolve_module_base(file_path, specifier, root)
            if base:
                base = follow_cjs_reexports(base, root) or base
                context.imported_namespace_bases.setdefault(local, base)
                context.imported_bindings.add(local)
            return
        if name_node.type != 'object_pattern':
            return
        for member in name_node.children:
            if member.type == 'shorthand_property_identifier_pattern':
                original = local = self._get_node_text(member, content)
            elif member.type == 'pair_pattern':
                key_node = member.child_by_field_name('key')
                value_node = member.child_by_field_name('value')
                if key_node is None or value_node is None:
                    named = [c for c in member.children if c.is_named]
                    if len(named) < 2:
                        continue
                    key_node, value_node = named[0], named[-1]
                if key_node.type not in (
                    'property_identifier', 'identifier', 'string',
                ):
                    continue
                original = self._get_node_text(key_node, content).strip("'\"")
                if value_node.type != 'identifier':
                    continue
                local = self._get_node_text(value_node, content)
            else:
                continue
            if not local or not original:
                continue
            context.imported_bindings.add(local)
            context.import_aliases.setdefault(local, original)
            target = resolve_import_target(file_path, specifier, original, root)
            if target:
                context.imported_targets.setdefault(local, target)
                context.imported_targets.setdefault(original, target)

    def _handle_prototype_method(self, assign_node, context: TraversalContext) -> bool:
        """Register prototype methods as ``Class.method`` symbols.

        Covers ``Foo.prototype.bar = function () {}`` (and arrow/function
        expressions) plus the static form ``Foo.bar = function () {}``.
        Returns True when the RHS was consumed as such a method.
        """
        content = context.content_bytes
        lhs = assign_node.child_by_field_name('left')
        rhs = assign_node.child_by_field_name('right')
        if lhs is None or rhs is None:
            named = [c for c in assign_node.children if c.is_named]
            if len(named) < 2:
                return False
            lhs, rhs = named[0], named[-1]
        if lhs.type != 'member_expression':
            return False

        property_node = lhs.child_by_field_name('property')
        object_node = lhs.child_by_field_name('object')
        if property_node is None or object_node is None:
            return False

        prototype_class = self._prototype_class_name(lhs, content)
        if prototype_class and rhs.type == 'object':
            # ``Foo.prototype = { bar() {}, baz: fn }``
            return self._register_prototype_literal_methods(
                prototype_class,
                rhs,
                context,
            )

        if rhs.type not in ('function_expression', 'arrow_function', 'function'):
            return False
        member = self._get_node_text(property_node, content)
        if not member or member == 'constructor':
            return False

        class_name: Optional[str] = None
        if object_node.type == 'member_expression':
            # ``Foo.prototype.bar = fn``
            inner_obj = object_node.child_by_field_name('object')
            inner_prop = object_node.child_by_field_name('property')
            if (
                inner_obj is not None
                and inner_obj.type == 'identifier'
                and inner_prop is not None
                and self._get_node_text(inner_prop, content) == 'prototype'
            ):
                class_name = self._get_node_text(inner_obj, content)
        elif object_node.type == 'identifier':
            head = self._get_node_text(object_node, content)
            # ``Foo.bar = fn`` (static method), skip ``module.exports``-style
            # lowercase helpers that are not types.
            if head[:1].isupper():
                class_name = head
        if not class_name:
            return False

        full_name = f"{class_name}.{member}"
        symbol_id = self._create_symbol_id(context.file_path, full_name)
        context.symbols[symbol_id] = SymbolInfo(
            type="method",
            file=context.file_path,
            line=assign_node.start_point[0] + 1,
            end_line=rhs.end_point[0] + 1,
            signature=self._get_js_function_signature(rhs, content),
        )
        context.symbol_lookup[full_name] = symbol_id
        context.functions.append(full_name)
        context.class_methods.setdefault(class_name, set()).add(member)
        function_id = f"{context.file_path}::{full_name}"
        self._traverse_function_body(rhs, context, function_id, None)
        return True

    def _prototype_class_name(self, node, content: bytes) -> Optional[str]:
        """Return ``X`` for a plain ``X.prototype`` member expression."""
        if node is None or node.type != 'member_expression':
            return None
        obj = node.child_by_field_name('object')
        prop = node.child_by_field_name('property')
        if obj is None or prop is None:
            return None
        if obj.type != 'identifier':
            return None
        if self._get_node_text(prop, content) != 'prototype':
            return None
        name = self._get_node_text(obj, content)
        return name or None

    def _unwrap_call_expression(self, node):
        """Unwrap parenthesized/awaited expressions to a ``call_expression``."""
        while node is not None and node.type in (
            'parenthesized_expression', 'await_expression',
        ):
            inner = None
            for child in node.children:
                if child.is_named:
                    inner = child
                    break
            node = inner
        if node is not None and node.type == 'call_expression':
            return node
        return None

    def _handle_prototype_object_assign(
        self,
        call_node,
        context: TraversalContext,
    ) -> bool:
        """Register methods from ``Object.assign(X.prototype, { ... })``."""
        content = context.content_bytes
        function_node = call_node.child_by_field_name('function')
        if function_node is None and call_node.children:
            function_node = call_node.children[0]
        if (
            function_node is None
            or function_node.type != 'member_expression'
            or self._get_node_text(function_node, content) != 'Object.assign'
        ):
            return False
        arguments_node = call_node.child_by_field_name('arguments')
        if arguments_node is None:
            for child in call_node.children:
                if child.type == 'arguments':
                    arguments_node = child
                    break
        if arguments_node is None:
            return False
        args = [c for c in arguments_node.children if c.is_named]
        if len(args) < 2:
            return False
        class_name = self._prototype_class_name(args[0], content)
        if class_name is None or args[1].type != 'object':
            return False
        return self._register_prototype_literal_methods(
            class_name, args[1], context,
        )

    def _register_prototype_literal_methods(
        self,
        class_name: str,
        literal_node,
        context: TraversalContext,
    ) -> bool:
        """Register function-valued members of a prototype object literal as
        ``Class.method`` symbols and traverse their bodies."""
        content = context.content_bytes
        registered = False
        for member in literal_node.children:
            if member.type == 'method_definition':
                key_node = None
                for child in member.children:
                    if child.type in (
                        'property_identifier',
                        'private_property_identifier',
                    ):
                        key_node = child
                        break
                if key_node is None:
                    continue
                name = self._get_node_text(key_node, content)
                if not name or name == 'constructor':
                    continue
                self._register_prototype_member(
                    class_name, name, member, member, context,
                )
                registered = True
            elif member.type == 'pair':
                key_node = member.child_by_field_name('key')
                value_node = member.child_by_field_name('value')
                if key_node is None or value_node is None:
                    named = [c for c in member.children if c.is_named]
                    if len(named) < 2:
                        continue
                    key_node, value_node = named[0], named[-1]
                if key_node.type not in (
                    'property_identifier', 'identifier', 'string',
                ):
                    continue
                if value_node.type not in (
                    'function_expression', 'arrow_function', 'function',
                ):
                    continue
                name = self._get_node_text(key_node, content).strip("'\"")
                if not name or name == 'constructor':
                    continue
                self._register_prototype_member(
                    class_name, name, member, value_node, context,
                )
                registered = True
        return registered

    def _register_prototype_member(
        self,
        class_name: str,
        member: str,
        node,
        value_node,
        context: TraversalContext,
    ) -> None:
        content = context.content_bytes
        full_name = f"{class_name}.{member}"
        symbol_id = self._create_symbol_id(context.file_path, full_name)
        context.symbols[symbol_id] = SymbolInfo(
            type="method",
            file=context.file_path,
            line=node.start_point[0] + 1,
            end_line=value_node.end_point[0] + 1,
            signature=self._get_js_function_signature(node, content),
        )
        context.symbol_lookup[full_name] = symbol_id
        context.functions.append(full_name)
        context.class_methods.setdefault(class_name, set()).add(member)
        function_id = f"{context.file_path}::{full_name}"
        self._traverse_function_body(value_node, context, function_id, None)

    def _handle_cjs_export(self, assign_node, context: TraversalContext) -> bool:
        """Register symbols for CommonJS export assignments.

        Covers ``exports.x = fn``, ``module.exports.x = fn``,
        ``module.exports = fn/class`` and members of
        ``module.exports = { x, y() {}, z: fn }``. Returns True when the
        assignment was a CommonJS export (its RHS has been traversed).
        """
        content = context.content_bytes
        lhs = assign_node.child_by_field_name('left')
        rhs = assign_node.child_by_field_name('right')
        if lhs is None or rhs is None:
            named = [c for c in assign_node.children if c.is_named]
            if len(named) < 2:
                return False
            lhs, rhs = named[0], named[-1]
        if lhs.type != 'member_expression':
            return False

        export_name: Optional[str] = None
        property_node = lhs.child_by_field_name('property')
        object_node = lhs.child_by_field_name('object')
        if object_node is not None and object_node.type == 'member_expression':
            # module.exports.name = ...
            inner_obj = object_node.child_by_field_name('object')
            inner_prop = object_node.child_by_field_name('property')
            if (
                inner_obj is not None
                and inner_obj.type == 'identifier'
                and self._get_node_text(inner_obj, content) == 'module'
                and inner_prop is not None
                and self._get_node_text(inner_prop, content) == 'exports'
                and property_node is not None
            ):
                export_name = self._get_node_text(property_node, content)
            else:
                # Not module.exports (e.g. ``Money.prototype.charge = fn``):
                # do not treat arbitrary chained assignments as a default export.
                return False
        elif object_node is not None and object_node.type == 'identifier':
            head = self._get_node_text(object_node, content)
            if head == 'module' and property_node is not None:
                if self._get_node_text(property_node, content) != 'exports':
                    return False
            elif head == 'exports' and property_node is not None:
                export_name = self._get_node_text(property_node, content)
            else:
                return False
        else:
            return False

        if export_name is None:
            # ``module.exports = <value>``
            return self._register_cjs_default_export(rhs, context)
        return self._register_cjs_named_export(
            export_name, rhs, assign_node.start_point[0] + 1, context
        )

    def _register_cjs_named_export(
        self,
        name: str,
        value_node,
        line: int,
        context: TraversalContext,
    ) -> bool:
        content = context.content_bytes
        if value_node.type in ('arrow_function', 'function_expression', 'function'):
            symbol_id = self._create_symbol_id(context.file_path, name)
            context.symbols[symbol_id] = SymbolInfo(
                type="function",
                file=context.file_path,
                line=line,
                end_line=value_node.end_point[0] + 1,
                signature=self._get_js_function_signature(value_node, content),
            )
            context.symbol_lookup[name] = symbol_id
            context.functions.append(name)
            function_id = f"{context.file_path}::{name}"
            self._traverse_function_body(
                value_node, context, function_id, None
            )
            return True
        if value_node.type == 'class':
            self._register_class(value_node, context, name, None, None)
            return True
        self._traverse_js_node(value_node, context)
        return True

    def _register_cjs_default_export(self, value_node, context: TraversalContext) -> bool:
        content = context.content_bytes
        if value_node.type in ('arrow_function', 'function_expression', 'function'):
            name = self._get_function_name(value_node, content) or 'default'
            symbol_id = self._create_symbol_id(context.file_path, name)
            context.symbols[symbol_id] = SymbolInfo(
                type="function",
                file=context.file_path,
                line=value_node.start_point[0] + 1,
                end_line=value_node.end_point[0] + 1,
                signature=self._get_js_function_signature(value_node, content),
            )
            context.symbol_lookup[name] = symbol_id
            context.functions.append(name)
            function_id = f"{context.file_path}::{name}"
            self._traverse_function_body(
                value_node, context, function_id, None
            )
            return True
        if value_node.type == 'class':
            name = self._get_class_name(value_node, content) or 'default'
            self._register_class(value_node, context, name, None, None)
            return True
        if value_node.type == 'object':
            for member in value_node.children:
                self._register_cjs_object_member(member, context)
            return True
        self._traverse_js_node(value_node, context)
        return True

    def _register_cjs_object_member(self, member, context: TraversalContext) -> None:
        content = context.content_bytes
        if member.type == 'method_definition':
            name = self._get_method_name(member, content)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=member.start_point[0] + 1,
                    end_line=member.end_point[0] + 1,
                    signature=self._get_js_function_signature(member, content),
                )
                context.symbol_lookup.setdefault(name, symbol_id)
                context.functions.append(name)
                function_id = f"{context.file_path}::{name}"
                self._traverse_function_body(
                    member, context, function_id, None
                )
            return
        if member.type == 'pair':
            key_node = member.child_by_field_name('key')
            value_node = member.child_by_field_name('value')
            if key_node is None or value_node is None:
                named = [c for c in member.children if c.is_named]
                if len(named) < 2:
                    return
                key_node, value_node = named[0], named[-1]
            if key_node.type not in ('property_identifier', 'identifier', 'string'):
                return
            name = self._get_node_text(key_node, content).strip("'\"")
            if not name:
                return
            if value_node.type in ('arrow_function', 'function_expression', 'function'):
                self._register_cjs_named_export(
                    name, value_node, member.start_point[0] + 1, context
                )
            elif value_node.type == 'class':
                self._register_class(value_node, context, name, None, None)
            else:
                self._traverse_js_node(value_node, context)
            return
        if member.type == 'shorthand_property_identifier':
            return
        if member.type == 'spread_element':
            for child in member.children:
                self._traverse_js_node(child, context)
            return

    def _collect_local_declarations(self, root_node, context: TraversalContext) -> None:
        """Record top-level local declaration names for shadowing checks."""
        content = context.content_bytes

        def handle(node) -> None:
            node_type = node.type
            if node_type in ('function_declaration',):
                name = self._get_function_name(node, content)
                if name:
                    context.local_decl_names.add(name)
                return
            if node_type == 'class_declaration':
                name = self._get_class_name(node, content)
                if name:
                    context.local_decl_names.add(name)
                return
            if node_type in ('lexical_declaration', 'variable_declaration'):
                for child in node.children:
                    if child.type == 'variable_declarator':
                        name_node = child.child_by_field_name('name')
                        # ``const svc = require('./mod')`` binds a module
                        # namespace (an import, not a local shadow).
                        if self._require_specifier(
                            child.child_by_field_name('value'), content
                        ):
                            continue
                        if name_node is not None and name_node.type == 'identifier':
                            context.local_decl_names.add(
                                self._get_node_text(name_node, content)
                            )
                return
            if node_type == 'export_statement':
                for child in node.children:
                    handle(child)

        for child in root_node.children:
            handle(child)

    def _imported_qualified(self, context: TraversalContext, name: Optional[str]) -> Optional[str]:
        """Return ``module_base.symbol`` for an imported name, else None."""
        if not name or name in context.local_decl_names:
            return None
        target = context.imported_targets.get(name)
        if target:
            # Empty symbol marks a namespace binding (``export * as ns`` /
            # ``require('./mod')``); the member is qualified separately.
            return f"{target[0]}.{target[1]}" if target[1] else target[0]
        base = context.imported_namespace_bases.get(name)
        if base:
            return base
        return None

    def _resolve_import_local(self, context: TraversalContext, name: Optional[str]) -> Optional[str]:
        """Qualify an imported binding, falling back to the alias mapping."""
        if not name:
            return name
        if name in context.local_decl_names:
            return name
        if '.' in name:
            head, rest = name.split('.', 1)
            head_qualified = self._imported_qualified(context, head)
            if head_qualified:
                return f"{head_qualified}.{rest}"
            return self._apply_import_alias(context, name)
        qualified = self._imported_qualified(context, name)
        if qualified:
            return qualified
        return self._apply_import_alias(context, name)

    def _normalize_type_ref(self, context: TraversalContext, raw: Optional[str]) -> Optional[str]:
        """Normalize a type reference to ``Class`` or ``module_base.Class``."""
        if not raw:
            return raw
        if '.' in raw:
            head, rest = raw.split('.', 1)
            qualified_head = self._imported_qualified(context, head)
            if qualified_head:
                return f"{qualified_head}.{rest}"
            return raw
        qualified = self._imported_qualified(context, raw)
        if qualified:
            return qualified
        return self._apply_import_alias(context, raw)

    def _collect_import_aliases(self, node, context: TraversalContext) -> None:
        content = context.content_bytes
        specifier = None
        source_node = node.child_by_field_name('source')
        if source_node is not None:
            text = self._get_node_text(source_node, content)
            if len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
                text = text[1:-1]
            specifier = text
        root = context.project_root
        file_path = context.file_path
        base = resolve_module_base(file_path, specifier, root) if (root and specifier) else None
        for child in node.children:
            if child.type != 'import_clause':
                continue
            for sub in child.children:
                if sub.type == 'identifier':
                    name = self._get_node_text(sub, content)
                    context.import_aliases.setdefault(name, name)
                    context.imported_bindings.add(name)
                    if root and specifier:
                        target = resolve_import_target(
                            file_path, specifier, "default", root,
                        )
                        if target:
                            context.imported_targets.setdefault(name, target)
                elif sub.type == 'namespace_import':
                    for ident in sub.children:
                        if ident.type == 'identifier':
                            name = self._get_node_text(ident, content)
                            context.import_aliases.setdefault(name, name)
                            context.imported_namespaces.add(name)
                            if base:
                                context.imported_namespace_bases.setdefault(name, base)
                elif sub.type == 'named_imports':
                    for spec in sub.children:
                        if spec.type != 'import_specifier':
                            continue
                        original_node = spec.child_by_field_name('name')
                        alias_node = spec.child_by_field_name('alias')
                        if original_node is None:
                            idents = [c for c in spec.children if c.type == 'identifier']
                            if idents:
                                original_node = idents[0]
                            else:
                                continue
                        if alias_node is None:
                            idents = [c for c in spec.children if c.type == 'identifier']
                            if len(idents) >= 2:
                                alias_node = idents[1]
                        original = self._get_node_text(original_node, content)
                        local = (
                            self._get_node_text(alias_node, content)
                            if alias_node is not None else original
                        )
                        context.import_aliases[local] = original
                        context.imported_bindings.add(local)
                        if root and specifier:
                            target = resolve_import_target(
                                file_path, specifier, original, root,
                            )
                            if target:
                                context.imported_targets[local] = target
                                context.imported_targets.setdefault(original, target)

    def _apply_import_alias(self, context: TraversalContext, name: Optional[str]) -> Optional[str]:
        if not name:
            return name
        if '.' in name:
            head, rest = name.split('.', 1)
            mapped = context.import_aliases.get(head)
            if mapped and mapped != head:
                return f"{mapped}.{rest}"
            return name
        return context.import_aliases.get(name, name)

    # ── Call registration & resolution ────────────────────────────────

    def _register_call(self, context: TraversalContext, caller: str, called: str) -> None:
        resolved_name = called
        if called in context.symbol_lookup:
            symbol_id = context.symbol_lookup[called]
            symbol_info = context.symbols[symbol_id]
            if caller not in symbol_info.called_by:
                symbol_info.called_by.append(caller)
            # Still queue the resolved qualified name so in-file edges also
            # land in the SQLite `refs` table (the resolver reads refs).
            resolved_name = self._qualified_symbol_name(symbol_id) or called

        key = (caller, resolved_name)
        if key not in context.pending_call_set:
            context.pending_call_set.add(key)
            context.pending_calls.append(key)

    @staticmethod
    def _qualified_symbol_name(symbol_id: str) -> Optional[str]:
        if not symbol_id or "::" not in symbol_id:
            return None
        return symbol_id.split("::", 1)[1] or None

    def _collect_callback_arguments(
        self,
        call_node,
        context: TraversalContext,
        caller: str,
        current_class: Optional[str],
    ) -> None:
        """Capture identifier callbacks passed as call expression arguments."""
        arguments_node = call_node.child_by_field_name('arguments')
        if not arguments_node:
            return

        for argument in arguments_node.children:
            if not getattr(argument, "is_named", False):
                continue
            # Do not treat a local/parameter identifier passed as a value
            # (``handle(user, data)``) as a callback reference.
            if argument.type == 'identifier':
                name = self._get_node_text(argument, context.content_bytes)
                if self._is_local_or_param(context, name):
                    continue
                name = self._resolve_import_local(context, name)
                self._register_call(context, caller, name)
                continue
            callback_name = self._resolve_argument_reference(
                argument, context, current_class
            )
            if not callback_name:
                continue
            callback_name = self._resolve_import_local(context, callback_name)
            self._register_call(context, caller, callback_name)

    def _is_local_or_param(self, context: TraversalContext, name: str) -> bool:
        for scope in reversed(context.variable_scopes):
            if name in scope:
                return True
        return False

    def _resolve_argument_reference(
        self,
        node,
        context: TraversalContext,
        current_class: Optional[str],
    ) -> Optional[str]:
        """Resolve a potential callback/JSX reference expression."""
        content = context.content_bytes
        node_type = node.type

        if node_type == 'identifier':
            return self._resolve_import_local(
                context, self._get_node_text(node, content)
            )

        if node_type == 'member_expression':
            property_node = node.child_by_field_name('property')
            if property_node is None:
                for child in node.children:
                    if child.type in (
                        'property_identifier',
                        'private_property_identifier',
                        'identifier',
                    ):
                        property_node = child
                        break
            if property_node is None:
                return None
            property_name = self._normalize_private_name(
                self._get_node_text(property_node, content)
            )
            qualifier_node = node.child_by_field_name('object')
            qualifier = self._resolve_member_qualifier(
                qualifier_node, context, current_class
            )
            if not qualifier:
                for child in node.children:
                    if child is property_node:
                        continue
                    qualifier = self._resolve_member_qualifier(
                        child, context, current_class
                    )
                    if qualifier:
                        break
            if qualifier:
                return f"{qualifier}.{property_name}"
            return property_name

        return None

    def _resolve_called_function(
        self,
        node,
        context: TraversalContext,
        current_class: Optional[str],
    ) -> Optional[str]:
        content = context.content_bytes
        function_node = node.child_by_field_name('function')
        if function_node is None and node.children:
            function_node = node.children[0]
        if function_node is None:
            return None

        if function_node.type == 'identifier':
            raw_name = self._get_node_text(function_node, content)
            name = self._apply_import_alias(context, raw_name)
            if current_class:
                qualified = f"{current_class}.{name}"
                if qualified in context.symbol_lookup:
                    return qualified
                if name in context.class_methods.get(current_class, set()):
                    return qualified
            return self._resolve_import_local(context, raw_name)

        if function_node.type == 'member_expression':
            property_node = function_node.child_by_field_name('property')
            if property_node is None:
                for child in function_node.children:
                    if child.type in (
                        'property_identifier',
                        'private_property_identifier',
                        'identifier',
                    ):
                        property_node = child
                        break
            if property_node is None:
                return None

            property_name = self._normalize_private_name(
                self._get_node_text(property_node, content)
            )
            qualifier_node = function_node.child_by_field_name('object')
            if (
                qualifier_node is not None
                and qualifier_node.type == 'super'
                and current_class
            ):
                base = context.class_bases.get(current_class)
                if base:
                    return self._resolve_import_local(context, f"{base}.{property_name}")
            qualifier = self._resolve_member_qualifier(
                qualifier_node, context, current_class
            )
            if not qualifier:
                for child in function_node.children:
                    if child is property_node:
                        continue
                    qualifier = self._resolve_member_qualifier(
                        child, context, current_class
                    )
                    if qualifier:
                        break
            if qualifier:
                return f"{qualifier}.{property_name}"
            return property_name

        return None

    def _unwrap_expression(self, node):
        """Strip parenthesized-expression wrappers."""
        while node is not None and node.type == 'parenthesized_expression':
            inner = None
            for child in node.children:
                if child.is_named:
                    inner = child
                    break
            if inner is None:
                return None
            node = inner
        return node

    def _resolve_member_qualifier(
        self,
        node,
        context: TraversalContext,
        current_class: Optional[str],
    ) -> Optional[str]:
        content = context.content_bytes
        node = self._unwrap_expression(node)
        if node is None:
            return None
        node_type = node.type
        if node_type == 'this':
            return current_class
        if node_type == 'super':
            return current_class

        if node_type == 'call_expression':
            # ``require('./mod').member()``: qualify through the required
            # module base.
            specifier = self._require_specifier(node, content)
            if specifier:
                base = resolve_module_base(
                    context.file_path, specifier, context.project_root,
                )
                if base:
                    return base
            return None

        if node_type == 'identifier':
            name = self._get_node_text(node, content)
            if self._is_opaque_variable(context.variable_scopes, name):
                # Opaque imported-call local: drop the receiver so suffix
                # resolution can try the bare method name.
                return None
            var_type = self._lookup_variable_type(context.variable_scopes, name)
            if var_type:
                return self._normalize_type_ref(context, var_type)
            return self._resolve_import_local(context, name)

        if node_type == 'member_expression':
            object_node = node.child_by_field_name('object')
            property_node = node.child_by_field_name('property')
            if property_node is None:
                for child in node.children:
                    if child.type in (
                        'property_identifier',
                        'private_property_identifier',
                        'identifier',
                    ):
                        property_node = child
                        break
            if (
                property_node is not None
                and object_node is not None
                and object_node.type == 'this'
                and current_class
            ):
                prop_name = self._normalize_private_name(
                    self._get_node_text(property_node, content)
                )
                typed = context.instance_fields.get(current_class, {}).get(prop_name)
                if typed:
                    return self._normalize_type_ref(context, typed)

            if (
                property_node is not None
                and object_node is not None
                and object_node.type == 'identifier'
                and current_class
                and self._get_node_text(object_node, content) == current_class
            ):
                # ``App.shared.pay()``: static field access through the
                # class name resolves to the field's inferred type.
                prop_name = self._normalize_private_name(
                    self._get_node_text(property_node, content)
                )
                typed = context.instance_fields.get(current_class, {}).get(prop_name)
                if typed:
                    return self._normalize_type_ref(context, typed)

            if property_node is None:
                return None

            if object_node.type == 'identifier':
                obj_props = context.object_props.get(
                    self._get_node_text(object_node, content)
                )
                if obj_props:
                    prop_name = self._normalize_private_name(
                        self._get_node_text(property_node, content)
                    )
                    typed = obj_props.get(prop_name)
                    if typed and typed != "__nested__":
                        return self._normalize_type_ref(context, typed)

            qualifier = self._resolve_member_qualifier(object_node, context, current_class)
            if not qualifier:
                for child in node.children:
                    if child is property_node:
                        continue
                    qualifier = self._resolve_member_qualifier(
                        child, context, current_class
                    )
                    if qualifier:
                        break
            property_name = self._normalize_private_name(
                self._get_node_text(property_node, content)
            )
            if qualifier:
                return f"{qualifier}.{property_name}"
            return property_name

        return None

    # ── Return-type pre-collection (JSDoc / ``return new T()``) ───────

    _JSDOC_RETURNS_RE = re.compile(r"@returns?\s*\{([^}]+)\}")

    def _precollect_function_return_types(
        self, root_node, context: TraversalContext,
    ) -> None:
        """Record each function/method's return type from JSDoc or a
        ``return new T()`` / ``return pkg.make()`` body.

        JSDoc ``@returns {Type}`` wins; otherwise the first ``return``
        statement whose expression is a constructor call or a call with a
        known return type decides. Conflicting types for the same bare name
        clear it (``None``) so lookups skip instead of guessing.
        """
        stack = [(root_node, None)]
        while stack:
            node, cls = stack.pop()
            node_type = node.type
            if node_type == 'class_declaration':
                name = self._get_class_name(node, context.content_bytes)
                child_cls = name or cls
                for child in node.children:
                    stack.append((child, child_cls))
                continue
            if node_type == 'function_declaration':
                name = self._get_function_name(node, context.content_bytes)
                self._record_js_return_type(node, name, name, context)
            elif node_type == 'method_definition':
                method_name = self._get_method_name(node, context.content_bytes)
                in_class = (
                    node.parent is not None and node.parent.type == 'class_body'
                )
                if method_name and in_class:
                    bare = method_name.split(' ', 1)[-1]
                    full = f"{cls}.{method_name}" if cls else None
                    self._record_js_return_type(node, full, bare, context)
            elif node_type == 'variable_declarator':
                name_node = node.child_by_field_name('name')
                value_node = node.child_by_field_name('value')
                if (
                    name_node is not None
                    and name_node.type == 'identifier'
                    and value_node is not None
                    and value_node.type in
                    ('arrow_function', 'function_expression', 'function')
                ):
                    name = self._get_node_text(name_node, context.content_bytes)
                    self._record_js_return_type(value_node, name, name, context)
            elif node_type == 'field_definition':
                value_node = node.child_by_field_name('value')
                if (
                    cls and value_node is not None
                    and value_node.type in
                    ('arrow_function', 'function_expression', 'function')
                ):
                    field_name = self._get_field_name(
                        node, context.content_bytes
                    )
                    if field_name and isinstance(field_name, str):
                        self._record_js_return_type(
                            value_node, f"{cls}.{field_name}", field_name,
                            context,
                        )
            for child in node.children:
                stack.append((child, cls))

    def _record_js_return_type(
        self,
        node,
        full_name: Optional[str],
        bare_name: Optional[str],
        context: TraversalContext,
    ) -> None:
        ret_type = self._jsdoc_return_type(node, context)
        if ret_type is None:
            ret_type = self._js_body_return_type(node, context)
        if not ret_type:
            return
        ret_type = self._normalize_type_ref(context, ret_type)
        if bare_name:
            if bare_name not in context.function_return_types:
                context.function_return_types[bare_name] = ret_type
            elif context.function_return_types[bare_name] != ret_type:
                context.function_return_types[bare_name] = None
        if full_name and full_name != bare_name:
            context.function_return_types[full_name] = ret_type

    def _jsdoc_return_type(
        self, node, context: TraversalContext,
    ) -> Optional[str]:
        """``@returns {Type}`` from the JSDoc comment directly before node."""
        parent = node.parent
        if parent is None:
            return None
        prev = node.prev_named_sibling
        if prev is None or prev.type != 'comment':
            return None
        text = self._get_node_text(prev, context.content_bytes)
        if "@returns" not in text and "@return" not in text:
            return None
        match = self._JSDOC_RETURNS_RE.search(text)
        if not match:
            return None
        raw = match.group(1).strip()
        # ``{Wallet}`` / ``{Array<Wallet>}`` / ``{Promise<Wallet>}``: unwrap
        # generic wrappers to the first identifier-like type.
        raw = raw.split('|')[0].strip()
        generic = re.match(r"^(?:Array|Promise|ReadonlyArray)<\s*([A-Za-z_]\w*)", raw)
        if generic:
            raw = generic.group(1)
        match = re.match(r"^([A-Za-z_][\w.]*)$", raw)
        if not match:
            return None
        name = match.group(1).rsplit('.', 1)[-1]
        if name in self._JS_PRIMITIVE_TYPE_NAMES:
            return None
        return name

    _JS_PRIMITIVE_TYPE_NAMES = frozenset({
        "string", "number", "boolean", "void", "undefined", "null",
        "object", "symbol", "bigint", "any", "unknown", "never",
        "function", "Array", "Promise", "Object", "Map", "Set", "Date",
    })

    def _js_body_return_type(
        self, node, context: TraversalContext,
    ) -> Optional[str]:
        """Infer the return type from ``return new T()`` / ``return f()``.

        Only a single unambiguous return expression type is recorded;
        multiple returns that disagree or non-call expressions give None.
        """
        body = node.child_by_field_name('body')
        if body is None:
            for child in node.children:
                if child.type == 'statement_block':
                    body = child
                    break
        if body is None:
            return None
        found: Optional[str] = None
        stack = [body]
        while stack:
            cur = stack.pop()
            if cur.type in (
                'function_declaration', 'function_expression', 'arrow_function',
                'function', 'method_definition',
            ) and cur is not body:
                continue
            if cur.type == 'return_statement':
                expr = None
                for child in cur.named_children:
                    expr = child
                    break
                if expr is None:
                    continue
                guess = self._infer_return_expr_type(expr, context)
                if not guess:
                    return None
                if found is None:
                    found = guess
                elif found != guess:
                    return None
                continue
            for child in cur.children:
                stack.append(child)
        return found

    def _infer_return_expr_type(
        self, expr, context: TraversalContext,
    ) -> Optional[str]:
        expr = self._unwrap_expression(expr)
        if expr is None:
            return None
        if expr.type == 'new_expression':
            return self._infer_expression_type(
                expr, context.content_bytes, context,
            )
        if expr.type == 'call_expression':
            return self._infer_call_return_type(expr, context, None)
        return None

    def _infer_call_return_type(
        self,
        call_node,
        context: TraversalContext,
        current_class: Optional[str],
    ) -> Optional[str]:
        """Declared/inferred return type of a direct call expression.

        ``make()`` (identifier, alias-resolved), ``this.make()`` and
        ``recv.make()`` where ``recv`` is a typed local/field/class.
        Unknown callees return ``None``.
        """
        content = context.content_bytes
        function_node = call_node.child_by_field_name('function')
        if function_node is None and call_node.children:
            function_node = call_node.children[0]
        if function_node is None:
            return None
        if function_node.type == 'identifier':
            name = self._get_node_text(function_node, content)
            name = self._apply_import_alias(context, name) or name
            return context.function_return_types.get(name) or None
        if function_node.type == 'member_expression':
            object_node = function_node.child_by_field_name('object')
            property_node = function_node.child_by_field_name('property')
            if property_node is None:
                for child in function_node.children:
                    if child.type in (
                        'property_identifier', 'private_property_identifier',
                        'identifier',
                    ):
                        property_node = child
                        break
            if object_node is None or property_node is None:
                return None
            method = self._normalize_private_name(
                self._get_node_text(property_node, content)
            )
            if object_node.type == 'this' and current_class:
                return context.function_return_types.get(
                    f"{current_class}.{method}"
                ) or None
            qualifier = self._resolve_member_qualifier(
                object_node, context, current_class
            )
            if qualifier and not qualifier.startswith("__chain__:"):
                simple = qualifier.rsplit('.', 1)[-1]
                return context.function_return_types.get(
                    f"{simple}.{method}"
                ) or None
        return None

    def _resolve_new_class_name(self, node, context: TraversalContext) -> Optional[str]:
        ctor_node = node.child_by_field_name('constructor')
        if ctor_node is not None and ctor_node.type == 'member_expression':
            # ``new svc.Widget()``: qualify through the receiver so the edge
            # stays on the required/imported module. When the receiver is
            # not resolved to a module (e.g. a bare local namespace in unit
            # tests), keep the legacy bare class name.
            property_node = ctor_node.child_by_field_name('property')
            object_node = ctor_node.child_by_field_name('object')
            qualifier = self._resolve_member_qualifier(
                object_node, context, None
            )
            if property_node is not None:
                prop = self._normalize_private_name(
                    self._get_node_text(property_node, context.content_bytes)
                )
                raw_qualifier = None
                if object_node is not None:
                    unwrapped = self._unwrap_expression(object_node)
                    if unwrapped is not None and unwrapped.type == 'identifier':
                        raw_qualifier = self._get_node_text(
                            unwrapped, context.content_bytes
                        )
                if qualifier and qualifier != raw_qualifier:
                    return f"{qualifier}.{prop}"
                return self._resolve_import_local(context, prop)
        name = self._infer_expression_type(node, context.content_bytes, context)
        if not name:
            return None
        # Strip any dotted qualifier (``new ns.Foo()`` -> ``Foo``) so the
        # target matches the indexed short_name, then qualify imported
        # bindings to their defining module.
        name = name.split('.')[-1]
        return self._resolve_import_local(context, name)

    # ── Name helpers ──────────────────────────────────────────────────

    def _get_function_name(self, node, content: bytes) -> Optional[str]:
        """Extract function name from tree-sitter node."""
        for child in node.children:
            if child.type == 'identifier':
                return self._get_node_text(child, content)
        return None

    def _get_class_name(self, node, content: bytes) -> Optional[str]:
        """Extract class name from tree-sitter node."""
        for child in node.children:
            if child.type == 'identifier':
                return self._get_node_text(child, content)
        return None

    def _get_method_name(self, node, content: bytes) -> Optional[str]:
        """Extract method name, including ``get``/``set`` accessor keywords."""
        name = None
        for child in node.children:
            if child.type in ('property_identifier', 'private_property_identifier'):
                name = self._get_node_text(child, content)
                break
        if name is None:
            return None
        name = self._normalize_private_name(name)

        accessor = None
        for child in node.children:
            if child.type in ('get', 'set'):
                accessor = child.type
                break
            if child.type in ('property_identifier', 'private_property_identifier'):
                break
        if accessor and name != 'constructor':
            return f"{accessor} {name}"
        return name

    def _find_parent_class(self, node, content: bytes) -> Optional[str]:
        """Find the parent class of a method."""
        parent = node.parent
        while parent:
            if parent.type == 'class_declaration':
                return self._get_class_name(parent, content)
            parent = parent.parent
        return None

    def _get_js_function_signature(self, node, content: bytes) -> str:
        """Extract JavaScript function signature."""
        return content[node.start_byte:node.end_byte].decode(
            'utf-8', errors='replace',
        ).split('\n')[0].strip()

    def _get_node_text(self, node, content: bytes) -> str:
        """Byte-safe text extraction."""
        return content[node.start_byte:node.end_byte].decode(
            'utf-8', errors='replace',
        )

    def _set_variable_type(self, variable_scopes: List[Dict[str, str]], name: str, value: str) -> None:
        if not variable_scopes:
            return
        variable_scopes[-1][name] = value

    def _lookup_variable_type(self, variable_scopes: List[Dict[str, str]], name: str) -> Optional[str]:
        markers = ('param', 'local', _OPAQUE_TYPE)
        for scope in reversed(variable_scopes):
            if name in scope:
                value = scope[name]
                if value in markers:
                    return None
                return value
        return None

    @staticmethod
    def _is_opaque_variable(
        variable_scopes: List[Dict[str, str]], name: str
    ) -> bool:
        for scope in reversed(variable_scopes):
            if name in scope:
                return scope[name] == _OPAQUE_TYPE
        return False

    def _is_imported_call(self, value_node, context: TraversalContext) -> bool:
        """True when ``value_node`` calls a binding imported in this file."""
        if value_node is None:
            return False
        value_node = self._unwrap_expression(value_node)
        if value_node is None or value_node.type != 'call_expression':
            return False
        function_node = value_node.child_by_field_name('function')
        if function_node is None and value_node.children:
            function_node = value_node.children[0]
        if function_node is None:
            return False
        if function_node.type == 'identifier':
            return (
                self._get_node_text(function_node, context.content_bytes)
                in context.imported_bindings
            )
        if function_node.type == 'member_expression':
            object_node = function_node.child_by_field_name('object')
            if object_node is None:
                for child in function_node.children:
                    if child.type == 'identifier':
                        object_node = child
                        break
            if object_node is not None and object_node.type == 'identifier':
                return (
                    self._get_node_text(object_node, context.content_bytes)
                    in context.imported_namespaces
                )
        return False

    def _object_literal_props(
        self, node, content: bytes, context: TraversalContext,
    ) -> Optional[Dict[str, str]]:
        """Map property names to inferred types for an object literal.

        Only properties whose value type resolves (constructor call,
        typed local, nested literal) are recorded; mixed/unknown values
        leave the property untyped.
        """
        if node is None or node.type != 'object':
            return None
        props: Dict[str, str] = {}
        for pair in node.named_children:
            if pair.type != 'pair':
                continue
            key_node = pair.child_by_field_name('key')
            value_node = pair.child_by_field_name('value')
            if key_node is None or value_node is None:
                named = [c for c in pair.children if c.is_named]
                if len(named) < 2:
                    continue
                key_node, value_node = named[0], named[-1]
            key = self._get_node_text(key_node, content).strip("'\"")
            if not key:
                continue
            value_type = self._infer_expression_type(value_node, content, context)
            if value_type:
                props[key] = self._normalize_type_ref(context, value_type)
            elif value_node.type == 'object':
                nested = self._object_literal_props(value_node, content, context)
                if nested:
                    # Nested literal: store as a marker string for lookup.
                    props[key] = "__nested__"
        return props or None

    def _infer_expression_type(
        self, node, content: bytes, context: Optional[TraversalContext] = None,
    ) -> Optional[str]:
        """Infer the class/type from a simple expression like `new ClassName()`.

        Also resolves fallback forms ``a ?? new Foo()`` / ``a || new Foo()``
        / ``a ? a : new Foo()`` when their branches agree on one type.
        """
        node = self._unwrap_expression(node)
        if node is None:
            return None

        if node.type == 'new_expression':
            constructor_node = node.child_by_field_name('constructor')
            if constructor_node is None:
                # Fallback: first identifier or member expression child
                for child in node.children:
                    if child.type in ['identifier', 'member_expression']:
                        constructor_node = child
                        break

            if constructor_node:
                if constructor_node.type == 'identifier':
                    return self._get_node_text(constructor_node, content)
                if constructor_node.type == 'member_expression':
                    if context is not None:
                        resolved = self._resolve_member_qualifier(
                            constructor_node, context, None
                        )
                        if resolved:
                            return resolved
                    property_node = constructor_node.child_by_field_name('property')
                    if property_node:
                        return self._get_node_text(property_node, content)
                    for child in reversed(constructor_node.children):
                        if child.type in ['identifier', 'property_identifier']:
                            return self._get_node_text(child, content)

        if node.type in ('binary_expression', 'ternary_expression'):
            branches = []
            if node.type == 'ternary_expression':
                for field in ('consequence', 'alternative'):
                    branch = node.child_by_field_name(field)
                    if branch is not None:
                        branches.append(branch)
            else:
                operator_node = node.child_by_field_name('operator')
                operator = (
                    self._get_node_text(operator_node, content)
                    if operator_node is not None else ''
                )
                if operator not in ('??', '||'):
                    return None
                for field in ('left', 'right'):
                    branch = node.child_by_field_name(field)
                    if branch is not None:
                        branches.append(branch)
            resolved: Optional[str] = None
            for branch in branches:
                branch_type = self._infer_expression_type(branch, content, context)
                if not branch_type and context is not None:
                    unwrapped = self._unwrap_expression(branch)
                    if unwrapped is not None and unwrapped.type == 'identifier':
                        branch_type = self._lookup_variable_type(
                            context.variable_scopes,
                            self._get_node_text(unwrapped, content),
                        )
                        if branch_type in ('local', _OPAQUE_TYPE):
                            branch_type = None
                if not branch_type:
                    continue
                if resolved is None:
                    resolved = branch_type
                elif resolved != branch_type:
                    return None
            return resolved
        if node.type == 'call_expression' and context is not None:
            return self._infer_call_return_type(node, context, None)
        return None

    def _destructured_source_type(
        self, value_node, context: TraversalContext, current_class: Optional[str]
    ) -> Optional[str]:
        """Resolve ``this`` / ``this.<prop>`` / typed local to a type name."""
        content = context.content_bytes
        node = self._unwrap_expression(value_node)
        if node is None:
            return None
        if node.type == 'this':
            return current_class
        if node.type == 'member_expression':
            obj = node.child_by_field_name('object')
            prop = node.child_by_field_name('property')
            if (
                obj is not None
                and prop is not None
                and obj.type == 'this'
                and current_class
            ):
                prop_name = self._normalize_private_name(
                    self._get_node_text(prop, content)
                )
                return context.instance_fields.get(current_class, {}).get(prop_name)
            return None
        if node.type == 'identifier':
            return self._lookup_variable_type(
                context.variable_scopes, self._get_node_text(node, content)
            )
        return None

    def _capture_destructured_local_types(
        self,
        pattern_node,
        value_node,
        context: TraversalContext,
        current_class: Optional[str],
    ) -> None:
        """Record ``const { wallet } = this`` bindings from known fields."""
        if pattern_node.type != 'object_pattern' or value_node is None:
            return
        source_type = self._destructured_source_type(
            value_node, context, current_class
        )
        props = context.instance_fields.get(source_type) if source_type else None
        if not props and value_node.type == 'identifier':
            props = context.object_props.get(
                self._get_node_text(value_node, context.content_bytes)
            )
        if not props:
            return
        content = context.content_bytes
        for member in pattern_node.children:
            if member.type == 'shorthand_property_identifier_pattern':
                local_name = original = self._get_node_text(member, content)
            elif member.type == 'pair_pattern':
                key_node = member.child_by_field_name('key')
                value_inner = member.child_by_field_name('value')
                if key_node is None or value_inner is None:
                    named = [c for c in member.children if c.is_named]
                    if len(named) < 2:
                        continue
                    key_node, value_inner = named[0], named[-1]
                if value_inner.type != 'identifier':
                    continue
                original = self._get_node_text(key_node, content).strip("'\"")
                local_name = self._get_node_text(value_inner, content)
            else:
                continue
            typed = props.get(original)
            if typed:
                self._set_variable_type(
                    context.variable_scopes,
                    local_name,
                    self._normalize_type_ref(context, typed),
                )

    # ── Instance-field capture (JS DI) ────────────────────────────────

    def _capture_class_instance_fields(
        self,
        class_node,
        content: bytes,
        class_name: str,
        instance_fields: Dict[str, Dict[str, str]],
    ) -> None:
        """Populate ``instance_fields[class_name]`` from JS field
        definitions and constructor-body ``this.x = new Foo()`` assignments.
        """
        body = None
        for child in class_node.children:
            if child.type == 'class_body':
                body = child
                break
        if body is None:
            return

        props = instance_fields.setdefault(class_name, {})

        for member in body.children:
            if member.type == 'field_definition':
                name_node = member.child_by_field_name('name')
                value_node = member.child_by_field_name('value')
                if name_node is None:
                    for child in member.children:
                        if child.type in (
                            'property_identifier',
                            'private_property_identifier',
                            'identifier',
                        ):
                            name_node = child
                            break
                if name_node is None or value_node is None:
                    continue
                prop_name = self._normalize_private_name(
                    self._get_node_text(name_node, content)
                )
                type_name = self._infer_expression_type(value_node, content)
                if prop_name and type_name and prop_name not in props:
                    props[prop_name] = type_name
                continue

            if member.type != 'method_definition':
                continue

            is_ctor = False
            block_node = None
            for sub in member.children:
                if sub.type in ('property_identifier', 'private_property_identifier'):
                    if self._get_node_text(sub, content) == 'constructor':
                        is_ctor = True
                elif sub.type == 'statement_block':
                    block_node = sub
            if not is_ctor or block_node is None:
                continue

            self._capture_constructor_body_assignments(
                block_node, content, props
            )

    def _capture_constructor_body_assignments(
        self,
        block_node,
        content: bytes,
        props: Dict[str, str],
    ) -> None:
        """Walk a ``constructor`` ``statement_block`` and register each
        ``this.<prop> = new Foo(...)`` assignment's prop → type.
        """
        for stmt in block_node.children:
            if stmt.type != 'expression_statement':
                continue
            assign_node = None
            for child in stmt.children:
                if child.type == 'assignment_expression':
                    assign_node = child
                    break
            if assign_node is None:
                continue

            lhs = assign_node.child_by_field_name('left')
            rhs = assign_node.child_by_field_name('right')
            if lhs is None or rhs is None:
                named = [c for c in assign_node.children if c.is_named]
                if len(named) < 2:
                    continue
                lhs, rhs = named[0], named[-1]

            if lhs.type != 'member_expression':
                continue
            lhs_obj = lhs.child_by_field_name('object')
            lhs_prop = lhs.child_by_field_name('property')
            if lhs_prop is None:
                for child in lhs.children:
                    if child.type in (
                        'property_identifier',
                        'private_property_identifier',
                    ):
                        lhs_prop = child
                        break
            if lhs_obj is None or lhs_obj.type != 'this' or lhs_prop is None:
                continue
            prop_name = self._normalize_private_name(
                self._get_node_text(lhs_prop, content)
            )
            # Class field declaration already wins.
            if prop_name in props:
                continue
            if rhs.type != 'new_expression':
                continue
            type_name = self._infer_expression_type(rhs, content)
            if type_name:
                props[prop_name] = type_name
