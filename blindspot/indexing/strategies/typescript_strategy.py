"""
TypeScript parsing strategy using tree-sitter - Optimized single-pass version.

Cross-file call resolution notes
--------------------------------
TS/JS code mixes module-level scripts, class methods, and heavy DI.
To keep ``pending_calls`` emission useful across these styles, this
strategy tracks two small type tables during a single traversal:

* ``property_types[ClassName] = {prop: Type}`` — populated from both
  ``public_field_definition`` declarations (e.g. ``private svc: Svc``)
  and constructor-promoted parameters
  (e.g. ``constructor(private readonly svc: Svc) {}``). Lets
  ``this.svc.foo()`` resolve to ``Svc.foo`` instead of the unqualified
  ``foo`` — the concrete NestJS/Angular DI case.
* ``local_types[func_key] = {var: Type}`` — populated from
  ``const x = new Foo()`` / ``const x: Foo = ...``, typed parameters
  (``function run(s: Svc)`` / ``(s?: Svc)``), and locals initialized from
  a call whose function declares a return annotation
  (``const s = getSvc()`` where ``getSvc(): Svc``). Lets a subsequent
  ``x.bar()`` resolve to ``Foo.bar``.

FP risk: variable reassignment is not modeled (last seen type wins);
static-factory inference is intentionally disabled for TS because
``Users.findOne(id)`` is more commonly a value call than a singleton.
FN risk: ``constructor(svc: Svc) { this.svc = svc; }`` without
promotion is not captured. NestJS/Angular projects overwhelmingly use
promoted parameters so the practical gap is small.
"""

import logging
import os
import threading
from typing import Dict, List, Tuple, Optional, Set
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo
from .js_import_paths import (
    current_project_root,
    follow_cjs_reexports,
    resolve_import_target,
    resolve_module_base,
)

logger = logging.getLogger(__name__)

import tree_sitter
from tree_sitter_typescript import language_typescript, language_tsx

# Cache for imported module class field declarations:
# (abs_path, mtime_ns, size, class_name) -> (props, element_props)
_IMPORTED_FIELDS_CACHE: Dict[Tuple[str, int, int, str], Tuple[Dict[str, str], Dict[str, str]]] = {}
_IMPORTED_FIELDS_LOCK = threading.Lock()
_IMPORTED_FIELDS_CACHE_LIMIT = 2048

# Synthetic module-level caller mirroring the PHP strategy's sentinel so
# top-level calls resolve through the refs table instead of leaking
# ``file:line`` pseudo-callers.
FILE_SCOPE_NAME = "__file_scope__"

# Generic wrapper types whose type argument is the real receiver type.
GENERIC_WRAPPER_TYPES = frozenset({
    "Array", "Promise", "Readonly", "Partial", "Required", "Record",
    "Map", "Set", "WeakMap", "Iterable", "Observable",
})

# Generic type bases treated as flat element collections for receiver
# inference (``Array<Wallet>`` / ``ReadonlyArray<Wallet>``). Only flat
# single-argument forms are unwrapped; nested arrays stay untyped.
COLLECTION_GENERIC_TYPES = frozenset({"Array", "ReadonlyArray"})


def _find_parameter_names(outer_node, context: 'TraversalContext', names: Set[str]) -> None:
    """Collect identifier names declared as parameters of an enclosing
    function/method/arrow (outside the parameter's own type annotation).

    Walk stops at any nested function-like node (other than ``outer_node``)
    so inner function parameter names do not leak into the outer scope.
    """
    if outer_node is None:
        return
    stack = [outer_node]
    while stack:
        cur = stack.pop()
        for sub in cur.children:
            if sub is outer_node:
                continue
            if sub.type == 'formal_parameters':
                for param in sub.children:
                    if param.type not in ('required_parameter', 'optional_parameter'):
                        continue
                    pattern = param.child_by_field_name('pattern')
                    if pattern is None:
                        for p_sub in param.children:
                            if p_sub.type in ('identifier', 'object_pattern', 'array_pattern'):
                                pattern = p_sub
                                break
                    _collect_pattern_identifiers(pattern, context, names)
                continue
            if sub.type in ('function_declaration', 'function_expression', 'arrow_function',
                            'method_definition', 'function', 'function_signature'):
                continue
            if sub.type == 'formal_parameters' or sub.type == 'required_parameter':
                continue
            stack.append(sub)


def _collect_pattern_identifiers(pattern, context: 'TraversalContext',
                                 names: Set[str]) -> None:
    if pattern is None:
        return
    if pattern.type in ('identifier', 'shorthand_property_identifier_pattern'):
        names.add(context.text(pattern))
        return
    if pattern.type == 'rest_pattern':
        for child in pattern.children:
            _collect_pattern_identifiers(child, context, names)
        return
    if pattern.type in ('object_pattern', 'array_pattern'):
        for child in pattern.children:
            if child.type == 'pair_pattern':
                value = child.child_by_field_name('value')
                if value is not None:
                    _collect_pattern_identifiers(value, context, names)
                else:
                    named = [c for c in child.children if c.is_named]
                    if named:
                        _collect_pattern_identifiers(named[-1], context, names)
                continue
            _collect_pattern_identifiers(child, context, names)


class TypeScriptParsingStrategy(ParsingStrategy):
    """TypeScript-specific parsing strategy using tree-sitter - Single Pass Optimized."""

    def __init__(self):
        self.ts_language = tree_sitter.Language(language_typescript())
        self.tsx_language = tree_sitter.Language(language_tsx())

    def get_language_name(self) -> str:
        return "typescript"

    def get_supported_extensions(self) -> List[str]:
        return ['.ts', '.tsx']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse TypeScript file using tree-sitter with single-pass optimization."""
        symbols = {}
        functions = []
        classes = []
        imports = []
        exports = []

        # Symbol lookup index for O(1) access
        symbol_lookup = {}  # name -> symbol_id mapping
        pending_calls: List[Tuple[str, str]] = []
        pending_call_set: Set[Tuple[str, str]] = set()
        variable_scopes: List[Dict[str, str]] = [{}]

        # Encode once and share with the parser. Tree-sitter's
        # start_byte/end_byte offsets index into this exact byte buffer;
        # slicing a Python str with those offsets is only correct for
        # pure-ASCII content and silently corrupts symbol names when
        # files contain non-ASCII characters (smart quotes, em-dashes,
        # comments in any non-Latin script, etc.). See TraversalContext.text.
        content_bytes = content.encode('utf-8')
        language = (
            self.tsx_language
            if file_path.lower().endswith('.tsx')
            else self.ts_language
        )
        parser = tree_sitter.Parser(language)
        tree = parser.parse(content_bytes)

        # Single-pass traversal that handles everything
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
            project_root=current_project_root(),
        )

        self._precollect_imports(tree.root_node, context)
        self._precollect_function_return_types(tree.root_node, context)
        self._collect_local_declarations(tree.root_node, context)
        self._traverse_node_single_pass(tree.root_node, context)

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports,
            exports=exports
        )

        if context.pending_calls:
            file_info.pending_calls = context.pending_calls

        return symbols, file_info

    def _traverse_node_single_pass(self, node, context: 'TraversalContext',
                                  current_function: Optional[str] = None,
                                  current_class: Optional[str] = None):
        """Single-pass traversal that extracts symbols and analyzes calls."""

        node_type = node.type

        # Handle function declarations
        if node_type == 'function_declaration':
            name = self._get_function_name(node, context.content_bytes)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                signature = self._get_ts_function_signature(node, context.content_bytes)
                symbol_info = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=signature
                )
                context.symbols[symbol_id] = symbol_info
                context.symbol_lookup[name] = symbol_id
                context.functions.append(name)

                # Traverse function body with updated context
                func_context = f"{context.file_path}::{name}"
                self._traverse_function_body(node, context, func_context, current_class)
                return

        # Handle class declarations (including abstract classes)
        elif node_type in ('class_declaration', 'abstract_class_declaration'):
            name = self._get_class_name(node, context.content_bytes)
            if name:
                self._register_class(node, context, name, current_function, current_class)
                return

        # Handle class expressions (named, variable-bound, or default export)
        elif node_type == 'class':
            name = self._get_class_name(node, context.content_bytes)
            if not name:
                parent = node.parent
                if parent is not None and parent.type == 'export_statement' and any(
                    child.type == 'default' for child in parent.children
                ):
                    name = 'default'
            if name:
                self._register_class(node, context, name, current_function, current_class)
            else:
                for child in node.children:
                    self._traverse_node_single_pass(child, context, current_function=current_function,
                                                   current_class=current_class)
            return

        # Handle ambient / overload function signatures (``declare function``,
        # ``declare function foo(): void;`` / ``function foo(): void;``).
        elif node_type == 'function_signature':
            name = self._get_function_name(node, context.content_bytes)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_ts_function_signature(node, context.content_bytes),
                )
                context.symbol_lookup[name] = symbol_id
                context.functions.append(name)
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=current_class,
                )
            return

        # Handle enum declarations
        elif node_type == 'enum_declaration':
            name = self._get_function_name(node, context.content_bytes)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="enum",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_ts_function_signature(node, context.content_bytes),
                )
                context.symbol_lookup[name] = symbol_id
                context.classes.append(name)
                for child in node.children:
                    self._traverse_node_single_pass(child, context, current_function=current_function,
                                                   current_class=name)
            return

        # Handle interface declarations
        elif node_type == 'interface_declaration':
            name = self._get_interface_name(node, context.content_bytes)
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                symbol_info = SymbolInfo(
                    type="interface",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1
                )
                context.symbols[symbol_id] = symbol_info
                context.symbol_lookup[name] = symbol_id
                context.classes.append(name)  # Group interfaces with classes

                # Traverse interface body with updated context
                for child in node.children:
                    self._traverse_node_single_pass(child, context, current_function=current_function,
                                                   current_class=name)
                return

        # Handle method definitions and signatures. Class members register
        # as ``Class.name``; object-literal methods (and any method outside
        # a class body) are not registered as class methods but their
        # bodies are still traversed with the enclosing caller so calls are
        # not lost.
        elif node_type in ('method_definition', 'method_signature', 'abstract_method_signature'):
            method_name = self._get_method_name(node, context.content_bytes)
            parent_type = node.parent.type if node.parent is not None else None
            in_class_body = parent_type == 'class_body'
            if method_name and current_class and (in_class_body or parent_type == 'interface_body'):
                full_name = f"{current_class}.{method_name}"
                symbol_id = self._create_symbol_id(context.file_path, full_name)
                signature = self._get_ts_function_signature(node, context.content_bytes)
                context.symbols[symbol_id] = SymbolInfo(
                    type="method",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=signature
                )
                context.symbol_lookup[full_name] = symbol_id
                # Also index the bare name (accessors index the property
                # name without ``get``/``set`` so ``value`` still resolves).
                bare_name = method_name.split(' ', 1)[-1]
                context.symbol_lookup.setdefault(bare_name, symbol_id)
                context.functions.append(full_name)
                context.class_methods.setdefault(current_class, set()).add(method_name)

                # Traverse method body with updated context
                method_context = f"{context.file_path}::{full_name}"
                self._traverse_function_body(node, context, method_context, current_class)
                return
            if method_name and in_class_body and not current_class:
                # Class body outside any named class; still traverse body.
                self._traverse_function_body(node, context, current_function, current_class)
                return
            # Object-literal / other non-class method: no symbol, traverse.
            self._traverse_function_body(node, context, current_function, current_class)
            return

        # Handle class-field handlers: ``handler = () => { ... }``
        elif node_type == 'public_field_definition':
            value_node = node.child_by_field_name('value')
            if value_node is None:
                for child in node.children:
                    if child.type in ('arrow_function', 'function_expression', 'function'):
                        value_node = child
                        break
            if value_node is None:
                return
            if not (node.parent is not None and node.parent.type == 'class_body'):
                self._traverse_node_single_pass(
                    value_node, context, current_function=current_function,
                    current_class=current_class,
                )
                return
            field_name = self._get_field_name(node, context.content_bytes)
            if (
                current_class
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
                    signature=self._get_ts_function_signature(node, context.content_bytes),
                )
                context.symbol_lookup[full_name] = symbol_id
                context.symbol_lookup.setdefault(field_name, symbol_id)
                context.functions.append(full_name)
                context.class_methods.setdefault(current_class, set()).add(field_name)
                method_context = f"{context.file_path}::{full_name}"
                self._traverse_function_body(
                    value_node, context, method_context, current_class
                )
                return
            # Non-handler field initializer: traverse so calls in
            # initializers (``= new Logger()``) are still captured.
            self._traverse_node_single_pass(
                value_node, context, current_function=current_function,
                current_class=current_class,
            )
            return

        # Handle variable declarations that define callable exports
        elif node_type in ['lexical_declaration', 'variable_declaration']:
            self._collect_require_declaration(node, context)
            for child in node.children:
                if child.type != 'variable_declarator':
                    continue
                name_node = child.child_by_field_name('name')
                value_node = child.child_by_field_name('value')

                if current_function is not None:
                    # Inside a function: do not register as an exported
                    # symbol, but still capture local-variable types so
                    # subsequent ``var.method()`` calls resolve to the
                    # owning class in the cross-file ref graph.
                    self._capture_local_type(
                        child, context, current_function, current_class
                    )
                    if name_node is not None and name_node.type == 'identifier':
                        context.variable_scopes[-1][context.text(name_node)] = 'local'
                    if (
                        name_node is not None
                        and name_node.type in ('array_pattern', 'object_pattern')
                    ):
                        self._capture_destructured_local_types(
                            name_node,
                            value_node,
                            context,
                            current_function,
                            current_class,
                        )
                    if value_node is not None:
                        if value_node.type in ('arrow_function', 'function_expression', 'function'):
                            self._traverse_function_body(
                                value_node, context, current_function, current_class
                            )
                        else:
                            self._traverse_node_single_pass(
                                value_node, context, current_function=current_function,
                                current_class=current_class,
                            )
                    continue

                if name_node is None or value_node is None:
                    continue

                # Module level: capture local types too so module-level
                # ``const svc = new Logger(); svc.go()`` resolves.
                if node.parent is not None and node.parent.type in ('program', 'export_statement'):
                    self._capture_local_type(
                        child, context, self._module_local_key(context), current_class
                    )
                    if name_node.type == 'identifier':
                        context.variable_scopes[0][context.text(name_node)] = 'local'

                # Skip destructuring patterns (array_pattern, object_pattern)
                # e.g. const [foo, setFoo] = useState(...) or const { a, b } = ...
                # Still traverse the value so ``require``/calls inside are
                # captured.
                if name_node.type in ['array_pattern', 'object_pattern']:
                    self._capture_destructured_local_types(
                        name_node,
                        value_node,
                        context,
                        current_function,
                        current_class,
                    )
                    self._traverse_node_single_pass(
                        value_node, context, current_function=current_function,
                        current_class=current_class,
                    )
                    continue

                value_type = value_node.type
                name = context.text(name_node)

                if value_type in ['arrow_function', 'function', 'function_expression']:
                    symbol_id = self._create_symbol_id(context.file_path, name)
                    signature = context.text(child).split('\n')[0].strip()
                    symbol_info = SymbolInfo(
                        type="function",
                        file=context.file_path,
                        line=child.start_point[0] + 1,
                        end_line=child.end_point[0] + 1,
                        signature=signature
                    )
                    context.symbols[symbol_id] = symbol_info
                    context.symbol_lookup[name] = symbol_id
                    context.functions.append(name)

                    func_context = f"{context.file_path}::{name}"
                    self._traverse_function_body(value_node, context, func_context, current_class)
                    continue

                if value_type == 'class':
                    # Class expression bound to a variable: register under
                    # the variable name (predictable) and traverse.
                    self._register_class_with_name(
                        value_node, context, name, current_function, current_class
                    )
                    continue

                # Non-callable initializers (``const svc = new Logger()``,
                # ``const router = express.Router()``): do not register as a
                # ``function`` symbol, but still traverse so side effects
                # (calls, ``require``, nested expressions) are captured.
                self._traverse_node_single_pass(
                    value_node, context, current_function=current_function,
                    current_class=current_class,
                )
            return

        # Anonymous function expression (``export default function() {}``)
        elif node_type in ('function_expression', 'function'):
            parent = node.parent
            if parent is not None and parent.type == 'variable_declarator':
                # Named function expression bound to a variable: the value
                # already registers under the variable name, so just traverse
                # the body with that function context instead of creating a
                # duplicate symbol under the inner name.
                self._traverse_function_body(
                    node, context, current_function, current_class
                )
                return
            name = self._get_function_name(node, context.content_bytes)
            if not name and parent is not None and parent.type == 'export_statement':
                if any(child.type == 'default' for child in parent.children):
                    name = 'default'
            if name:
                symbol_id = self._create_symbol_id(context.file_path, name)
                context.symbols[symbol_id] = SymbolInfo(
                    type="function",
                    file=context.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._get_ts_function_signature(node, context.content_bytes),
                )
                context.symbol_lookup[name] = symbol_id
                context.functions.append(name)
                func_context = f"{context.file_path}::{name}"
                self._traverse_function_body(node, context, func_context, current_class)
                return
            self._traverse_function_body(
                node, context, current_function, current_class
            )
            return

        # Handle function calls
        elif node_type == 'call_expression':
            if self._handle_module_call(node, context):
                return
            caller = self._call_caller(context, current_function, current_class, node)
            called_function = self._resolve_called_function(
                node, context, current_class, current_function
            )
            if caller and called_function:
                self._register_call(context, caller, called_function)
            if caller:
                self._collect_callback_arguments(
                    node, context, caller, current_class, current_function
                )
            self._bind_collection_callbacks(
                node, context, current_class, current_function
            )
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=current_class,
                )
            return

        # Inline arrow callbacks (``items.forEach(w => ...)``) may carry an
        # element type recorded when the enclosing call expression was
        # traversed. The binding is scoped to this arrow's body only.
        elif node_type == 'arrow_function':
            pending = context.arrow_param_types.pop(
                (node.start_byte, node.end_byte), None
            )
            if pending:
                local_key = current_function or self._module_local_key(context)
                saved = {
                    name: context.local_types.get(local_key, {}).get(name)
                    for name in pending
                }
                context.local_types.setdefault(local_key, {}).update(pending)
                try:
                    self._traverse_function_body(
                        node, context, current_function, current_class
                    )
                finally:
                    for name, old in saved.items():
                        if old is None:
                            context.local_types.get(local_key, {}).pop(name, None)
                        else:
                            context.local_types[local_key][name] = old
                return
            self._traverse_function_body(
                node, context, current_function, current_class
            )
            return

        # ``for (const w of items) { w.pay() }``: bind ``w`` to the flat
        # element type of the iterated collection (``items: Wallet[]`` /
        # ``Array<Wallet>`` / ``this.wallets``). Unknown or nested
        # collections leave ``w`` untyped (no guessing).
        elif node_type == 'for_in_statement':
            saved_for_binding = self._bind_for_of_item(
                node, context, current_class, current_function
            )
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=current_class,
                )
            if saved_for_binding:
                key, name, old = saved_for_binding
                if old is None:
                    context.local_types.get(key, {}).pop(name, None)
                else:
                    context.local_types[key][name] = old
            return

        # Handle `new Foo(...)` instantiation. Treated as a call edge to
        # the class being constructed so consumers show up in refs.
        elif node_type == 'new_expression':
            caller = self._edge_caller(context, current_function, current_class, node)
            class_name = self._resolve_new_class_name(node, context)
            if caller and class_name:
                self._register_call(context, caller, class_name)
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=current_class,
                )
            return

        # JSX component usage: ``<Child />`` / ``<Ns.Button />``
        elif node_type in ('jsx_opening_element', 'jsx_self_closing_element'):
            name_node = node.child_by_field_name('name')
            if name_node is not None:
                component = self._resolve_argument_reference(
                    name_node, context, current_class
                )
                if component:
                    # Intrinsic HTML tags (lowercase like ``<div>``/``<button>``)
                    # are not user components and must not emit edges.
                    head = component.split('.', 1)[0]
                    if head and head[0].islower() and head.isidentifier():
                        component = None
                if component:
                    component = self._resolve_import_local(context, component)
                    caller = self._edge_caller(context, current_function, current_class, node)
                    self._register_call(context, caller, component)
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=current_class,
                )
            return

        # Handle type annotations: ``foo: SomeType`` and return types.
        # Emits an edge from the enclosing method/class to each
        # user-defined type so DI constructor injection (NestJS/Angular)
        # and parameter-type uses are visible in the ref graph.
        # FP guard: we skip ``predefined_type`` (string/number/any etc.)
        # and only collect ``type_identifier`` leaves, so primitives and
        # anonymous object types never leak into the call graph.
        elif node_type == 'type_annotation':
            caller = self._edge_caller(context, current_function, current_class, node)
            if caller:
                for type_name in self._collect_type_identifiers(node, context):
                    self._register_call(
                        context,
                        caller,
                        self._normalize_type_ref(context, type_name),
                    )

        # Handle top-level prototype / static method assignments:
        # ``Foo.prototype.bar = function () {}`` and ``Foo.bar = (x) => x``.
        elif node_type == 'expression_statement':
            assign = None
            for child in node.children:
                if child.type == 'assignment_expression':
                    assign = child
                    break
            if assign is not None and self._handle_prototype_method(assign, context):
                return

        # Handle import declarations
        elif node.type == 'import_statement':
            import_text = context.text(node)
            context.imports.append(import_text)
            self._collect_import_aliases(node, context)

        # Handle export declarations
        elif node.type in ['export_statement', 'export_default_declaration']:
            export_text = context.text(node)
            context.exports.append(export_text)
            # Must traverse children so exported functions/classes are properly registered
            # e.g. export default function Page() { ... } contains a function_declaration child
            for child in node.children:
                self._traverse_node_single_pass(child, context, current_function=current_function,
                                               current_class=current_class)
            return

        # Continue traversing children for other node types
        for child in node.children:
            self._traverse_node_single_pass(child, context, current_function=current_function,
                                           current_class=current_class)

    def _register_class(self, node, context: 'TraversalContext', name: str,
                        current_function: Optional[str], current_class: Optional[str]) -> None:
        """Register a class symbol and traverse its body."""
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

        # Class-level generic constraints (``class Repo<T extends Wallet>``)
        # apply to every member method body.
        type_params = self._collect_type_parameter_names(node, context)
        if type_params:
            context.type_param_scopes.append(type_params)
        try:
            # Capture field types + promoted constructor params before walking
            # method bodies so any call on ``this.<prop>`` inside a method
            # resolves to its declared type via ``property_types``.
            self._capture_class_property_types(node, context, name)

            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=name,
                )
        finally:
            if type_params:
                context.type_param_scopes.pop()

    def _register_class_with_name(self, node, context: 'TraversalContext', name: str,
                                  current_function: Optional[str],
                                  current_class: Optional[str]) -> None:
        """Register a class expression under ``name`` and traverse its body."""
        self._register_class(node, context, name, current_function, current_class)

    def _traverse_function_body(self, node, context: 'TraversalContext',
                                current_function: Optional[str],
                                current_class: Optional[str]) -> None:
        """Traverse a function/method/arrow node's children, skipping nested
        parameter default values? No: walk all children so type annotations and
        calls inside defaults/body are processed. Also tracks parameter and
        local names in ``variable_scopes`` so callback detection does not
        treat parameters as callback references.
        """
        params_node = node.child_by_field_name('parameters')
        if params_node is None:
            for child in node.children:
                if child.type == 'formal_parameters':
                    params_node = child
                    break
        param_names = self._collect_param_names(node, params_node, context)
        context.variable_scopes.append({n: 'param' for n in param_names})
        # Type parameter scope for generic declarations (``function f<T>``).
        type_params = self._collect_type_parameter_names(node, context)
        if type_params:
            context.type_param_scopes.append(type_params)
        local_key = current_function or self._module_local_key(context)
        previous_local_types = context.local_types.get(local_key)
        previous_local_types = (
            dict(previous_local_types) if previous_local_types is not None else None
        )
        previous_opaque = context.opaque_call_locals.get(local_key)
        previous_opaque = set(previous_opaque) if previous_opaque is not None else None
        previous_chain = context.chain_locals.get(local_key)
        previous_chain = dict(previous_chain) if previous_chain is not None else None
        previous_param_props = context.param_object_props.get(local_key)
        previous_param_props = (
            {k: dict(v) for k, v in previous_param_props.items()}
            if previous_param_props is not None else None
        )
        previous_element_locals = context.element_locals.get(local_key)
        previous_element_locals = (
            dict(previous_element_locals)
            if previous_element_locals is not None else None
        )
        try:
            self._capture_param_types(node, params_node, context, local_key)
            for child in node.children:
                self._traverse_node_single_pass(
                    child, context, current_function=current_function,
                    current_class=current_class,
                )
        finally:
            if previous_element_locals is None:
                context.element_locals.pop(local_key, None)
            else:
                context.element_locals[local_key] = previous_element_locals
            if previous_local_types is None:
                context.local_types.pop(local_key, None)
            else:
                context.local_types[local_key] = previous_local_types
            if previous_opaque is None:
                context.opaque_call_locals.pop(local_key, None)
            else:
                context.opaque_call_locals[local_key] = previous_opaque
            if previous_chain is None:
                context.chain_locals.pop(local_key, None)
            else:
                context.chain_locals[local_key] = previous_chain
            if previous_param_props is None:
                context.param_object_props.pop(local_key, None)
            else:
                context.param_object_props[local_key] = previous_param_props
            context.variable_scopes.pop()
            if type_params:
                context.type_param_scopes.pop()

    def _capture_param_types(
        self,
        node,
        params_node,
        context: 'TraversalContext',
        func_key: str,
    ) -> None:
        """Record typed parameters (``s: Svc`` / ``s?: Svc``) into
        ``context.local_types[func_key]`` so ``s.save()`` / ``s?.save()`` /
        ``s!.save()`` resolve to ``Svc.save``.

        Object-literal parameter types (``app: { wallet: Wallet }`` and
        destructured ``{ wallet }: { wallet: Wallet }``) record the property
        type on the parameter / binding so ``app.wallet.pay()`` and
        ``wallet.pay()`` resolve as well. Only inline object types are used;
        named interfaces are not expanded (no guessing).

        Flat collection parameters (``items: Wallet[]`` / ``Array<Wallet>``)
        record their element type in ``context.element_locals`` instead of a
        scalar local type; nested or unknown-element collections are ignored.
        """
        if params_node is None:
            return
        for param in params_node.children:
            if param.type not in ('required_parameter', 'optional_parameter'):
                continue
            pattern = param.child_by_field_name('pattern')
            if pattern is None:
                for sub in param.children:
                    if sub.type == 'identifier':
                        pattern = sub
                        break
            if pattern is None or pattern.type not in (
                'identifier', 'object_pattern',
            ):
                continue
            type_node = param.child_by_field_name('type')
            if type_node is None:
                for sub in param.children:
                    if sub.type == 'type_annotation':
                        type_node = sub
                        break
            if type_node is None:
                continue
            if pattern.type == 'object_pattern':
                self._bind_object_literal_param_props(
                    pattern, type_node, context, func_key
                )
                continue
            if self._is_collection_type_node(type_node, context):
                elem = self._collection_element_type(type_node, context)
                if elem:
                    context.element_locals.setdefault(func_key, {})[
                        context.text(pattern)
                    ] = elem
                continue
            obj_props = self._capture_object_literal_param_props(
                pattern, type_node, context, func_key
            )
            if obj_props is not None:
                # Inline object type (``app: { wallet: Wallet }``): the
                # parameter itself has no single class type; property
                # accesses resolve via ``param_object_props``.
                continue
            type_name = self._extract_first_type_identifier(type_node, context)
            if type_name:
                type_name = self._normalize_type_ref(context, type_name)
                context.local_types.setdefault(func_key, {})[context.text(pattern)] = type_name

    def _object_literal_type_props(self, type_node, context: 'TraversalContext') -> Optional[Dict[str, str]]:
        """Map property names to types for an inline ``{ a: Type }`` annotation."""
        object_type = None
        for child in type_node.children:
            if child.type == 'object_type':
                object_type = child
                break
        if object_type is None:
            return None
        props: Dict[str, str] = {}
        for member in object_type.children:
            if member.type != 'property_signature':
                continue
            name_node = member.child_by_field_name('name')
            prop_type_node = member.child_by_field_name('type')
            if name_node is None or prop_type_node is None:
                continue
            prop_type = self._extract_first_type_identifier(prop_type_node, context)
            if prop_type:
                props[context.text(name_node)] = self._normalize_type_ref(
                    context, prop_type
                )
        return props or None

    def _capture_object_literal_param_props(
        self,
        pattern,
        type_node,
        context: 'TraversalContext',
        func_key: str,
    ) -> Optional[Dict[str, str]]:
        """Record ``app.wallet`` types for ``app: { wallet: Wallet }``."""
        props = self._object_literal_type_props(type_node, context)
        if not props:
            return None
        param_name = context.text(pattern)
        context.param_object_props.setdefault(func_key, {})[param_name] = props
        return props

    def _bind_object_literal_param_props(
        self,
        pattern_node,
        type_node,
        context: 'TraversalContext',
        func_key: str,
    ) -> None:
        """Bind destructured parameter properties (``{ wallet }: { wallet: Wallet }``)."""
        props = self._object_literal_type_props(type_node, context)
        if not props:
            return
        for member in pattern_node.children:
            if member.type == 'shorthand_property_identifier_pattern':
                local_name = original = context.text(member)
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
                original = context.text(key_node).strip("'\"")
                local_name = context.text(value_inner)
            else:
                continue
            typed = props.get(original)
            if typed:
                context.local_types.setdefault(func_key, {})[local_name] = typed

    def _precollect_function_return_types(
        self,
        root_node,
        context: 'TraversalContext',
    ) -> None:
        """Populate ``context.function_return_types`` from explicit return
        annotations (``function getSvc(): Svc``, ``(): Svc => ...``,
        ``method(): Svc``) so ``const s = getSvc(); s.save()`` can resolve
        the local's type before the traversal reaches the call site.

        FP guard: only explicit annotations are recorded; return statements
        and untyped functions are ignored.
        """
        stack = [(root_node, None)]
        while stack:
            node, cls = stack.pop()
            node_type = node.type
            if node_type in ('class_declaration', 'abstract_class_declaration', 'class'):
                name = self._get_class_name(node, context.content_bytes)
                if (
                    not name
                    and node.parent is not None
                    and node.parent.type == 'export_statement'
                    and any(child.type == 'default' for child in node.parent.children)
                ):
                    name = 'default'
                child_cls = name or cls
                for child in node.children:
                    stack.append((child, child_cls))
                continue

            if node_type in ('function_declaration', 'function_signature'):
                name = self._get_function_name(node, context.content_bytes)
                self._record_return_type(node, name, name, context)
            elif node_type in ('method_definition', 'method_signature', 'abstract_method_signature'):
                in_class_body = (
                    node.parent is not None
                    and node.parent.type in ('class_body', 'interface_body')
                )
                method_name = self._get_method_name(node, context.content_bytes)
                if method_name and in_class_body:
                    bare = method_name.split(' ', 1)[-1]
                    full = f"{cls}.{method_name}" if cls else None
                    self._record_return_type(node, full, bare, context)
            elif node_type == 'variable_declarator':
                name_node = node.child_by_field_name('name')
                value_node = node.child_by_field_name('value')
                if (
                    name_node is not None
                    and name_node.type == 'identifier'
                    and value_node is not None
                    and value_node.type in ('arrow_function', 'function_expression', 'function')
                ):
                    name = context.text(name_node)
                    self._record_return_type(value_node, name, name, context)
            elif node_type == 'public_field_definition' and cls:
                value_node = node.child_by_field_name('value')
                if value_node is None:
                    for child in node.children:
                        if child.type in ('arrow_function', 'function_expression', 'function'):
                            value_node = child
                            break
                if value_node is not None:
                    field_name = self._get_field_name(node, context.content_bytes)
                    if field_name:
                        self._record_return_type(
                            value_node, f"{cls}.{field_name}", field_name, context
                        )

            for child in node.children:
                stack.append((child, cls))

    def _record_return_type(
        self,
        node,
        full_name: Optional[str],
        bare_name: Optional[str],
        context: 'TraversalContext',
    ) -> None:
        """Record one function-like node's explicit return annotation.

        The bare name is only recorded when unambiguous; conflicting bare
        return types are cleared (``None``) so lookups skip them instead of
        guessing the wrong class.
        """
        ret_node = node.child_by_field_name('return_type')
        if ret_node is None:
            for child in node.children:
                if child.type == 'type_annotation':
                    ret_node = child
                    break
        if ret_node is None:
            return
        ret_name = self._extract_first_type_identifier(ret_node, context)
        if not ret_name:
            return
        type_params = self._collect_type_parameter_names(node, context)
        if ret_name in type_params:
            return
        ret_name = self._normalize_type_ref(context, ret_name)
        if full_name:
            context.function_return_types[full_name] = ret_name
        if bare_name:
            if bare_name not in context.function_return_types:
                context.function_return_types[bare_name] = ret_name
            elif context.function_return_types[bare_name] != ret_name:
                context.function_return_types[bare_name] = None

    def _collect_param_names(self, node, params_node, context: 'TraversalContext') -> Set[str]:
        names: Set[str] = set()
        if params_node is not None:
            for param in params_node.children:
                if param.type not in ('required_parameter', 'optional_parameter'):
                    continue
                pattern = param.child_by_field_name('pattern')
                if pattern is None:
                    for sub in param.children:
                        if sub.type in ('identifier', 'object_pattern', 'array_pattern'):
                            pattern = sub
                            break
                self._collect_pattern_names(pattern, context, names)
        else:
            # Single-identifier arrow param: ``x => ...``
            for child in node.children:
                if child.type == 'identifier':
                    names.add(context.text(child))
                    break
        return names

    def _collect_pattern_names(self, pattern, context: 'TraversalContext', names: Set[str]) -> None:
        _collect_pattern_identifiers(pattern, context, names)

    def _collect_type_parameter_names(self, node, context: 'TraversalContext') -> Dict[str, str]:
        """Map type-parameter names to their constrained class name (or '').

        Only bare ``type_identifier`` constraints (``T extends Wallet``)
        are resolved. ``object``/primitive constraints, inline object
        shapes and ``keyof Wallet`` stay unconstrained so receivers typed
        as such parameters are never guessed.
        """
        names: Dict[str, str] = {}
        for child in node.children:
            if child.type == 'type_parameters':
                stack = [child]
                while stack:
                    cur = stack.pop()
                    if cur.type == 'type_parameter':
                        param_name: Optional[str] = None
                        constraint = ''
                        for sub in cur.children:
                            if sub.type == 'type_identifier' and param_name is None:
                                param_name = context.text(sub)
                            elif sub.type == 'constraint':
                                constraint = self._constraint_type_name(sub, context)
                        if param_name:
                            names[param_name] = constraint
                        continue
                    for sub in cur.children:
                        stack.append(sub)
        return names

    def _constraint_type_name(self, constraint_node, context: 'TraversalContext') -> str:
        named = [c for c in constraint_node.children if c.is_named]
        if len(named) == 1 and named[0].type == 'type_identifier':
            name = context.text(named[0])
            if name and name not in GENERIC_WRAPPER_TYPES:
                return name
        return ''

    def _type_param_constraint(self, context: 'TraversalContext', name: str) -> Optional[str]:
        for scope in reversed(context.type_param_scopes):
            if name in scope:
                return scope[name] or None
        return None

    def _extract_class_base_name(self, node, context: 'TraversalContext') -> Optional[str]:
        """Return the base class name from ``class_heritage`` if present."""
        for child in node.children:
            if child.type != 'class_heritage':
                continue
            stack = [child]
            while stack:
                cur = stack.pop(0)
                if cur.type in ('identifier', 'type_identifier'):
                    return context.text(cur)
                for sub in cur.children:
                    if sub.type == 'type_arguments':
                        continue
                    stack.append(sub)
        return None

    def _get_field_name(self, node, content_bytes: bytes) -> Optional[str]:
        for child in node.children:
            if child.type in ('property_identifier', 'private_property_identifier'):
                return self._normalize_private_name(
                    content_bytes[child.start_byte:child.end_byte].decode(
                        'utf-8', errors='replace'
                    )
                )
        return None

    @staticmethod
    def _normalize_private_name(name: str) -> str:
        return name[1:] if name.startswith('#') else name

    def _module_local_key(self, context: 'TraversalContext') -> str:
        """Key under which module-level ``local_types`` are stored.

        Uses the file-scope symbol id without creating the symbol; the
        pseudo-symbol is only materialized when a top-level edge is emitted.
        """
        return self._create_symbol_id(context.file_path, FILE_SCOPE_NAME)

    def _ensure_file_scope_symbol(self, context: 'TraversalContext') -> str:
        """Lazily create a file-scope pseudo-symbol for module-level calls.

        Mirrors the PHP strategy: keeps the symbols table free of ghost
        entries on files that have no top-level activity, while giving
        top-level callers a resolvable symbol_id so pending calls produce
        refs rows instead of unresolved ``file:line`` pseudo-callers.
        """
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

    def _call_caller(self, context: 'TraversalContext', current_function: Optional[str],
                     current_class: Optional[str], node) -> Optional[str]:
        if current_function:
            return current_function
        return self._ensure_file_scope_symbol(context)

    def _handle_prototype_method(self, assign_node, context: 'TraversalContext') -> bool:
        """Register prototype methods as ``Class.method`` symbols.

        Covers ``Foo.prototype.bar = function () {}`` (and arrow/function
        expressions) plus the static form ``Foo.bar = function () {}``.
        Returns True when the RHS was consumed as such a method.
        """
        lhs = assign_node.child_by_field_name('left')
        rhs = assign_node.child_by_field_name('right')
        if lhs is None or rhs is None:
            named = [c for c in assign_node.children if c.is_named]
            if len(named) < 2:
                return False
            lhs, rhs = named[0], named[-1]
        if lhs.type != 'member_expression':
            return False
        if rhs.type not in ('function_expression', 'arrow_function', 'function'):
            return False

        property_node = lhs.child_by_field_name('property')
        object_node = lhs.child_by_field_name('object')
        if property_node is None or object_node is None:
            return False
        member = context.text(property_node)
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
                and context.text(inner_prop) == 'prototype'
            ):
                class_name = context.text(inner_obj)
        elif object_node.type == 'identifier':
            head = context.text(object_node)
            # ``Foo.bar = fn`` (static method), skip lowercase helpers that
            # are not types.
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
            signature=self._get_ts_function_signature(rhs, context.content_bytes),
        )
        context.symbol_lookup[full_name] = symbol_id
        context.functions.append(full_name)
        context.class_methods.setdefault(class_name, set()).add(member)
        function_id = f"{context.file_path}::{full_name}"
        self._traverse_function_body(rhs, context, function_id, None)
        return True

    def _handle_module_call(self, node, context: 'TraversalContext') -> bool:
        """Handle ``require('./x')`` / dynamic ``import('./x')`` calls.

        Returns True when the node was a module-loading call (so the caller
        skips edge emission and pending calls). The import specifier is
        appended to ``context.imports``.
        """
        function_node = node.child_by_field_name('function')
        if function_node is None and node.children:
            function_node = node.children[0]
        if function_node is None:
            return False
        if function_node.type == 'identifier':
            fn_name = context.text(function_node)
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
        spec = self._string_literal_value(string_arg, context)
        if spec:
            context.imports.append(spec)
        return True

    def _string_literal_value(self, string_node, context: 'TraversalContext') -> str:
        text = context.text(string_node)
        if len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
            return text[1:-1]
        return text

    def _collect_import_aliases(self, node, context: 'TraversalContext') -> None:
        """Populate ``context.import_aliases`` from an import statement."""
        specifier = None
        source_node = node.child_by_field_name('source')
        if source_node is not None:
            specifier = self._string_literal_value(source_node, context)
        root = context.project_root
        file_path = context.file_path
        base = resolve_module_base(file_path, specifier, root) if (root and specifier) else None
        if base:
            context.imported_bases.add(base)
        # ``import svc = require('./mod')`` (TS CommonJS import form).
        for child in node.children:
            if child.type == 'import_require_clause':
                self._register_require_binding(
                    child, context, self._require_clause_specifier(child, context),
                )
        for child in node.children:
            if child.type != 'import_clause':
                continue
            for sub in child.children:
                if sub.type == 'identifier':
                    # Default import: ``import X from '...'``
                    name = context.text(sub)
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
                            name = context.text(ident)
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
                            for ident in spec.children:
                                if ident.type == 'identifier':
                                    original_node = ident
                                    break
                        if original_node is None:
                            continue
                        original = context.text(original_node)
                        local = context.text(alias_node) if alias_node is not None else original
                        context.import_aliases[local] = original
                        context.imported_bindings.add(local)
                        if root and specifier:
                            target = resolve_import_target(
                                file_path, specifier, original, root,
                            )
                            if target:
                                context.imported_targets[local] = target
                                context.imported_targets.setdefault(original, target)

    def _precollect_imports(self, root_node, context: 'TraversalContext') -> None:
        """Record import bindings before the main traversal.

        Import statements are hoisted in ES modules, and traversal-time
        type resolution (return annotations, property types) needs the
        binding table before it reaches the import statement itself.
        Re-visiting the same import during traversal is idempotent.
        """
        for child in root_node.children:
            if child.type == 'import_statement':
                self._collect_import_aliases(child, context)
            elif child.type in ('lexical_declaration', 'variable_declaration'):
                self._collect_require_declaration(child, context)

    def _require_clause_specifier(self, node, context: 'TraversalContext') -> Optional[str]:
        """Return the specifier of ``import x = require('./m')``."""
        string_node = node.child_by_field_name('source')
        if string_node is None:
            for child in node.children:
                if child.type == 'string':
                    string_node = child
                    break
        if string_node is None:
            return None
        return self._string_literal_value(string_node, context) or None

    def _register_require_binding(
        self,
        node,
        context: 'TraversalContext',
        specifier: Optional[str],
    ) -> None:
        """Register ``import x = require('./m')`` / ``const svc = require('./m')``.

        Binds the namespace base and, when the module default-exports a
        named function/class, the direct symbol target.
        """
        if not specifier:
            return
        name_node = node.child_by_field_name('name')
        if name_node is None:
            for child in node.children:
                if child.type == 'identifier':
                    name_node = child
                    break
        if name_node is None or name_node.type != 'identifier':
            return
        root = context.project_root
        file_path = context.file_path
        if not root:
            return
        local = context.text(name_node)
        context.imported_bindings.add(local)
        default_target = resolve_import_target(
            file_path, specifier, "default", root,
        )
        if default_target:
            context.imported_targets.setdefault(local, default_target)
        base = resolve_module_base(file_path, specifier, root)
        if base:
            context.imported_namespace_bases.setdefault(
                local, follow_cjs_reexports(base, root) or base,
            )

    def _require_specifier(self, value_node, context: 'TraversalContext') -> Optional[str]:
        """Return the literal specifier of ``require('./x')`` /
        ``await import('./x')``, else None."""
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
            if context.text(function_node) not in ('require', 'import'):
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
                return self._string_literal_value(arg, context) or None
        return None

    def _collect_require_declaration(self, node, context: 'TraversalContext') -> None:
        """Handle ``const { charge } = require('./m')`` and
        ``const svc = require('./m')`` at module level.

        Records context import bindings so later calls are emitted
        module-qualified; traversal still walks the declaration normally.
        """
        declaration_parent = node.parent
        if declaration_parent is not None and declaration_parent.type not in (
            'program', 'export_statement', 'statement_block',
        ):
            return
        for child in node.children:
            if child.type != 'variable_declarator':
                continue
            name_node = child.child_by_field_name('name')
            value_node = child.child_by_field_name('value')
            specifier = self._require_specifier(value_node, context)
            if not specifier or name_node is None:
                continue
            root = context.project_root
            file_path = context.file_path
            if not root:
                continue
            if name_node.type == 'identifier':
                self._register_require_binding(child, context, specifier)
                continue
            if name_node.type != 'object_pattern':
                continue
            for member in name_node.children:
                if member.type == 'shorthand_property_identifier_pattern':
                    original = local = context.text(member)
                elif member.type == 'pair_pattern':
                    key_node = member.child_by_field_name('key')
                    value_node_inner = member.child_by_field_name('value')
                    if key_node is None or value_node_inner is None:
                        named = [c for c in member.children if c.is_named]
                        if len(named) < 2:
                            continue
                        key_node, value_node_inner = named[0], named[-1]
                    if key_node.type not in (
                        'property_identifier', 'identifier', 'string',
                    ):
                        continue
                    original = context.text(key_node).strip("'\"")
                    if value_node_inner.type != 'identifier':
                        continue
                    local = context.text(value_node_inner)
                else:
                    continue
                if not local or not original:
                    continue
                context.imported_bindings.add(local)
                context.import_aliases.setdefault(local, original)
                target = resolve_import_target(
                    file_path, specifier, original, root,
                )
                if target:
                    context.imported_targets.setdefault(local, target)
                    context.imported_targets.setdefault(original, target)

    def _collect_local_declarations(self, root_node, context: 'TraversalContext') -> None:
        """Record top-level local declaration names for shadowing checks."""
        content = context.content_bytes

        def handle(node) -> None:
            node_type = node.type
            if node_type in ('function_declaration', 'function_signature'):
                name = self._get_function_name(node, content)
                if name:
                    context.local_decl_names.add(name)
                return
            if node_type in ('class_declaration', 'abstract_class_declaration'):
                name = self._get_class_name(node, content)
                if name:
                    context.local_decl_names.add(name)
                return
            if node_type == 'interface_declaration':
                name = self._get_interface_name(node, content)
                if name:
                    context.local_decl_names.add(name)
                return
            if node_type == 'enum_declaration':
                name = self._get_function_name(node, content)
                if name:
                    context.local_decl_names.add(name)
                return
            if node_type in ('lexical_declaration', 'variable_declaration'):
                for child in node.children:
                    if child.type == 'variable_declarator':
                        name_node = child.child_by_field_name('name')
                        # ``const svc = require('./m')`` is an import, not
                        # a local declaration shadowing imports.
                        if self._require_specifier(
                            child.child_by_field_name('value'), context,
                        ):
                            continue
                        if name_node is not None and name_node.type == 'identifier':
                            context.local_decl_names.add(context.text(name_node))
                return
            if node_type == 'export_statement':
                for child in node.children:
                    handle(child)

        for child in root_node.children:
            handle(child)

    def _imported_qualified(self, context: 'TraversalContext', name: Optional[str]) -> Optional[str]:
        """Return ``module_base.symbol`` for an imported name, else None."""
        if not name or name in context.local_decl_names:
            return None
        target = context.imported_targets.get(name)
        if target:
            # Empty symbol marks a namespace binding (``export * as ns``):
            # the member is qualified separately.
            return f"{target[0]}.{target[1]}" if target[1] else target[0]
        base = context.imported_namespace_bases.get(name)
        if base:
            return base
        return None

    def _resolve_import_local(self, context: 'TraversalContext', name: Optional[str]) -> Optional[str]:
        """Qualify an imported binding, falling back to the alias mapping.

        Handles dotted names (``ns.Thing`` / ``Svc.save``) by qualifying
        the head binding and keeping the trailing member path.
        """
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

    def _normalize_type_ref(self, context: 'TraversalContext', raw: Optional[str]) -> Optional[str]:
        """Normalize a type reference to ``Class`` or ``module_base.Class``.

        An already-qualified reference produced by ``new``/import resolution
        is kept intact. A bare type identifier is mapped to the imported
        binding's module when the name is imported, so same-named classes
        in other modules cannot be cross-wired.
        """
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

    def _apply_import_alias(self, context: 'TraversalContext', name: Optional[str]) -> Optional[str]:
        if not name:
            return name
        if '.' in name:
            head, rest = name.split('.', 1)
            mapped = context.import_aliases.get(head)
            if mapped and mapped != head:
                return f"{mapped}.{rest}"
            return name
        return context.import_aliases.get(name, name)

    def _register_call(self, context: 'TraversalContext', caller: str, called: str) -> None:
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

    def _edge_caller(
        self,
        context: 'TraversalContext',
        current_function: Optional[str],
        current_class: Optional[str],
        node,
    ) -> str:
        """Pick a caller key for auxiliary edges (new/type_annotation/JSX).

        Prefers the enclosing method, then the enclosing class as a
        pseudo-symbol, then the synthetic file-scope symbol. Never emits a
        ``file:line`` pseudo-caller, because that cannot resolve against a
        registered symbol_id and would pollute ``called_by``/``refs``.
        """
        if current_function:
            return current_function
        if current_class:
            return f"{context.file_path}::{current_class}"
        return self._ensure_file_scope_symbol(context)

    def _resolve_new_class_name(self, node, context: 'TraversalContext') -> Optional[str]:
        """Extract the class name from a ``new Foo(...)`` expression."""
        ctor_node = node.child_by_field_name('constructor')
        if ctor_node is None:
            for child in node.children:
                if child.type in ('identifier', 'member_expression', 'type_identifier'):
                    ctor_node = child
                    break
        if ctor_node is None:
            return None
        if ctor_node.type in ('identifier', 'type_identifier'):
            return self._resolve_import_local(context, context.text(ctor_node))
        if ctor_node.type == 'member_expression':
            property_node = ctor_node.child_by_field_name('property')
            qualifier_node = ctor_node.child_by_field_name('object')
            qualifier = self._resolve_member_qualifier(qualifier_node, context, None)
            if property_node is None:
                return None
            prop = context.text(property_node)
            return f"{qualifier}.{prop}" if qualifier else prop
        return None

    def _collect_type_identifiers(self, node, context: 'TraversalContext') -> List[str]:
        """Yield user-defined type names reachable from a ``type_annotation``.

        Walks the sub-tree once and returns every ``type_identifier``
        leaf. Descending into ``generic_type`` and ``type_arguments``
        covers ``Array<UserDto>`` / ``Promise<Foo>``. Primitive
        ``predefined_type`` nodes are never emitted. Type-parameter scopes
        (``<T>``) and ``type_parameters`` subtrees are skipped so generic
        parameters do not leak into the call graph.
        """
        names: List[str] = []
        type_params = self._current_type_params(context)
        stack = [node]
        while stack:
            cur = stack.pop()
            if cur.type == 'type_identifier':
                name = context.text(cur)
                if (
                    name
                    and name not in names
                    and name not in type_params
                    and name not in GENERIC_WRAPPER_TYPES
                ):
                    names.append(name)
                continue
            if cur.type in ('predefined_type', 'type_parameters', 'type_parameter'):
                continue
            for child in cur.children:
                stack.append(child)
        return names

    def _current_type_params(self, context: 'TraversalContext') -> Set[str]:
        result: Set[str] = set()
        for scope in context.type_param_scopes:
            result.update(scope)
        return result

    def _collect_callback_arguments(
        self,
        node,
        context: 'TraversalContext',
        caller: str,
        current_class: Optional[str],
        current_function: Optional[str]
    ) -> None:
        arguments_node = node.child_by_field_name('arguments')
        if not arguments_node:
            return

        for argument in arguments_node.children:
            if not getattr(argument, "is_named", False):
                continue
            # Do not treat a local/parameter identifier passed as a value
            # (``handle(user, data)``) as a callback reference.
            if argument.type == 'identifier':
                name = context.text(argument)
                if self._is_local_or_param(context, name):
                    continue
                name = self._resolve_import_local(context, name)
                self._register_call(context, caller, name)
                continue
            callback_name = self._resolve_argument_reference(argument, context, current_class)
            if callback_name:
                self._register_call(
                    context,
                    caller,
                    self._resolve_import_local(context, callback_name),
                )

    def _is_local_or_param(self, context: 'TraversalContext', name: str) -> bool:
        for scope in reversed(context.variable_scopes):
            if name in scope:
                return True
        return False

    def _resolve_argument_reference(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str]
    ) -> Optional[str]:
        node_type = node.type

        if node_type == 'identifier':
            return self._resolve_import_local(context, context.text(node))

        if node_type == 'member_expression':
            property_node = node.child_by_field_name('property')
            if property_node is None:
                for child in node.children:
                    if child.type in ['property_identifier', 'identifier']:
                        property_node = child
                        break
            if property_node is None:
                return None

            property_name = context.text(property_node)
            qualifier_node = node.child_by_field_name('object')
            qualifier = self._resolve_member_qualifier(
                qualifier_node,
                context,
                current_class
            )
            if not qualifier:
                for child in node.children:
                    if child is property_node:
                        continue
                    qualifier = self._resolve_member_qualifier(
                        child,
                        context,
                        current_class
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
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str] = None,
    ) -> Optional[str]:
        function_node = node.child_by_field_name('function')
        if function_node is None and node.children:
            function_node = node.children[0]
        if function_node is None:
            return None

        if function_node.type == 'identifier':
            raw_name = context.text(function_node)
            name = self._apply_import_alias(context, raw_name)
            if current_class:
                # Direct in-class call: prefer ``CurrentClass.name`` so
                # resolution does not depend on symbol source order.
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
                    if child.type in ['property_identifier', 'identifier']:
                        property_node = child
                        break
            if property_node is None:
                return None

            property_name = self._normalize_private_name(context.text(property_node))
            qualifier_node = function_node.child_by_field_name('object')
            if qualifier_node is not None and qualifier_node.type == 'super' and current_class:
                base = context.class_bases.get(current_class)
                if base:
                    return f"{base}.{property_name}"
            qualifier = self._resolve_member_qualifier(
                qualifier_node,
                context,
                current_class,
                current_function,
            )
            if not qualifier:
                for child in function_node.children:
                    if child is property_node:
                        continue
                    qualifier = self._resolve_member_qualifier(
                        child,
                        context,
                        current_class,
                        current_function,
                    )
                    if qualifier:
                        break
            if qualifier:
                if qualifier.startswith("__chain__:"):
                    # Deferred return-type chain: builder resolves the
                    # callee's return type from its stored signature.
                    return f"{qualifier}|{property_name}"
                return f"{qualifier}.{property_name}"
            return property_name

        return None

    def _resolve_member_qualifier(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str] = None,
    ) -> Optional[str]:
        """Resolve the textual (or type-resolved) qualifier of a member
        access.

        When ``current_function`` / ``current_class`` are supplied and
        the receiver is a known typed local or ``this.<prop>``, returns
        the owning **type name** rather than the raw identifier. This
        is what lets ``svc.foo()`` and ``this.usersService.findById()``
        land on ``Svc.foo`` / ``UsersService.findById`` in the refs
        table instead of an unqualified method name.

        FN guard: if type lookup fails, falls back to the literal
        receiver text so existing behaviour is preserved.
        """
        if node is None:
            return None

        # Unwrap non-null (``x!``), parenthesized (``(x)``) and type casts
        # (``x as T`` / ``x satisfies T`` / ``<T>x``) so their inner
        # receiver resolves normally.
        node = self._unwrap_expression(node)
        if node is None:
            return None

        node_type = node.type
        if node_type == 'this':
            return current_class

        if node_type == 'subscript_expression':
            # ``items[0]`` where ``items`` is a flat collection
            # (``Wallet[]`` / ``Array<Wallet>`` / ``this.wallets``)
            # evaluates to the element type. Nested arrays return None.
            return self._element_type_of_receiver(
                node, context, current_class, current_function
            )

        if node_type == 'call_expression':
            # ``require('./mod').member()`` / ``require('./mod')?.member()``:
            # qualify through the required module base.
            specifier = self._require_specifier(node, context)
            if specifier:
                base = resolve_module_base(
                    context.file_path, specifier, context.project_root,
                )
                if base:
                    return base
            return None

        if node_type == 'identifier':
            var_name = context.text(node)
            # A flat collection receiver (``items: Wallet[]``) has no single
            # class type; member calls like ``items.forEach(...)`` must not
            # be qualified as a class member.
            if self._lookup_element_local(context, current_function, var_name):
                return None
            # Local-var typed at assignment time wins over the bare name.
            if current_function:
                typed = context.local_types.get(current_function, {}).get(var_name)
                if typed:
                    return typed
                chain = context.chain_locals.get(current_function, {}).get(var_name)
                if chain:
                    return f"__chain__:{chain}"
                if var_name in context.opaque_call_locals.get(current_function, set()):
                    # Opaque imported-call local: no type known, so drop the
                    # receiver and let suffix resolution try the bare method.
                    return None
            # Module-level locals use the file-scope key.
            module_key = self._module_local_key(context)
            typed = context.local_types.get(module_key, {}).get(var_name)
            if typed:
                return typed
            chain = context.chain_locals.get(module_key, {}).get(var_name)
            if chain:
                return f"__chain__:{chain}"
            if var_name in context.opaque_call_locals.get(module_key, set()):
                return None
            return self._resolve_import_local(context, var_name)

        if node_type == 'member_expression':
            # ``this.<prop>`` → look up declared/promoted property type.
            object_node = node.child_by_field_name('object')
            property_node = node.child_by_field_name('property')
            if property_node is None:
                for child in node.children:
                    if child.type in ['property_identifier', 'private_property_identifier', 'identifier']:
                        property_node = child
                        break
            if (
                property_node is not None
                and object_node is not None
                and object_node.type == 'this'
                and current_class
            ):
                prop_name = self._normalize_private_name(context.text(property_node))
                typed = context.property_types.get(current_class, {}).get(prop_name)
                if typed:
                    return typed

            if property_node is None:
                return None

            if object_node is not None and object_node.type == 'identifier':
                # A flat collection parameter/local (``items: Wallet[]``) has
                # no single class type; do not resolve ``items.forEach`` to
                # ``Wallet.forEach``.
                if self._lookup_element_local(
                    context, current_function, context.text(object_node)
                ):
                    return None
                # ``app.wallet.pay()`` where ``app: { wallet: Wallet }``:
                # resolve inline object-literal parameter property types.
                param_key = current_function or self._module_local_key(context)
                props = context.param_object_props.get(param_key, {}).get(
                    context.text(object_node)
                )
                if not props:
                    props = context.object_literal_props.get(
                        context.text(object_node)
                    )
                if props:
                    prop_name = self._normalize_private_name(
                        context.text(property_node)
                    )
                    typed = props.get(prop_name)
                    if typed:
                        return typed

                # ``a.service.pay()`` where ``a: App`` and ``App`` declares a
                # getter / field ``service: Wallet``: resolve the property
                # type through the identifier's known class type.
                ident_name = context.text(object_node)
                ident_type = None
                if current_function:
                    ident_type = context.local_types.get(
                        current_function, {}
                    ).get(ident_name)
                if not ident_type:
                    ident_type = context.local_types.get(
                        self._module_local_key(context), {}
                    ).get(ident_name)
                if ident_type:
                    prop_name = self._normalize_private_name(
                        context.text(property_node)
                    )
                    typed = context.property_types.get(ident_type, {}).get(prop_name)
                    if typed:
                        return typed

            if (
                object_node is not None
                and object_node.type == 'identifier'
                and current_class
                and context.text(object_node) == current_class
            ):
                # ``App.wallet.pay()``: static field access through the class
                # name resolves to the declared property type.
                prop_name = self._normalize_private_name(context.text(property_node))
                typed = context.property_types.get(current_class, {}).get(prop_name)
                if typed:
                    return typed

            qualifier = self._resolve_member_qualifier(
                object_node,
                context,
                current_class,
                current_function,
            )
            if not qualifier:
                for child in node.children:
                    if child is property_node:
                        continue
                    qualifier = self._resolve_member_qualifier(
                        child,
                        context,
                        current_class,
                        current_function,
                    )
                    if qualifier:
                        break

            property_name = self._normalize_private_name(context.text(property_node))
            if qualifier:
                if qualifier.startswith("__chain__:"):
                    # Deferred return-type chain: builder resolves the
                    # callee's return type from its stored signature.
                    return f"{qualifier}|{property_name}"
                # ``this.box.wallet`` / ``a.b.wallet`` / ``this.box.wallets``:
                # when the receiver type owns a declared field of this name,
                # the member expression evaluates to that field's type (or
                # its flat element type for collection fields).
                field_type = self._lookup_field_type(
                    context, qualifier, property_name
                )
                if field_type:
                    return field_type
                field_element = self._lookup_field_element_type(
                    context, qualifier, property_name
                )
                if field_element:
                    return None
                return f"{qualifier}.{property_name}"
            return property_name

        return None

    def _unwrap_expression(self, node):
        """Strip non-null, parenthesized and type-assertion wrappers."""
        while node is not None:
            if node.type == 'non_null_expression':
                for child in node.children:
                    if child.is_named:
                        node = child
                        break
                else:
                    return None
                continue
            if node.type == 'parenthesized_expression':
                inner = None
                for child in node.children:
                    if child.is_named:
                        inner = child
                        break
                if inner is None:
                    return None
                node = inner
                continue
            if node.type in ('as_expression', 'satisfies_expression'):
                for child in node.children:
                    if child.is_named and child.type not in (
                        'type_identifier', 'generic_type', 'predefined_type',
                        'union_type', 'intersection_type', 'type_arguments',
                    ):
                        node = child
                        break
                else:
                    return None
                continue
            if node.type == 'await_expression':
                inner = None
                for child in node.children:
                    if child.is_named:
                        inner = child
                        break
                if inner is None:
                    return None
                node = inner
                continue
            if node.type == 'type_assertion':
                inner = None
                for child in node.children:
                    if child.type == 'parenthesized_expression':
                        inner = child
                        break
                if inner is None:
                    return None
                node = inner
                continue
            break
        return node

    # ── Receiver-type capture helpers ─────────────────────────────────

    def _capture_class_property_types(
        self,
        class_node,
        context: 'TraversalContext',
        class_name: str,
    ) -> None:
        """Populate ``context.property_types[class_name]`` from the three
        common TS/NestJS/Angular DI surfaces:

            * ``private svc: Svc``            (public_field_definition)
            * ``constructor(private svc: Svc)`` (promoted required_parameter)
            * ``constructor(svc: Svc) { this.svc = svc; }``
              (classic constructor-body assignment)

        Precedence when the same property is declared by multiple
        surfaces: field declaration wins, then promoted parameter, then
        body assignment. The first writer to ``props[prop]`` holds; later
        writers short-circuit. This keeps the stronger/explicit signal
        authoritative and prevents body-assignment inference from
        overwriting a direct type annotation.

        FP guard: body-assignment inference only resolves RHS expressions
        we can statically prove: an ``identifier`` that names a typed
        constructor parameter, or a ``new Foo()`` expression. Anything
        else (method calls, conditionals, spreads) is silently ignored,
        so opaque initializers never introduce phantom property types.
        """
        body = class_node.child_by_field_name('body')
        if body is None:
            for child in class_node.children:
                if child.type == 'class_body':
                    body = child
                    break
        if body is None:
            return

        props = context.property_types.setdefault(class_name, {})
        element_props = context.field_element_types.setdefault(class_name, {})
        for member in body.children:
            if member.type == 'public_field_definition':
                prop_name: Optional[str] = None
                type_node = None
                type_name: Optional[str] = None
                value_node = None
                for sub in member.children:
                    if sub.type in ('property_identifier', 'private_property_identifier') and prop_name is None:
                        prop_name = self._normalize_private_name(context.text(sub))
                    elif sub.type == 'type_annotation' and type_node is None:
                        type_node = sub
                        type_name = self._extract_first_type_identifier(sub, context)
                    elif sub.type == 'new_expression' and value_node is None:
                        value_node = sub
                if prop_name and type_node is not None and self._is_collection_type_node(type_node, context):
                    # ``wallets: Wallet[] = []`` / ``items: Array<Wallet>``:
                    # record the element type separately so ``this.wallets``
                    # itself never resolves to ``Wallet.forEach`` and nested
                    # arrays stay untyped (no guessing).
                    elem = self._collection_element_type(type_node, context)
                    if elem and prop_name not in element_props and prop_name not in props:
                        element_props[prop_name] = elem
                    continue
                if prop_name and not type_name and value_node is not None:
                    # `private wallet = new Wallet()` / `static wallet = new Wallet()`
                    # without an explicit type annotation.
                    inferred_class = self._resolve_new_class_name(value_node, context)
                    if inferred_class:
                        type_name = inferred_class
                if prop_name and type_name and prop_name not in props:
                    props[prop_name] = self._normalize_type_ref(context, type_name)
                continue

            if member.type != 'method_definition':
                continue

            # Getter accessor: `get service(): Wallet { ... }` behaves like a
            # read-only property whose type is the declared return annotation.
            is_getter = any(
                not sub.is_named and context.text(sub) == 'get'
                for sub in member.children
            )
            if is_getter:
                getter_name: Optional[str] = None
                getter_type_node = None
                getter_type: Optional[str] = None
                for sub in member.children:
                    if sub.type in ('property_identifier', 'private_property_identifier') and getter_name is None:
                        getter_name = self._normalize_private_name(context.text(sub))
                    elif sub.type == 'type_annotation' and getter_type_node is None:
                        getter_type_node = sub
                        getter_type = self._extract_first_type_identifier(sub, context)
                if getter_name and getter_type_node is not None and self._is_collection_type_node(getter_type_node, context):
                    elem = self._collection_element_type(getter_type_node, context)
                    if elem and getter_name not in element_props and getter_name not in props:
                        element_props[getter_name] = elem
                    continue
                if getter_name and getter_type and getter_name not in props:
                    props[getter_name] = self._normalize_type_ref(context, getter_type)
                continue

            is_ctor = False
            params_node = None
            block_node = None
            for sub in member.children:
                if sub.type in ('property_identifier', 'private_property_identifier'):
                    if self._normalize_private_name(context.text(sub)) == 'constructor':
                        is_ctor = True
                elif sub.type == 'formal_parameters':
                    params_node = sub
                elif sub.type == 'statement_block':
                    block_node = sub
            if not is_ctor or params_node is None:
                continue

            # Build param_name -> type map for every typed parameter
            # (including non-promoted ones). Promoted params are also
            # written into ``props`` immediately so classic and promoted
            # styles can coexist on the same constructor signature.
            ctor_param_types: Dict[str, str] = {}
            for param in params_node.children:
                if param.type not in ('required_parameter', 'optional_parameter'):
                    continue
                has_visibility = False
                p_name: Optional[str] = None
                p_type: Optional[str] = None
                for sub in param.children:
                    if sub.type == 'accessibility_modifier':
                        has_visibility = True
                    elif sub.type == 'readonly' or (
                        not sub.is_named and context.text(sub) == 'readonly'
                    ):
                        has_visibility = True
                    elif sub.type == 'identifier' and p_name is None:
                        p_name = context.text(sub)
                    elif sub.type == 'type_annotation' and p_type is None:
                        p_type = self._extract_first_type_identifier(sub, context)
                if p_name and p_type:
                    ctor_param_types[p_name] = self._normalize_type_ref(context, p_type)
                    if has_visibility and p_name not in props:
                        props[p_name] = ctor_param_types[p_name]

            if block_node is not None:
                self._capture_constructor_body_assignments(
                    block_node, context, props, ctor_param_types
                )

    def _capture_constructor_body_assignments(
        self,
        block_node,
        context: 'TraversalContext',
        props: Dict[str, str],
        ctor_param_types: Dict[str, str],
    ) -> None:
        """Walk a constructor ``statement_block`` and register
        ``this.<prop> = <rhs>`` assignments whose RHS we can statically
        type-resolve. Called only once, after the constructor's formal
        parameters have been mapped to types.

        Resolves two narrow shapes (by design, to keep FP risk low):

            * ``this.x = paramName``   → use ``ctor_param_types`` lookup.
            * ``this.x = new Foo(...)`` → reuse ``_resolve_new_class_name``.

        Everything else (method calls, ternaries, spreads, ``null``
        sentinels) is a no-op so unresolved assignments never produce a
        phantom property type.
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
                    if child.type in ('property_identifier', 'private_property_identifier'):
                        lhs_prop = child
                        break
            if lhs_obj is None or lhs_obj.type != 'this' or lhs_prop is None:
                continue
            prop_name = self._normalize_private_name(context.text(lhs_prop))
            # Stronger signals (field decl / promoted param) already won.
            if prop_name in props:
                continue

            type_name: Optional[str] = None
            if rhs.type == 'identifier':
                ident = context.text(rhs)
                type_name = ctor_param_types.get(ident)
            elif rhs.type == 'new_expression':
                type_name = self._resolve_new_class_name(rhs, context)
            # Everything else stays unresolved by design (FP guard).

            if type_name:
                props[prop_name] = self._normalize_type_ref(context, type_name)

    def _capture_local_type(
        self,
        declarator_node,
        context: 'TraversalContext',
        func_key: str,
        current_class: Optional[str] = None,
    ) -> None:
        """Record ``const x = new Foo()``, ``const x: Foo = ...``, or
        ``const x = getSvc()`` (where ``getSvc(): Foo``) into
        ``context.local_types[func_key]`` so a later ``x.bar()`` resolves
        to ``Foo.bar`` in the refs table.

        FP guard: call-expression initializers are only typed when the
        callee declares an explicit return annotation we already
        collected (or a ``this.method(): T`` in the current class).
        Arbitrary calls (``const user = repo.find()``) stay unresolved to
        avoid cross-wiring unrelated classes that share a method name.
        """
        name_node = declarator_node.child_by_field_name('name')
        value_node = declarator_node.child_by_field_name('value')
        if name_node is None or name_node.type != 'identifier':
            return
        var_name = context.text(name_node)
        type_name: Optional[str] = None

        type_annot = declarator_node.child_by_field_name('type')
        if type_annot is None:
            for child in declarator_node.children:
                if child.type == 'type_annotation':
                    type_annot = child
                    break
        if type_annot is not None:
            if self._is_local_collection_type(type_annot, context):
                # Array-syntax local (``const items: Wallet[] = []`` /
                # nested ``Wallet[][]``): record the flat element type when
                # known; nested arrays get none (no guessing) and never
                # fall through to scalar receiver typing.
                elem = self._let_collection_element_type(type_annot, context)
                if elem:
                    context.element_locals.setdefault(func_key, {})[var_name] = elem
                return
            type_name = self._extract_first_type_identifier(type_annot, context)

        if type_name is None and value_node is not None:
            unwrapped = self._unwrap_expression(value_node)
            if unwrapped is not None and unwrapped.type == 'subscript_expression':
                # ``const w = items[0]`` where ``items: Wallet[]``.
                elem = self._element_type_of_receiver(
                    unwrapped.child_by_field_name('object'),
                    context, current_class, func_key,
                )
                if elem:
                    context.local_types.setdefault(func_key, {})[var_name] = elem
                return
            if unwrapped is not None and unwrapped.type == 'new_expression':
                type_name = self._resolve_new_class_name(unwrapped, context)
            elif unwrapped is not None and unwrapped.type == 'call_expression':
                type_name = self._infer_call_return_type(
                    unwrapped, context, current_class
                )
                if type_name is None and self._is_imported_call(unwrapped, context):
                    # Imported factory whose return annotation is not visible
                    # in this file: mark the local opaque so a later
                    # ``s.save()`` falls back to the bare method name, and
                    # also record a chain marker so the builder can read the
                    # callee's signature return type when it is available.
                    context.opaque_call_locals.setdefault(func_key, set()).add(var_name)
                    chain_callee = self._chain_callee_name(unwrapped, context)
                    if chain_callee:
                        context.chain_locals.setdefault(func_key, {})[var_name] = chain_callee
            elif unwrapped is not None and unwrapped.type in (
                'binary_expression', 'ternary_expression',
            ):
                # `const svc = p ?? new Pricing()` / `p || new Pricing()` /
                # `p ? p : new Pricing()`: the nullish/fallback forms all
                # evaluate to a Pricing instance on the fallback path.
                type_name = self._infer_fallback_type(
                    unwrapped, context, current_class, func_key,
                )
            elif unwrapped is not None and unwrapped.type == 'object':
                # ``const o = { wallet: new Wallet() }``: record property
                # types so ``o.wallet.pay()`` resolves.
                literal_props = self._object_literal_value_props(
                    unwrapped, context, current_class, func_key
                )
                if literal_props:
                    context.object_literal_props[var_name] = literal_props

        if type_name:
            # Preserve any module qualification (``src/a.Svc``) and resolve
            # plain imported type names to their module-qualified form so
            # the refs resolver cannot cross-wire same-named classes.
            type_name = self._normalize_type_ref(context, type_name)
            context.local_types.setdefault(func_key, {})[var_name] = type_name

    def _object_literal_value_props(
        self,
        object_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        func_key: str,
    ) -> Optional[Dict[str, str]]:
        """Property types of an object literal whose values resolve.

        Only values with a known type (``new Wallet()``, typed call return,
        typed local) are recorded; unknown values leave the property untyped.
        """
        props: Dict[str, str] = {}
        for pair in object_node.named_children:
            if pair.type != 'pair':
                continue
            key_node = pair.child_by_field_name('key')
            value_node = pair.child_by_field_name('value')
            if key_node is None or value_node is None:
                named = [c for c in pair.children if c.is_named]
                if len(named) < 2:
                    continue
                key_node, value_node = named[0], named[-1]
            key = context.text(key_node).strip("'\"")
            if not key:
                continue
            value_type = self._infer_expression_type(
                value_node, context, current_class, func_key
            )
            if value_type:
                props[key] = self._normalize_type_ref(context, value_type)
        return props or None

    def _capture_destructured_local_types(
        self,
        pattern_node,
        value_node,
        context: 'TraversalContext',
        func_key: Optional[str],
        current_class: Optional[str] = None,
    ) -> None:
        """Resolve destructured bindings from a known object type.

        ``const { wallet } = this; wx.pay()`` / ``const { inner } = this.app``:
        when the RHS resolves to a class (``this``, ``this.<prop>``, typed
        local) and every destructured key is a known declared property of
        that class, record each local's value type. Unknown keys stay
        untyped (no guessing).
        """
        if func_key is None or value_node is None:
            return
        if pattern_node.type != 'object_pattern':
            return
        source_type = self._resolve_member_qualifier(
            value_node, context, current_class, func_key,
        )
        props: Optional[Dict[str, str]] = None
        if source_type:
            props = context.property_types.get(source_type)
        if not props and value_node.type == 'identifier':
            # ``const { wallet } = app`` where ``app: { wallet: Wallet }``.
            props = context.param_object_props.get(func_key, {}).get(
                context.text(value_node)
            )
            if not props:
                props = context.object_literal_props.get(
                    context.text(value_node)
                )
        if not props:
            return
        for member in pattern_node.children:
            if member.type == 'shorthand_property_identifier_pattern':
                local_name = original = context.text(member)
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
                original = context.text(key_node).strip("'\"")
                local_name = context.text(value_inner)
            else:
                continue
            typed = props.get(original)
            if typed:
                context.local_types.setdefault(func_key, {})[local_name] = (
                    self._normalize_type_ref(context, typed)
                )

    def _infer_fallback_type(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        func_key: str,
    ) -> Optional[str]:
        """Resolve the common type of ``a ?? b`` / ``a || b`` / ``a ? b : c``.

        Only accepts a single unambiguous type: the branches that are
        typed must agree. Untyped or opaque branches (unknown identifiers,
        calls without return annotations) are ignored so a wrong class is
        never inferred.
        """
        candidates = []
        if node.type == 'ternary_expression':
            for field in ('consequence', 'alternative'):
                branch = node.child_by_field_name(field)
                if branch is not None:
                    candidates.append(branch)
        else:
            operator_node = node.child_by_field_name('operator')
            operator = context.text(operator_node) if operator_node is not None else ''
            if operator not in ('??', '||'):
                return None
            for field in ('left', 'right'):
                branch = node.child_by_field_name(field)
                if branch is not None:
                    candidates.append(branch)
        resolved: Optional[str] = None
        for branch in candidates:
            branch_type = self._infer_expression_type(
                branch, context, current_class, func_key,
            )
            if not branch_type:
                continue
            if resolved is None:
                resolved = branch_type
            elif resolved != branch_type:
                return None
        return resolved

    def _infer_expression_type(
        self,
        node,
        context: 'TraversalContext',
        current_class: Optional[str],
        func_key: str,
    ) -> Optional[str]:
        """Best-effort static type of a simple expression for fallbacks."""
        unwrapped = self._unwrap_expression(node)
        if unwrapped is None:
            return None
        if unwrapped.type == 'new_expression':
            return self._resolve_new_class_name(unwrapped, context)
        if unwrapped.type == 'call_expression':
            return self._infer_call_return_type(unwrapped, context, current_class)
        if unwrapped.type == 'identifier':
            name = context.text(unwrapped)
            return context.local_types.get(func_key, {}).get(name)
        return None

    def _infer_call_return_type(
        self,
        call_node,
        context: 'TraversalContext',
        current_class: Optional[str],
    ) -> Optional[str]:
        """Resolve the declared return type of a direct call expression.

        Only handles ``fn(...)`` (identifier, alias-resolved) and
        ``this.method(...)``; anything else stays unresolved rather than
        guessed. Returns ``None`` when the function has no explicit return
        annotation or the annotation was ambiguous.
        """
        function_node = call_node.child_by_field_name('function')
        if function_node is None and call_node.children:
            function_node = call_node.children[0]
        if function_node is None:
            return None
        if function_node.type == 'identifier':
            name = context.text(function_node)
            if not self._apply_import_alias(context, name):
                return None
            return context.function_return_types.get(name) or None
        if function_node.type == 'member_expression':
            object_node = function_node.child_by_field_name('object')
            property_node = function_node.child_by_field_name('property')
            if property_node is None:
                for child in function_node.children:
                    if child.type in ('property_identifier', 'identifier'):
                        property_node = child
                        break
            if object_node is None or property_node is None:
                return None
            method = self._normalize_private_name(context.text(property_node))
            if object_node.type == 'this' and current_class:
                return context.function_return_types.get(f"{current_class}.{method}") or None
            # `const w = f.make();` / `const w = make().hook();`: resolve the
            # receiver type then read the method's declared return type.
            qualifier = self._resolve_member_qualifier(
                object_node, context, current_class, None
            )
            if qualifier and not qualifier.startswith("__chain__:"):
                return context.function_return_types.get(f"{qualifier.rsplit('.', 1)[-1]}.{method}") or None
        return None

    def _is_imported_call(
        self,
        call_node,
        context: 'TraversalContext',
    ) -> bool:
        """True when ``call_node`` calls a binding imported in this file."""
        return self._call_callee_text(call_node, context) is not None

    def _chain_callee_name(
        self,
        call_node,
        context: 'TraversalContext',
    ) -> Optional[str]:
        """Callee name recorded for deferred return-type chains.

        Bare imported functions keep their simple name; namespace calls
        (``ns.make()``) become ``ns.make`` so the builder resolves the
        right symbol.
        """
        function_node = call_node.child_by_field_name('function')
        if function_node is None and call_node.children:
            function_node = call_node.children[0]
        if function_node is None:
            return None
        if function_node.type == 'identifier':
            name = context.text(function_node)
            if name in context.imported_bindings:
                return name
            return None
        if function_node.type == 'member_expression':
            object_node = function_node.child_by_field_name('object')
            property_node = function_node.child_by_field_name('property')
            if (
                object_node is not None
                and object_node.type == 'identifier'
                and property_node is not None
            ):
                head = context.text(object_node)
                prop = self._normalize_private_name(context.text(property_node))
                if head in context.imported_bindings or head in context.imported_namespaces:
                    # The builder indexes the member under its short name.
                    return prop
        return None

    def _call_callee_text(
        self,
        call_node,
        context: 'TraversalContext',
    ) -> Optional[str]:
        """Return the alias-resolved callee name for imported bindings."""
        function_node = call_node.child_by_field_name('function')
        if function_node is None and call_node.children:
            function_node = call_node.children[0]
        if function_node is None:
            return None
        if function_node.type == 'identifier':
            name = context.text(function_node)
            if name in context.imported_bindings:
                return self._resolve_import_local(context, name)
            return None
        if function_node.type == 'member_expression':
            object_node = function_node.child_by_field_name('object')
            if object_node is None:
                for child in function_node.children:
                    if child.type == 'identifier':
                        object_node = child
                        break
            if object_node is not None and object_node.type == 'identifier':
                head = context.text(object_node)
                if head in context.imported_namespaces:
                    property_node = function_node.child_by_field_name('property')
                    if property_node is not None:
                        prop = self._normalize_private_name(context.text(property_node))
                        return self._resolve_import_local(context, f"{head}.{prop}")
        return None

    def _extract_first_type_identifier(
        self,
        type_annotation_node,
        context: 'TraversalContext',
    ) -> Optional[str]:
        """Return the first user-defined ``type_identifier`` inside a
        ``type_annotation`` subtree, unwrapping generic wrappers.

        Walks children in source order; skips ``predefined_type`` so
        primitives never leak. For union/generic types (``Foo | null``,
        ``Array<Foo>``) returns the leftmost useful type_identifier:
        a generic wrapper like ``Array<Svc>`` or ``Promise<Svc>`` is
        replaced by its first type argument so the receiver type resolves
        to ``Svc`` instead of the wrapper name.
        """
        queue = [type_annotation_node]
        while queue:
            cur = queue.pop(0)
            if cur.type == 'generic_type':
                base = self._generic_type_base(cur, context)
                if base in GENERIC_WRAPPER_TYPES:
                    # Unwrap wrapper generic to its first type argument so
                    # ``Readonly<Partial<Svc>>`` resolves to ``Svc``.
                    for child in cur.children:
                        if child.type == 'type_arguments':
                            queue.append(child)
                    continue
                if base:
                    if base not in self._current_type_params(context):
                        return base
                    constraint = self._type_param_constraint(context, base)
                    if constraint and constraint not in self._current_type_params(context):
                        return constraint
                    continue
            if cur.type == 'type_identifier':
                name = context.text(cur)
                if name in GENERIC_WRAPPER_TYPES:
                    continue
                if name in self._current_type_params(context):
                    constraint = self._type_param_constraint(context, name)
                    if constraint and constraint not in self._current_type_params(context):
                        return constraint
                    continue
                return name
            if cur.type == 'predefined_type':
                continue
            for child in cur.children:
                queue.append(child)
        return None

    @staticmethod
    def _generic_type_base(node, context: 'TraversalContext') -> Optional[str]:
        for child in node.children:
            if child.type == 'type_identifier':
                return context.text(child)
        return None

    def _is_local_collection_type(
        self,
        type_node,
        context: 'TraversalContext',
    ) -> bool:
        """True for ``Wallet[]`` / ``readonly Wallet[]`` local annotations.

        Generic ``Array<Svc>`` locals keep their legacy scalar receiver
        behavior (``const x: Array<Svc> = []; x.go()`` → ``Svc.go``), so
        only array syntax is treated as an element collection here.
        """
        node = type_node
        while node is not None and node.type == 'type_annotation':
            named = [c for c in node.children if c.is_named]
            if len(named) != 1:
                return False
            node = named[0]
        if node is not None and node.type == 'readonly_type':
            named = [c for c in node.children if c.is_named]
            if len(named) != 1:
                return False
            node = named[0]
        return node is not None and node.type == 'array_type'

    def _let_collection_element_type(
        self,
        type_node,
        context: 'TraversalContext',
    ) -> Optional[str]:
        """Element type for an array-syntax annotation, else None."""
        if not self._is_local_collection_type(type_node, context):
            return None
        return self._collection_element_type(type_node, context)

    def _is_collection_type_node(
        self,
        type_node,
        context: 'TraversalContext',
    ) -> bool:
        """True when the annotation is a flat array/collection form.

        Handles ``Wallet[]`` / ``Array<Wallet>`` and nested arrays
        (``Wallet[][]``) so the caller can skip treating those as scalar
        class types (nested arrays get no element type, no guessing).
        """
        node = type_node
        while node is not None and node.type == 'type_annotation':
            named = [c for c in node.children if c.is_named]
            if len(named) != 1:
                return False
            node = named[0]
        if node is None:
            return False
        if node.type == 'readonly_type':
            named = [c for c in node.children if c.is_named]
            if len(named) != 1:
                return False
            node = named[0]
        if node.type == 'array_type':
            return True
        if node.type == 'generic_type':
            base = self._generic_type_base(node, context)
            return base in COLLECTION_GENERIC_TYPES
        return False

    def _collection_element_type(
        self,
        type_node,
        context: 'TraversalContext',
    ) -> Optional[str]:
        """Return the element type of a **flat** collection annotation.

        Covers ``Wallet[]`` / ``readonly Wallet[]`` (``array_type`` with a
        single named ``type_identifier`` child) and ``Array<Wallet>`` /
        ``ReadonlyArray<Wallet>`` (``generic_type`` with exactly one type
        argument that is itself a ``type_identifier``).

        FP guard: nested arrays (``Wallet[][]`` / ``Array<Array<Wallet>>``),
        multi-argument generics (``Map<string, Wallet>``), primitives
        (``any[]`` / ``string[]``) and type parameters (``T[]``) return
        ``None`` — never guessed. Returns the normalized type name or
        ``None``.
        """
        if type_node is None:
            return None
        # Unwrap ``type_annotation`` (``: Wallet[]``) so callers can pass
        # either the annotation node or the inner type node.
        if type_node.type == 'type_annotation':
            named = [c for c in type_node.children if c.is_named]
            if len(named) != 1:
                return None
            type_node = named[0]
        # ``readonly Wallet[]`` wraps the array in a readonly_type node.
        if type_node.type == 'readonly_type':
            named = [c for c in type_node.children if c.is_named]
            if len(named) != 1:
                return None
            type_node = named[0]
        if type_node.type == 'array_type':
            named = [c for c in type_node.children if c.is_named]
            if len(named) != 1 or named[0].type != 'type_identifier':
                return None
            name = context.text(named[0])
            if not name or name in GENERIC_WRAPPER_TYPES:
                return None
            if name in self._current_type_params(context):
                return None
            return self._normalize_type_ref(context, name)
        if type_node.type == 'generic_type':
            base = self._generic_type_base(type_node, context)
            if base not in COLLECTION_GENERIC_TYPES:
                return None
            args_node = None
            for child in type_node.children:
                if child.type == 'type_arguments':
                    args_node = child
                    break
            if args_node is None:
                return None
            named = [c for c in args_node.children if c.is_named]
            # Single type argument only: ``Array<Wallet>``.
            if len(named) != 1 or named[0].type != 'type_identifier':
                return None
            name = context.text(named[0])
            if not name or name in GENERIC_WRAPPER_TYPES:
                return None
            if name in self._current_type_params(context):
                return None
            return self._normalize_type_ref(context, name)
        return None

    def _lookup_local_type(
        self,
        context: 'TraversalContext',
        func_key: Optional[str],
        var_name: str,
    ) -> Optional[str]:
        """Look up a typed local/param, checking func then module scope."""
        if func_key:
            typed = context.local_types.get(func_key, {}).get(var_name)
            if typed:
                return typed
        return context.local_types.get(
            self._module_local_key(context), {}
        ).get(var_name)

    def _lookup_element_local(
        self,
        context: 'TraversalContext',
        func_key: Optional[str],
        var_name: str,
    ) -> Optional[str]:
        """Look up a collection element type for a local/param."""
        if func_key:
            typed = context.element_locals.get(func_key, {}).get(var_name)
            if typed:
                return typed
        return context.element_locals.get(
            self._module_local_key(context), {}
        ).get(var_name)

    def _lookup_field_type(
        self,
        context: 'TraversalContext',
        type_name: Optional[str],
        prop_name: str,
    ) -> Optional[str]:
        """Property type declared on a class, matching module-qualified names.

        ``type_name`` may be ``Wallet`` or ``src/w.Wallet``; the property
        table keys are bare class names, so compare the trailing segment.
        Falls back to reading the imported module's class body for
        cross-file field chains.
        """
        if not type_name:
            return None
        props = context.property_types.get(type_name)
        if props is None and '.' in type_name:
            props = context.property_types.get(type_name.rsplit('.', 1)[-1])
        if props:
            typed = props.get(prop_name)
            if typed:
                return typed
        imported_props, _elements = self._imported_class_fields(
            context, type_name
        )
        if imported_props:
            return imported_props.get(prop_name)
        return None

    def _lookup_field_element_type(
        self,
        context: 'TraversalContext',
        type_name: Optional[str],
        prop_name: str,
    ) -> Optional[str]:
        if not type_name:
            return None
        fields = context.field_element_types.get(type_name)
        if fields is None and '.' in type_name:
            fields = context.field_element_types.get(type_name.rsplit('.', 1)[-1])
        if fields:
            typed = fields.get(prop_name)
            if typed:
                return typed
        _props, elements = self._imported_class_fields(context, type_name)
        if elements:
            return elements.get(prop_name)
        return None

    def _imported_class_fields(
        self,
        context: 'TraversalContext',
        type_name: str,
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Read field / element types of a class from its defining module.

        Only for module-qualified type names (``src/box.Box``) where the
        local file has no ``property_types`` entry. Returns
        ``(scalar_props, element_props)``; unknown modules/yields empty.
        Cached per (path, mtime, size, class).
        """
        if '.' not in type_name:
            return {}, {}
        root = context.project_root
        if not root:
            return {}, {}
        module_base, class_name = type_name.rsplit('.', 1)
        if not class_name:
            return {}, {}
        path = self._resolve_ts_module_file(root, module_base)
        if path is None:
            return {}, {}
        try:
            stat = os.stat(path)
        except OSError:
            return {}, {}
        key = (path, stat.st_mtime_ns, stat.st_size, class_name)
        with _IMPORTED_FIELDS_LOCK:
            cached = _IMPORTED_FIELDS_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            with open(path, "rb") as handle:
                content_bytes = handle.read()
        except OSError:
            return {}, {}
        parser = tree_sitter.Parser(self.ts_language)
        tree = parser.parse(content_bytes)
        # Reuse the traversal context text accessor shape with a tiny shim.
        from types import SimpleNamespace
        shim = SimpleNamespace(
            content_bytes=content_bytes,
            project_root=root,
            import_aliases={},
            imported_targets={},
            imported_namespace_bases={},
            local_decl_names=set(),
            type_param_scopes=[],
            text=lambda node: content_bytes[node.start_byte:node.end_byte].decode(
                "utf-8", errors="replace"
            ),
        )
        props: Dict[str, str] = {}
        elements: Dict[str, str] = {}
        stack = [tree.root_node]
        while stack:
            cur = stack.pop()
            if cur.type == 'class_declaration':
                name_node = None
                for child in cur.children:
                    if child.type == 'type_identifier':
                        name_node = child
                        break
                if name_node is not None and shim.text(name_node) == class_name:
                    self._extract_imported_fields(
                        cur, shim, props, elements
                    )
                    break
            for child in cur.children:
                stack.append(child)
        result = (props, elements)
        with _IMPORTED_FIELDS_LOCK:
            if len(_IMPORTED_FIELDS_CACHE) >= _IMPORTED_FIELDS_CACHE_LIMIT:
                _IMPORTED_FIELDS_CACHE.clear()
            _IMPORTED_FIELDS_CACHE[key] = result
        return result

    @staticmethod
    def _resolve_ts_module_file(root: str, module_base: str) -> Optional[str]:
        base = module_base.replace("\\", "/").lstrip("./")
        candidate_base = os.path.join(root, base.replace("/", os.sep))
        for ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx"):
            path = candidate_base + ext
            if os.path.isfile(path):
                return path
        for ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx"):
            path = os.path.join(candidate_base, "index" + ext)
            if os.path.isfile(path):
                return path
        return None

    def _extract_imported_fields(
        self,
        class_node,
        context,
        props: Dict[str, str],
        elements: Dict[str, str],
    ) -> None:
        """Fill ``props`` / ``elements`` for one imported class node."""
        body = None
        for child in class_node.children:
            if child.type == 'class_body':
                body = child
                break
        if body is None:
            return
        for member in body.children:
            if member.type != 'public_field_definition':
                continue
            prop_name = None
            type_node = None
            value_node = None
            for sub in member.children:
                if sub.type in ('property_identifier', 'private_property_identifier') and prop_name is None:
                    prop_name = self._normalize_private_name(context.text(sub))
                elif sub.type == 'type_annotation' and type_node is None:
                    type_node = sub
                elif sub.type == 'new_expression' and value_node is None:
                    value_node = sub
            if not prop_name:
                continue
            if type_node is not None and self._is_collection_type_node(type_node, context):
                elem = self._collection_element_type(type_node, context)
                if elem and prop_name not in elements:
                    elements[prop_name] = elem.rsplit('.', 1)[-1]
                continue
            type_name = None
            if type_node is not None:
                type_name = self._extract_first_type_identifier(type_node, context)
            if not type_name and value_node is not None:
                ctor = value_node.child_by_field_name('constructor')
                if ctor is not None and ctor.type == 'identifier':
                    type_name = context.text(ctor)
            if type_name and prop_name not in props:
                props[prop_name] = type_name.rsplit('.', 1)[-1]

    def _element_type_of_receiver(
        self,
        object_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str],
    ) -> Optional[str]:
        """Element type of a flat collection receiver expression.

        Handles ``items`` (typed collection local/param), ``this.wallets``
        (declared collection field), ``obj.items`` (property of a typed
        local), and subscript accesses ``items[0]`` (also accepts the
        element type of a property chain receiver). Unknown or nested
        collections return ``None`` — no guessing.
        """
        if object_node is None:
            return None
        object_node = self._unwrap_expression(object_node)
        if object_node is None:
            return None
        if object_node.type == 'identifier':
            name = context.text(object_node)
            return self._lookup_element_local(context, current_function, name)
        if object_node.type == 'member_expression':
            receiver_type = self._member_receiver_type(
                object_node, context, current_class, current_function,
            )
            prop = object_node.child_by_field_name('property')
            if prop is None or not receiver_type:
                return None
            prop_name = self._normalize_private_name(context.text(prop))
            return self._lookup_field_element_type(
                context, receiver_type, prop_name
            )
        if object_node.type == 'subscript_expression':
            obj = object_node.child_by_field_name('object')
            return self._element_type_of_receiver(
                obj, context, current_class, current_function
            )
        if object_node.type == 'call_expression':
            return self._chained_collection_element_type(
                object_node, context, current_class, current_function
            )
        return None

    def _chained_collection_element_type(
        self,
        call_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str],
    ) -> Optional[str]:
        """Element type of a chained collection call.

        ``hs.filter(...).forEach(w => ...)`` keeps the element type through
        ``filter``/``slice``/...; ``hs.map(h => h.wallet)`` maps it through
        the arrow's expression body when the mapped type resolves. Unknown
        chains and non-arrow callbacks return ``None`` (no guessing).
        """
        function_node = call_node.child_by_field_name('function')
        if function_node is None or function_node.type != 'member_expression':
            return None
        prop = function_node.child_by_field_name('property')
        obj = function_node.child_by_field_name('object')
        if prop is None or obj is None:
            return None
        method = self._normalize_private_name(context.text(prop))
        elem = self._element_type_of_receiver(
            obj, context, current_class, current_function
        )
        if not elem:
            return None
        if method in ('filter', 'slice', 'sort', 'reverse', 'concat', 'flat', 'toSorted', 'toReversed'):
            return elem
        if method != 'map':
            return None
        args_node = call_node.child_by_field_name('arguments')
        if args_node is None:
            return None
        for arg in args_node.named_children:
            if arg.type != 'arrow_function':
                continue
            body = arg.child_by_field_name('body')
            if body is None:
                continue
            param = arg.child_by_field_name('parameter')
            param_name = None
            if param is not None and param.type == 'identifier':
                param_name = context.text(param)
            else:
                params = arg.child_by_field_name('parameters')
                if params is not None:
                    for p in params.children:
                        if p.type == 'identifier':
                            param_name = context.text(p)
                            break
                        if p.type in ('required_parameter', 'optional_parameter'):
                            pattern = p.child_by_field_name('pattern')
                            if pattern is not None and pattern.type == 'identifier':
                                param_name = context.text(pattern)
                                break
            if not param_name:
                continue
            local_key = current_function or self._module_local_key(context)
            bucket = context.local_types.setdefault(local_key, {})
            old = bucket.get(param_name)
            bucket[param_name] = elem
            try:
                if body.type == 'call_expression':
                    return self._infer_call_return_type(body, context, current_class)
                qualifier = self._resolve_member_qualifier(
                    body, context, current_class, current_function
                )
                if qualifier and not qualifier.startswith("__chain__:"):
                    return qualifier
                return None
            finally:
                if old is None:
                    bucket.pop(param_name, None)
                else:
                    bucket[param_name] = old
        return None

    def _member_receiver_type(
        self,
        member_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str],
    ) -> Optional[str]:
        """Type name of the object a member expression is accessed on.

        ``this`` -> enclosing class, ``ident`` -> local/param type (with
        import qualification), nested member -> chained field type. Returns
        ``None`` when unknown (no guessing).
        """
        obj = member_node.child_by_field_name('object')
        if obj is None:
            return None
        obj = self._unwrap_expression(obj)
        if obj is None:
            return None
        if obj.type == 'this':
            return current_class
        if obj.type == 'identifier':
            ident_type = self._lookup_local_type(
                context, current_function, context.text(obj)
            )
            if ident_type:
                return ident_type
            # Class-name receiver (``App.shared``) resolves only when it
            # names the enclosing class; otherwise an identifier is a value.
            name = context.text(obj)
            if current_class and name == current_class:
                return current_class
            return None
        if obj.type == 'member_expression':
            owner = self._member_receiver_type(
                obj, context, current_class, current_function
            )
            if not owner:
                return None
            prop = obj.child_by_field_name('property')
            if prop is None:
                return None
            prop_name = self._normalize_private_name(context.text(prop))
            return self._lookup_field_type(context, owner, prop_name)
        return None

    def _bind_collection_callbacks(
        self,
        call_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str],
    ) -> None:
        """Bind arrow callback params from a collection receiver's element type.

        ``items.forEach(w => ...)`` / ``items.map(w => ...)`` where ``items``
        is a flat collection (array local/param or collection field). The
        parameter name is recorded on the arrow node (keyed by its byte
        span) and applied for the arrow body only. Unknown/nested
        collections leave the parameter untyped (no guessing).
        """
        function_node = call_node.child_by_field_name('function')
        if function_node is None or function_node.type != 'member_expression':
            return
        prop = function_node.child_by_field_name('property')
        if prop is None:
            for child in function_node.children:
                if child.type in ('property_identifier', 'identifier'):
                    prop = child
                    break
        if prop is None:
            return
        method = self._normalize_private_name(context.text(prop))
        if method not in ('forEach', 'map'):
            return
        obj = function_node.child_by_field_name('object')
        elem = self._element_type_of_receiver(
            obj, context, current_class, current_function
        )
        if not elem:
            return
        args_node = call_node.child_by_field_name('arguments')
        if args_node is None:
            for child in call_node.children:
                if child.type == 'arguments':
                    args_node = child
                    break
        if args_node is None:
            return
        for arg in args_node.children:
            if arg.type != 'arrow_function':
                continue
            param_name = None
            param = arg.child_by_field_name('parameter')
            if param is not None and param.type == 'identifier':
                param_name = context.text(param)
            else:
                params = arg.child_by_field_name('parameters')
                if params is not None:
                    for p in params.children:
                        if p.type not in ('required_parameter', 'optional_parameter'):
                            continue
                        pattern = p.child_by_field_name('pattern')
                        if pattern is None:
                            for sub in p.children:
                                if sub.type == 'identifier':
                                    pattern = sub
                                    break
                        if pattern is not None and pattern.type == 'identifier':
                            param_name = context.text(pattern)
                            break
            if param_name:
                key = (arg.start_byte, arg.end_byte)
                context.arrow_param_types[key] = {param_name: elem}
            break

    def _bind_for_of_item(
        self,
        for_node,
        context: 'TraversalContext',
        current_class: Optional[str],
        current_function: Optional[str],
    ) -> Optional[Tuple[str, str, Optional[str]]]:
        """Bind ``for (const w of collection)`` to the element type.

        Only iterates flat collections (``of`` operator, not ``in``).
        Returns the saved ``(func_key, name, previous)`` so the caller can
        restore the scope after traversing the loop body.
        """
        operator = for_node.child_by_field_name('operator')
        if operator is None or context.text(operator) != 'of':
            return None
        left = for_node.child_by_field_name('left')
        right = for_node.child_by_field_name('right')
        if left is None or left.type != 'identifier' or right is None:
            return None
        elem = self._element_type_of_receiver(
            right, context, current_class, current_function
        )
        if not elem:
            return None
        var_name = context.text(left)
        func_key = current_function or self._module_local_key(context)
        old = context.local_types.get(func_key, {}).get(var_name)
        context.local_types.setdefault(func_key, {})[var_name] = elem
        return (func_key, var_name, old)

    # Helpers below take ``content_bytes`` (the exact UTF-8 buffer
    # parsed by tree-sitter) rather than the ``str`` form so that
    # non-ASCII characters in the source cannot drift the slice. See
    # ``TraversalContext.text`` for the correctness rationale.

    def _get_function_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract function name from tree-sitter node."""
        for child in node.children:
            if child.type == 'identifier':
                return content_bytes[child.start_byte:child.end_byte].decode(
                    'utf-8', errors='replace',
                )
        return None

    def _get_class_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract class name from tree-sitter node.

        FN guard: tree-sitter-typescript labels class names as
        ``type_identifier`` (not ``identifier`` like plain JS). Missing
        the ``type_identifier`` branch caused every class in NestJS-style
        code to drop out of the index along with all its methods.
        """
        for child in node.children:
            if child.type in ('type_identifier', 'identifier'):
                return content_bytes[child.start_byte:child.end_byte].decode(
                    'utf-8', errors='replace',
                )
        return None

    def _get_interface_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract interface name from tree-sitter node."""
        for child in node.children:
            if child.type == 'type_identifier':
                return content_bytes[child.start_byte:child.end_byte].decode(
                    'utf-8', errors='replace',
                )
        return None

    def _get_method_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Extract method name from tree-sitter node.

        - Includes a leading ``get``/``set`` accessor keyword so getter and
          setter on the same property do not collide (``Box.get value`` /
          ``Box.set value``).
        - Accepts ``#private`` identifiers and strips the leading ``#`` so
          the name stays a valid symbol short_name.
        """
        name = None
        for child in node.children:
            if child.type in ('property_identifier', 'private_property_identifier'):
                name = content_bytes[child.start_byte:child.end_byte].decode(
                    'utf-8', errors='replace',
                )
                break
        if name is None:
            return None
        name = self._normalize_private_name(name)

        accessor = None
        for child in node.children:
            if child.type in ('get', 'set'):
                accessor = child.type
                break
            if child.type == 'property_identifier' or child.type == 'private_property_identifier':
                break
        if accessor and name != 'constructor':
            return f"{accessor} {name}"
        return name

    def _get_ts_function_signature(self, node, content_bytes: bytes) -> str:
        """Extract TypeScript function signature."""
        text = content_bytes[node.start_byte:node.end_byte].decode(
            'utf-8', errors='replace',
        )
        return text.split('\n')[0].strip()


class TraversalContext:
    """Context object to pass state during single-pass traversal.

    ``content`` is the original string (kept for line counting and any
    future str-level needs). ``content_bytes`` is the UTF-8 encoding
    fed to tree-sitter; all ``start_byte``/``end_byte`` offsets returned
    by the parser are offsets into this buffer. Call sites MUST use
    :meth:`text` to extract node text so multi-byte characters do not
    corrupt the slice boundary.
    """

    def __init__(
        self,
        content: str,
        content_bytes: bytes,
        file_path: str,
        symbols: Dict,
        functions: List,
        classes: List,
        imports: List,
        exports: List,
        symbol_lookup: Dict,
        pending_calls: List[Tuple[str, str]],
        pending_call_set: Set[Tuple[str, str]],
        variable_scopes: List[Dict[str, str]],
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
        # Receiver-type resolution tables (see module docstring):
        #   property_types[ClassName] = {prop_name: TypeName}
        #     populated from field declarations and promoted ctor params.
        #   local_types[func_key] = {var_name: TypeName}
        #     populated from ``const x = new T()`` / explicit annotations.
        self.property_types: Dict[str, Dict[str, str]] = {}
        self.local_types: Dict[str, Dict[str, str]] = {}
        # Import alias map: local binding -> original imported name.
        self.import_aliases: Dict[str, str] = {}
        # Local bindings introduced by import statements (named/default
        # bindings and namespace aliases). Used to flag locals initialized
        # from imported factory calls when the return type is not visible.
        self.imported_bindings: Set[str] = set()
        self.imported_namespaces: Set[str] = set()
        # Imported binding name (original for named imports, local for
        # default imports) -> (module_base, symbol_name). Used to emit
        # module-qualified calls so same-named symbols in unrelated
        # modules never receive false caller edges.
        self.imported_targets: Dict[str, Tuple[str, str]] = {}
        # Namespace import local name -> (specifier, module_base).
        self.imported_namespace_specs: Dict[str, str] = {}
        self.imported_namespace_bases: Dict[str, str] = {}
        # Every module base referenced by an import statement.
        self.imported_bases: Set[str] = set()
        # File-local top-level declarations. These shadow imports so a
        # locally declared function/class is never rerouted to an imported
        # module of the same name.
        self.local_decl_names: Set[str] = set()
        # local_types counterpart: variables initialized from an imported
        # call whose return type cannot be resolved in this file.
        self.opaque_call_locals: Dict[str, Set[str]] = {}
        # local_types counterpart: variables bound to an imported factory call
        # whose return annotation is unknown locally; maps var -> callee name
        # so the builder can read the callee's signature return type.
        self.chain_locals: Dict[str, Dict[str, str]] = {}
        # Class -> base class name (for ``super`` resolution).
        self.class_bases: Dict[str, str] = {}
        # func_key -> param_name -> {prop_name: TypeName} for inline object
        # literal parameter annotations (``app: { wallet: Wallet }``).
        self.param_object_props: Dict[str, Dict[str, Dict[str, str]]] = {}
        # Object-literal variables -> {prop_name: TypeName}
        # (``const o = { wallet: new Wallet() }``).
        self.object_literal_props: Dict[str, Dict[str, str]] = {}
        # Class -> field -> element type for flat collection fields
        # (``wallets: Wallet[]`` / ``wallets: Array<Wallet>``). Kept apart
        # from ``property_types`` so ``this.wallets.forEach(...)`` never
        # resolves the collection itself to ``Wallet.forEach``.
        self.field_element_types: Dict[str, Dict[str, str]] = {}
        # func_key -> var_name -> element type for flat collection
        # parameters/locals (``items: Wallet[]`` / ``const xs: Wallet[]``).
        self.element_locals: Dict[str, Dict[str, str]] = {}
        # Arrow node byte-span -> {param_name: element_type} recorded when
        # a ``forEach``/``map`` call binds its callback parameter.
        self.arrow_param_types: Dict[Tuple[int, int], Dict[str, str]] = {}
        # Class/interface -> declared method names (source-order-independent
        # in-class bare call lookup).
        self.class_methods: Dict[str, Set[str]] = {}
        # Function/method name (qualified, with bare fallback) -> declared
        # return type from an explicit annotation. ``None`` marks a name
        # whose bare return type is ambiguous across declarations.
        self.function_return_types: Dict[str, Optional[str]] = {}
        # Generic type-parameter scopes (names in scope that must not emit
        # type-usage edges).
        self.type_param_scopes: List[Dict[str, str]] = []
        # Lazily created module-level pseudo-symbol (``__file_scope__``).
        self.file_scope_symbol_id: Optional[str] = None

    def text(self, node) -> str:
        """Return the text covered by ``node`` as a Python ``str``.

        Slices :attr:`content_bytes` using tree-sitter's byte offsets
        and decodes as UTF-8. Using ``content[start_byte:end_byte]`` on
        the ``str`` form is a correctness bug for any file containing
        non-ASCII characters: tree-sitter indexes bytes, not Unicode
        code points, so the slice drifts by the cumulative multi-byte
        width of every character before ``start_byte``. On files with
        even a single em-dash in a comment this silently mangles symbol
        names, signatures and qualifiers.
        """
        return self.content_bytes[node.start_byte:node.end_byte].decode(
            'utf-8', errors='replace',
        )
