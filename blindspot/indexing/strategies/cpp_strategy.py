"""
C/C++ parsing strategy using tree-sitter.

Extracts classes/structs/enums and their methods, top-level functions,
plus call edges (free calls, ``obj.method(...)``, ``Class::method(...)``
and pointer ``p->method(...)``) so the deep index can populate cross-file
refs. Header files (``.h``/``.hpp``) are parsed with the C++ grammar,
which is a superset of C.
"""

import logging
from typing import Dict, List, Optional, Set, Tuple

import tree_sitter
import tree_sitter_c
import tree_sitter_cpp

from .base_strategy import ParsingStrategy
from ..models import FileInfo, SymbolInfo

logger = logging.getLogger(__name__)

_C_EXTENSIONS = {".c"}
_CPP_EXTENSIONS = {".cpp", ".cc", ".cxx", ".hpp", ".hxx", ".hh", ".h"}

# Keywords/operators that can appear as identifier children in declarations
# or casts but never name a callable symbol.
_KEYWORD_NAMES = frozenset({
    "if", "for", "while", "switch", "return", "sizeof", "alignof",
    "catch", "throw", "new", "delete", "operator", "decltype",
    "static_cast", "dynamic_cast", "reinterpret_cast", "const_cast",
})

# Standard smart-pointer templates whose inner type is the receiver type.
_SMART_POINTER_TYPES = frozenset({"unique_ptr", "shared_ptr", "weak_ptr"})
_SMART_POINTER_FACTORIES = frozenset({"make_unique", "make_shared"})


class CParsingStrategy(ParsingStrategy):
    """C/C++-specific parsing strategy backed by tree-sitter."""

    def __init__(self):
        self.c_language = tree_sitter.Language(tree_sitter_c.language())
        self.cpp_language = tree_sitter.Language(tree_sitter_cpp.language())

    def get_language_name(self) -> str:
        return "cpp"

    def get_supported_extensions(self) -> List[str]:
        return [".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx", ".hh"]

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        imports: List[str] = []

        content_bytes = content.encode("utf-8")
        lower_path = file_path.lower()
        uses_c = any(lower_path.endswith(ext) for ext in _C_EXTENSIONS)
        language = self.c_language if uses_c else self.cpp_language
        file_language = "c" if uses_c else "cpp"
        parser = tree_sitter.Parser(language)

        pending_calls: List[Tuple[str, str]] = []
        pending_call_set: Set[Tuple[str, str]] = set()

        context = _Context(
            content_bytes=content_bytes,
            file_path=file_path,
            symbols=symbols,
            functions=functions,
            classes=classes,
            methods=methods,
            imports=imports,
            pending_calls=pending_calls,
            pending_call_set=pending_call_set,
        )

        try:
            tree = parser.parse(content_bytes)
            self._traverse(tree.root_node, context, class_stack=[], namespace_parts=[])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Error parsing %s file %s: %s", file_language, file_path, exc)

        file_info = FileInfo(
            language=file_language,
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes, "methods": methods},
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
        class_stack: List[str],
        namespace_parts: List[str],
    ) -> None:
        node_type = node.type

        if node_type == "preproc_include":
            self._collect_include(node, ctx)
            return

        if node_type == "namespace_definition":
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            body = node.child_by_field_name("body")
            parts = namespace_parts + ([name] if name else [])
            if body is not None:
                for child in body.children:
                    self._traverse(child, ctx, class_stack, parts)
            return

        if node_type == "template_declaration":
            # Traverse the templated declaration itself, skipping the
            # parameter list so type parameters do not become symbols.
            for child in node.children:
                if child.type != "template_parameter_list":
                    self._traverse(child, ctx, class_stack, namespace_parts)
            return

        if node_type == "reference_declarator":
            # `Foo& ref = ...;` — descend to the inner declarator.
            for child in node.children:
                self._traverse(child, ctx, class_stack, namespace_parts)
            return

        if node_type in ("class_specifier", "struct_specifier", "union_specifier"):
            self._handle_record(node, ctx, class_stack, namespace_parts)
            return

        if node_type == "enum_specifier":
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            if name:
                self._register_symbol(ctx, name, "enum", node.start_point[0] + 1,
                                      node.end_point[0] + 1, node, pool=ctx.classes)
            return

        if node_type == "type_definition":
            # `typedef struct { ... } Point;` / `typedef struct Foo {...} Foo;`
            declarator = node.child_by_field_name("declarator")
            type_name = self._node_text(declarator, ctx.content_bytes)
            if type_name:
                type_name = type_name.split()[-1].lstrip("*")
                self._register_symbol(ctx, type_name, "class", node.start_point[0] + 1,
                                      node.end_point[0] + 1, node, pool=ctx.classes)
                for child in node.children:
                    if child.type in ("struct_specifier", "union_specifier", "enum_specifier"):
                        # Methods inside an unnamed typedef struct still get owner.
                        self._handle_record(child, ctx, class_stack + [type_name], namespace_parts,
                                            already_registered=True)
            return

        if node_type == "function_definition":
            self._handle_function(node, ctx, class_stack, namespace_parts)
            return

        if node_type == "declaration" and not class_stack:
            # Prototype (`int helper(int x);`, `char *name_of(int id);`): index
            # top-level declarations so header-only APIs are visible for
            # cross-file lookup. Pointer/reference declarators wrap the
            # function_declarator, so search descendants.
            for child in node.children:
                if child.type in ("function_declarator", "pointer_declarator",
                                  "reference_declarator"):
                    name = self._declarator_name(child, ctx.content_bytes, qualified=True)
                    if name:
                        full = self._qualify(namespace_parts, name)
                        self._register_symbol(ctx, full, "function", node.start_point[0] + 1,
                                              node.end_point[0] + 1, node, pool=ctx.functions)
            return

        if class_stack and node_type in ("field_declaration", "declaration", "function_definition"):
            # Member prototypes inside a class/struct body (`double rateFor(int);`).
            declared = self._member_declarator_name(node, ctx.content_bytes)
            if declared:
                owner = class_stack[-1]
                full = f"{owner}.{declared}"
                self._register_symbol(ctx, full, "method", node.start_point[0] + 1,
                                      node.end_point[0] + 1, node, pool=ctx.methods)
                body = node.child_by_field_name("body")
                if body is not None:
                    symbol_id = ctx.symbol_id(full)
                    self._collect_calls(body, ctx, symbol_id or full, {}, class_stack, namespace_parts)
                return

        if node_type == "call_expression":
            self._record_call(node, ctx, class_stack, namespace_parts)
            for child in node.children:
                self._traverse(child, ctx, class_stack, namespace_parts)
            return

        for child in node.children:
            self._traverse(child, ctx, class_stack, namespace_parts)

    def _handle_record(
        self,
        node,
        ctx: "_Context",
        class_stack: List[str],
        namespace_parts: List[str],
        already_registered: bool = False,
    ) -> None:
        name_node = node.child_by_field_name("name")
        name = self._node_text(name_node, ctx.content_bytes)
        body = node.child_by_field_name("body")
        if not name:
            # Anonymous struct inside a typedef was handled by the caller.
            if body is not None:
                for child in body.children:
                    if child.type == "function_definition":
                        self._handle_function(child, ctx, class_stack, namespace_parts)
            return

        if not already_registered:
            full = self._qualify(namespace_parts, name)
            if class_stack:
                full = f"{class_stack[-1]}.{name}"
            self._register_symbol(ctx, full, "class", node.start_point[0] + 1,
                                  node.end_point[0] + 1, node, pool=ctx.classes)
        elif class_stack and class_stack[-1] != name:
            # typedef struct { ... } Point; — owner is the typedef name.
            pass

        owner = class_stack[-1] if class_stack and class_stack[-1] != name else (
            self._qualify(namespace_parts, name)
        )
        if body is not None:
            for child in body.children:
                if child.type in ("function_definition", "declaration", "field_declaration"):
                    self._traverse(child, ctx, class_stack + [name], namespace_parts)

    def _handle_function(
        self,
        node,
        ctx: "_Context",
        class_stack: List[str],
        namespace_parts: List[str],
    ) -> None:
        declarator = node.child_by_field_name("declarator")
        name = self._declarator_name(declarator, ctx.content_bytes, qualified=True)
        if not name:
            return
        owner = class_stack[-1] if class_stack else None
        if "::" in name:
            # Out-of-line definition `PricingService::rateFor(...)`: the
            # qualifier names the owning class/namespace, so this is a method
            # (not a free function) even outside the class body.
            qualifier, bare = name.rsplit("::", 1)
            if owner:
                canonical = f"{owner}.{bare}"
            else:
                canonical = self._qualify(namespace_parts, f"{qualifier}.{bare}")
            symbol_name = canonical
            pool = ctx.methods
            symbol_type = "method"
        elif owner:
            symbol_name = f"{owner}.{name}"
            pool = ctx.methods
            symbol_type = "method"
        else:
            symbol_name = self._qualify(namespace_parts, name)
            pool = ctx.functions
            symbol_type = "function"

        symbol_id = self._register_symbol(ctx, symbol_name, symbol_type,
                                          node.start_point[0] + 1,
                                          node.end_point[0] + 1, node, pool=pool)
        body = node.child_by_field_name("body")
        if body is not None:
            var_types = self._collect_cpp_param_types(declarator, ctx, class_stack, namespace_parts)
            self._collect_calls(body, ctx, symbol_id or name, var_types, class_stack, namespace_parts)

    def _collect_cpp_param_types(
        self,
        declarator,
        ctx: "_Context",
        class_stack: List[str],
        namespace_parts: List[str],
    ) -> Dict[str, str]:
        """Map parameter names to their declared type (``Wallet& w`` -> ``w: Wallet``).

        Closes the gap where a branch without an explicit type annotation
        (``void run(Wallet& w) { w.pay(); }``) would emit a bare method name
        that suffix-matches unrelated classes.
        """
        var_types: Dict[str, str] = {}
        if declarator is None:
            return var_types
        params_node = None
        if declarator.type == "function_declarator":
            params_node = declarator.child_by_field_name("parameters")
        elif declarator.type in ("pointer_declarator", "reference_declarator"):
            inner = declarator.child_by_field_name("declarator")
            while inner is not None:
                if inner.type == "function_declarator":
                    params_node = inner.child_by_field_name("parameters")
                    break
                inner = inner.child_by_field_name("declarator")
        if params_node is None:
            return var_types
        for param in params_node.children:
            if param.type != "parameter_declaration":
                continue
            type_node = param.child_by_field_name("type")
            decl_node = param.child_by_field_name("declarator")
            type_name = self._node_text(type_node, ctx.content_bytes)
            var_name = self._declarator_name(decl_node, ctx.content_bytes, qualified=False)
            if not type_name or not var_name:
                continue
            type_name = type_name.strip()
            if "::" in type_name:
                type_name = type_name.replace("::", ".")
            else:
                type_name = type_name.split()[-1].lstrip("*&")
            type_name = self._strip_smart_pointer(type_name)
            type_name = self._strip_template_args(type_name)
            if type_name and type_name not in ("void", "int", "long", "char", "double", "float", "bool"):
                var_types[var_name] = type_name
        return var_types

    # ── Call collection ───────────────────────────────────────────

    def _collect_calls(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        class_stack: List[str],
        namespace_parts: List[str],
    ) -> None:
        node_type = node.type
        if node_type == "declaration":
            # `PricingService p;` / `auto* p = new PricingService();`
            names = [
                c for c in node.children
                if c.type in ("type_identifier", "primitive_type", "qualified_identifier",
                              "template_type")
            ]
            type_name = self._node_text(names[-1], ctx.content_bytes) if names else None
            if type_name:
                # `app::Money m;` -> qualifier `app.Money` matches the symbol
                # shape (`app.Money.charge`) registered by the namespace walk.
                type_name = type_name.strip()
                if "::" in type_name:
                    type_name = type_name.replace("::", ".")
                else:
                    type_name = type_name.split()[-1].lstrip("*&")
                type_name = self._strip_smart_pointer(type_name)
                type_name = self._strip_template_args(type_name)
            declarator = node.child_by_field_name("declarator")
            var_name = self._declarator_name(declarator, ctx.content_bytes, qualified=False)
            if not type_name or type_name == "auto":
                # `auto* m = new app::Money();` / `auto m = app::Money();`
                inferred = self._infer_cpp_initializer_type(declarator, ctx.content_bytes)
                if not inferred:
                    # `auto x = makeMoney();` — return type lives in another
                    # file; hand the callee name to the builder.
                    callee = self._infer_cpp_initializer_callee(declarator, ctx.content_bytes)
                    if callee:
                        inferred = f"__chain__:{callee}|"
                if inferred:
                    type_name = inferred
            if type_name and var_name:
                var_types[var_name] = type_name
            for child in node.children:
                self._collect_calls(child, ctx, caller, var_types, class_stack, namespace_parts)
            return

        if node_type == "parameter_declaration":
            type_node = node.child_by_field_name("type")
            declarator = node.child_by_field_name("declarator")
            type_name = self._node_text(type_node, ctx.content_bytes)
            var_name = self._declarator_name(declarator, ctx.content_bytes, qualified=False)
            if type_name and var_name:
                type_name = type_name.strip()
                if "::" in type_name:
                    type_name = type_name.replace("::", ".")
                else:
                    type_name = type_name.split()[-1].lstrip("*&")
                type_name = self._strip_smart_pointer(type_name)
                type_name = self._strip_template_args(type_name)
                var_types[var_name] = type_name
            return

        if node_type == "field_expression":
            # `p.rateFor(...)` is handled on the call_expression; nothing to
            # record from a bare field access.
            return

        if node_type == "call_expression":
            self._emit_call(node, ctx, caller, var_types, class_stack, namespace_parts)
            for child in node.children:
                self._collect_calls(child, ctx, caller, var_types, class_stack, namespace_parts)
            return

        for child in node.children:
            self._collect_calls(child, ctx, caller, var_types, class_stack, namespace_parts)

    def _infer_cpp_initializer_type(
        self,
        node,
        content_bytes: bytes,
    ) -> Optional[str]:
        """Infer the declared type from `auto` initializer expressions.

        Handles ``auto* m = new app::Money();`` and ``auto m = app::Money();``
        (constructor call / braced init). Returns a dotted qualifier for
        namespace-qualified types (``app.Money``) and ``None`` when unsure.
        """
        if node is None:
            return None
        node_type = node.type
        if node_type == "init_declarator":
            value = node.child_by_field_name("value")
            if value is not None:
                return self._infer_cpp_initializer_type(value, content_bytes)
            for child in node.children:
                if child.type in ("pointer_declarator", "reference_declarator"):
                    return self._infer_cpp_initializer_type(child, content_bytes)
            return None
        if node_type in ("pointer_declarator", "reference_declarator"):
            inner = node.child_by_field_name("declarator")
            if inner is not None:
                return self._infer_cpp_initializer_type(inner, content_bytes)
            return None
        if node_type == "new_expression":
            type_node = node.child_by_field_name("type")
            return self._cpp_type_text(type_node, content_bytes)
        if node_type == "call_expression":
            func = node.child_by_field_name("function")
            if func is not None:
                template_type = self._template_call_type(func, content_bytes)
                if template_type:
                    return template_type
            if func is not None and func.type in ("type_identifier", "qualified_identifier"):
                return self._cpp_type_text(func, content_bytes)
        if node_type in ("compound_literal_expression", "argument_list"):
            type_node = node.child_by_field_name("type")
            return self._cpp_type_text(type_node, content_bytes)
        return None

    def _infer_cpp_initializer_callee(
        self,
        node,
        content_bytes: bytes,
    ) -> Optional[str]:
        """Callee name of ``auto x = makeMoney();`` for return-type chaining."""
        if node is None:
            return None
        if node.type == "init_declarator":
            value = node.child_by_field_name("value")
            if value is not None:
                return self._infer_cpp_initializer_callee(value, content_bytes)
            return None
        if node.type in ("pointer_declarator", "reference_declarator"):
            inner = node.child_by_field_name("declarator")
            return self._infer_cpp_initializer_callee(inner, content_bytes) if inner is not None else None
        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func is not None and func.type == "identifier":
                raw = (self._node_text(func, content_bytes) or "").strip()
                if raw and raw[:1].islower():
                    return raw
        return None

    @staticmethod
    def _template_function_node(node):
        """Return the ``template_function`` node for a call's function child."""
        if node is None:
            return None
        if node.type == "template_function":
            return node
        if node.type == "qualified_identifier":
            name_node = node.child_by_field_name("name")
            if name_node is not None and name_node.type == "template_function":
                return name_node
        return None

    def _template_call_type(self, func, content_bytes: bytes) -> Optional[str]:
        """Inner type for ``[std::]make_unique<T>()`` / ``make_shared<T>()``
        and ``[std::]unique_ptr<T>(...)`` style calls."""
        template_node = self._template_function_node(func)
        if template_node is None:
            return None
        name_node = template_node.child_by_field_name("name")
        bare = self._node_text(name_node, content_bytes) if name_node is not None else None
        if bare not in _SMART_POINTER_FACTORIES and bare not in _SMART_POINTER_TYPES:
            return None
        template_args = template_node.child_by_field_name("arguments")
        if template_args is None:
            return None
        for arg in template_args.children:
            if not arg.is_named:
                continue
            return self._cpp_type_text(arg, content_bytes)
        return None

    @staticmethod
    def _strip_template_args(type_name: Optional[str]) -> Optional[str]:
        """Reduce ``Box<int>`` / ``app::Box<Wallet>`` to its base name.

        Used for receiver typing: a templated class's methods live on the
        base class symbol (``Box.pay``). Nested/multi-arg templates still
        reduce to the base name; smart pointers are handled separately by
        ``_strip_smart_pointer``.
        """
        if not type_name:
            return None
        name = type_name.strip()
        open_idx = name.find("<")
        if open_idx < 0:
            return name
        base = name[:open_idx].strip()
        return base or None

    @staticmethod
    def _strip_smart_pointer(type_name: Optional[str]) -> Optional[str]:
        """Reduce ``[std.]unique_ptr<T>`` / ``shared_ptr<T>`` / ``weak_ptr<T>``
        to ``T``. Non-smart-pointer templates are left unchanged; ambiguous
        smart-pointer arguments (nested templates, multiple arguments) return
        ``None`` so no receiver type is guessed.
        """
        if not type_name:
            return None
        name = type_name.strip()
        open_idx = name.find("<")
        if open_idx < 0:
            return name
        base = name[:open_idx].strip().rsplit(".", 1)[-1].strip()
        if base not in _SMART_POINTER_TYPES:
            return name
        if not name.endswith(">"):
            return None
        inner = name[open_idx + 1:-1].strip()
        if not inner or "<" in inner or "," in inner:
            return None
        inner = inner.strip("*&").strip()
        return inner or None

    def _cpp_type_text(self, node, content_bytes: bytes) -> Optional[str]:
        if node is None:
            return None
        raw = (self._node_text(node, content_bytes) or "").strip()
        if not raw:
            return None
        raw = raw.replace("::", ".").lstrip("*&")
        raw = raw.split()[-1].lstrip("*&") if " " in raw else raw
        if not raw or raw in ("auto", "int", "long", "char", "double", "float", "bool", "void"):
            return None
        return raw if raw.replace(".", "").replace("_", "").isalnum() else None

    def _cpp_receiver_type(
        self,
        node,
        ctx: "_Context",
        var_types: Dict[str, str],
    ) -> Optional[str]:
        """Resolve the static type of a call receiver expression.

        Covers smart-pointer dereference (``(*w).pay()``), ``w.get()->pay()``
        and a plain ``w->pay()`` (which also has a field_expression argument
        for ``->``). Unknown forms return ``None`` so the caller keeps its
        bare-name fallback.
        """
        if node is None:
            return None
        node_type = node.type
        if node_type == "parenthesized_expression":
            for child in node.children:
                if child.is_named:
                    return self._cpp_receiver_type(child, ctx, var_types)
            return None
        if node_type == "pointer_expression":
            for child in node.children:
                if child.is_named:
                    raw = self._node_text(child, ctx.content_bytes)
                    inferred = var_types.get(raw) if raw else None
                    if inferred:
                        return inferred
                    return None
            return None
        if node_type == "call_expression":
            # ``w.get()->pay()``: get() on a smart pointer yields the pointee.
            func = node.child_by_field_name("function")
            if func is not None and func.type == "field_expression":
                method_node = func.child_by_field_name("field")
                arg_node = func.child_by_field_name("argument")
                method = (
                    self._node_text(method_node, ctx.content_bytes)
                    if method_node is not None else None
                )
                if method == "get" and arg_node is not None:
                    raw = self._node_text(arg_node, ctx.content_bytes)
                    inferred = var_types.get(raw) if raw else None
                    if inferred and inferred.startswith("__chain__:"):
                        return None
                    return inferred
            return None
        raw = self._node_text(node, ctx.content_bytes)
        if raw and raw in var_types:
            return var_types[raw]
        return None

    def _emit_call(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        class_stack: List[str],
        namespace_parts: List[str],
    ) -> None:
        func = node.child_by_field_name("function")
        if func is None:
            return
        called: Optional[str] = None
        owner = class_stack[-1] if class_stack else None

        if func.type == "identifier":
            name = self._node_text(func, ctx.content_bytes)
            if name and name not in _KEYWORD_NAMES:
                # In-class call resolves to the enclosing class first.
                called = f"{owner}.{name}" if owner else name
        elif func.type in ("field_expression", "field_identifier"):
            field = func.child_by_field_name("field")
            argument = func.child_by_field_name("argument")
            method = self._node_text(field, ctx.content_bytes) if field is not None else None
            if method:
                receiver_text = self._node_text(argument, ctx.content_bytes) if argument is not None else ""
                if receiver_text in ("this",):
                    called = f"{owner}.{method}" if owner else method
                else:
                    inferred = self._cpp_receiver_type(argument, ctx, var_types)
                    if inferred:
                        if inferred.startswith("__chain__:"):
                            called = f"{inferred}{method}"
                        else:
                            called = f"{inferred}.{method}"
                    else:
                        # Unknown receiver: keep the bare method name so
                        # suffix matching can find it, as other strategies do.
                        called = method
        elif func.type == "qualified_identifier":
            scope = func.child_by_field_name("scope")
            name_node = func.child_by_field_name("name")
            if name_node is not None and name_node.type == "template_function":
                bare_node = name_node.child_by_field_name("name")
                bare = self._node_text(bare_node, ctx.content_bytes) if bare_node is not None else None
                if bare in _SMART_POINTER_FACTORIES or bare in _SMART_POINTER_TYPES:
                    return
            scope_text = self._node_text(scope, ctx.content_bytes) if scope is not None else None
            name = self._node_text(name_node, ctx.content_bytes) if name_node is not None else None
            if scope_text and name:
                called = f"{scope_text}.{name}"
        elif func.type == "template_function":
            name_node = func.child_by_field_name("name")
            name = self._node_text(name_node, ctx.content_bytes) if name_node is not None else None
            if name in _SMART_POINTER_FACTORIES or name in _SMART_POINTER_TYPES:
                return
            if name:
                called = f"{owner}.{name}" if owner else name

        if not called:
            return
        # A self-call `rateFor(...)` to a member would otherwise record the
        # class-qualified name; SQLite resolves against the same file fine.
        key = (caller, called)
        if key not in ctx.pending_call_set:
            ctx.pending_call_set.add(key)
            ctx.pending_calls.append(key)

    def _record_call(
        self,
        node,
        ctx: "_Context",
        class_stack: List[str],
        namespace_parts: List[str],
    ) -> None:
        # Top-level call (outside any function) is still attributed via the
        # file-level pending caller only when a function context exists; no
        # caller here means skip to avoid `file:line` phantom edges.
        return

    # ── Helpers ───────────────────────────────────────────────────

    def _member_declarator_name(self, node, content_bytes: bytes) -> Optional[str]:
        """Return the method name when ``node`` declares a member function."""
        for child in node.children:
            if child.type == "function_declarator":
                return self._declarator_name(child, content_bytes, qualified=True)
        return None

    def _collect_include(self, node, ctx: "_Context") -> None:
        for child in node.children:
            if child.type == "string_literal":
                raw = ctx.text(child).strip().strip('"')
                if raw:
                    ctx.imports.append(raw)
                return
            if child.type == "system_lib_string":
                raw = ctx.text(child).strip("<>")
                if raw:
                    ctx.imports.append(raw)
                return

    def _declarator_name(
        self,
        node,
        content_bytes: bytes,
        qualified: bool = False,
    ) -> Optional[str]:
        """Return the innermost function/variable name under a declarator."""
        if node is None:
            return None
        if node.type == "identifier":
            return self._node_text(node, content_bytes)
        if node.type == "field_identifier":
            return self._node_text(node, content_bytes)
        if node.type == "qualified_identifier":
            return self._node_text(node, content_bytes)
        for child in node.children:
            if child.type in ("pointer_declarator", "reference_declarator",
                              "array_declarator", "parenthesized_declarator",
                              "init_declarator"):
                found = self._declarator_name(child, content_bytes, qualified)
                if found:
                    return found
            if child.type == "function_declarator":
                found = self._declarator_name(child, content_bytes, qualified)
                if found:
                    return found
            if child.type in ("identifier", "field_identifier", "qualified_identifier"):
                return self._node_text(child, content_bytes)
        return None

    def _register_symbol(
        self,
        ctx: "_Context",
        name: str,
        symbol_type: str,
        start_line: int,
        end_line: int,
        node,
        pool: List[str],
    ) -> Optional[str]:
        if not name:
            return None
        symbol_id = ctx.symbol_id(name)
        if symbol_id in ctx.symbols:
            return symbol_id
        ctx.symbols[symbol_id] = SymbolInfo(
            type=symbol_type,
            file=ctx.file_path,
            line=start_line,
            end_line=end_line,
            signature=self._first_line(node, ctx.content_bytes),
        )
        if name not in pool:
            pool.append(name)
        return symbol_id

    def _qualify(self, parts: List[str], name: str) -> str:
        if not parts:
            return name
        return ".".join(parts + [name])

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
        methods: List[str],
        imports: List[str],
        pending_calls: List[Tuple[str, str]],
        pending_call_set: Set[Tuple[str, str]],
    ) -> None:
        self.content_bytes = content_bytes
        self.file_path = file_path
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.methods = methods
        self.imports = imports
        self.pending_calls = pending_calls
        self.pending_call_set = pending_call_set

    def text(self, node) -> str:
        return self.content_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def symbol_id(self, name: str) -> str:
        normalized = self.file_path.replace("\\", "/").lstrip("/")
        if normalized.startswith("./"):
            normalized = normalized[2:]
        return f"{normalized}::{name}"
