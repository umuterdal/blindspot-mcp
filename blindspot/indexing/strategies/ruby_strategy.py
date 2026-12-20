"""
Ruby parsing strategy using tree-sitter.

Extracts classes, modules, methods and singleton methods, plus call edges
(including receiver-qualified calls such as ``svc.rate_for(x)`` and
``PricingService.new``) so the deep index can populate cross-file refs.
"""

import logging
from typing import Dict, List, Optional, Set, Tuple

import tree_sitter
from tree_sitter_ruby import language

from .base_strategy import ParsingStrategy
from ..models import FileInfo, SymbolInfo

logger = logging.getLogger(__name__)

# Synthetic module-level caller for top-level Ruby calls (mirrors the
# PHP/JS/TS strategies) so script-level calls resolve through refs.
FILE_SCOPE_NAME = "__file_scope__"

# Enumerable/array iteration methods whose block parameter receives the
# element type of a typed literal array (`[Wallet.new].each { |w| w.pay }`)
# or a constant receiver's element type (`ws: Wallet[]`).
_RUBY_ARRAY_BLOCK_METHODS = frozenset({
    "each", "each_with_index", "each_with_object", "map", "collect",
    "select", "reject", "find", "detect", "any?", "all?", "none?",
    "filter_map", "flat_map", "sort_by", "min_by", "max_by", "group_by",
    "partition", "each_slice", "each_cons", "reduce", "inject",
})

# Object methods whose block parameter receives the receiver itself
# (`Wallet.new.tap { |w| w.pay }`).
_RUBY_SELF_YIELD_BLOCK_METHODS = frozenset({
    "tap", "then", "yield_self", "itself",
})

# Ruby keywords and common kernel methods that must never be treated as a
# receiver-less method call when they appear as a bare identifier.
_CALL_KEYWORDS = frozenset({
    "if", "unless", "return", "true", "false", "nil", "self", "super",
    "yield", "then", "else", "end", "do", "while", "until", "case", "when",
    "begin", "rescue", "ensure", "raise", "require", "require_relative",
    "include", "extend", "prepend", "attr_reader", "attr_writer",
    "attr_accessor", "private", "protected", "public", "module_function",
    "puts", "print", "p", "lambda", "proc", "block_given?",
    "and", "or", "not", "elsif", "for", "in", "def", "class", "module",
    "next", "break", "redo", "retry", "alias", "undef", "defined?",
})


class RubyParsingStrategy(ParsingStrategy):
    """Ruby-specific parsing strategy backed by tree-sitter."""

    def __init__(self):
        self.ruby_language = tree_sitter.Language(language())

    def get_language_name(self) -> str:
        return "ruby"

    def get_supported_extensions(self) -> List[str]:
        return [".rb", ".rake"]

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        imports: List[str] = []

        content_bytes = content.encode("utf-8")
        parser = tree_sitter.Parser(self.ruby_language)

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
            self._precollect_class_relations(tree.root_node, context, class_stack=[])
            self._traverse(tree.root_node, context, class_stack=[])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Error parsing Ruby file %s: %s", file_path, exc)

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

    def _precollect_class_relations(
        self,
        node,
        ctx: "_Context",
        class_stack: List[str],
    ) -> None:
        """Record superclasses and ``include``/``extend``/``prepend``
        mixins before method bodies are walked.

        Mixin calls may appear after the methods they affect, so a
        lightweight pre-pass keeps bare-call resolution deterministic.
        """
        node_type = node.type
        if node_type in ("class", "module"):
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            parent = None
            superclass_node = node.child_by_field_name("superclass")
            if superclass_node is not None:
                parent = self._node_text(superclass_node, ctx.content_bytes)
                if parent:
                    parent = parent.lstrip("<").strip()
            next_stack = class_stack + ([name] if name else [])
            if parent and name:
                ctx.class_superclass[".".join(next_stack)] = parent.replace("::", ".")
            body = node.child_by_field_name("body")
            if body is not None:
                self._precollect_class_relations(body, ctx, next_stack)
            return
        if node_type == "call" and class_stack:
            method = self._node_text(node.child_by_field_name("method"), ctx.content_bytes)
            owner = ".".join(class_stack)
            if method in ("include", "extend", "prepend"):
                argument = node.child_by_field_name("arguments")
                if argument is not None:
                    for mixin in self._extract_mixin_names(argument, ctx):
                        ctx.class_mixins.setdefault(owner, []).append(mixin)
            elif method in ("attr_reader", "attr_accessor"):
                argument = node.child_by_field_name("arguments")
                if argument is not None:
                    for attr in self._extract_attr_names(argument, ctx):
                        ctx.class_attr_readers.setdefault(owner, set()).add(attr)
        if node_type in ("assignment", "operator_assignment") and class_stack:
            # `@wallet = Wallet.new` (or `@wallet ||= Wallet.new`) in
            # `initialize` (or any method) types the instance variable for
            # the whole class.
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if node_type == "operator_assignment":
                op = node.child_by_field_name("operator")
                if op is None or ctx.text(op).strip() != "||=":
                    right = None
            if left is not None and left.type == "instance_variable" and right is not None:
                target_name = self._node_text(left, ctx.content_bytes)
                inferred = self._infer_receiver_type(right, ctx)
                if target_name and inferred:
                    owner = ".".join(class_stack)
                    ctx.class_ivar_types.setdefault(owner, {}).setdefault(
                        target_name, inferred
                    )
        if node_type in ("singleton_method", "method") and class_stack:
            # `def self.build; Wallet.new; end` — record the class-method
            # return type so `Wallet.build.pay` resolves to `Wallet.pay`.
            # Instance methods (`def get; Wallet.new; end`) are recorded too
            # so `h.get.pay` resolves through the same table.
            owner = ".".join(class_stack)
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            body = node.child_by_field_name("body")
            if name and body is not None:
                returned = self._class_method_return_type(body, owner, ctx, class_stack)
                if returned:
                    if node_type == "singleton_method":
                        bucket = ctx.class_method_returns.setdefault(owner, {})
                        existing = bucket.get(name)
                        if existing is None:
                            bucket[name] = returned
                        elif existing != returned:
                            bucket.pop(name, None)
                            ctx.ambiguous_instance_method_returns.add((owner, name))
                    else:
                        key = (owner, name)
                        if key not in ctx.ambiguous_instance_method_returns:
                            existing = ctx.instance_method_returns.get(key)
                            if existing is None:
                                ctx.instance_method_returns[key] = returned
                            elif existing != returned:
                                ctx.instance_method_returns.pop(key, None)
                                ctx.ambiguous_instance_method_returns.add(key)
        for child in node.children:
            self._precollect_class_relations(child, ctx, class_stack)

    def _extract_mixin_names(self, node, ctx: "_Context") -> List[str]:
        """Extract constant names (``Helpers`` / ``Billing::Helpers``) from
        a mixin argument list."""
        names: List[str] = []

        def walk(cur) -> None:
            if cur.type in ("constant", "scope_resolution"):
                text = ctx.text(cur).strip().lstrip(":")
                if text:
                    names.append(text.replace("::", "."))
                return
            for child in cur.children:
                walk(child)

        walk(node)
        return names

    def _traverse(self, node, ctx: "_Context", class_stack: List[str]) -> None:
        node_type = node.type

        if node_type in ("class", "module"):
            name = self._node_text(node.child_by_field_name("name"), ctx.content_bytes)
            if name:
                symbol_id = ctx.symbol_id(name)
                if symbol_id not in ctx.symbols:
                    ctx.symbols[symbol_id] = SymbolInfo(
                        type="class",
                        file=ctx.file_path,
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        signature=self._first_line(node, ctx.content_bytes),
                    )
                    ctx.classes.append(name)
                    ctx.symbol_lookup[name] = symbol_id
            superclass_node = node.child_by_field_name("superclass")
            parent = None
            if superclass_node is not None:
                parent = self._node_text(superclass_node, ctx.content_bytes)
                if parent:
                    parent = parent.lstrip("<").strip()
                    if parent:
                        ctx.imports.append(parent)
            next_stack = class_stack + ([name] if name else [])
            if parent and next_stack:
                ctx.class_superclass[".".join(next_stack)] = parent.replace("::", ".")
            body = node.child_by_field_name("body")
            if body is not None:
                self._traverse(body, ctx, next_stack)
            return

        if node_type in ("method", "singleton_method"):
            owner = ".".join(class_stack) if class_stack else None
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

                body = node.child_by_field_name("body")
                if body is not None:
                    locals_set = self._collect_local_names(node, ctx)
                    param_types = self._collect_parameter_types(node, ctx)
                    self._collect_calls(
                        body,
                        ctx,
                        caller=symbol_id,
                        var_types=param_types,
                        owner=owner,
                        method_name=name,
                        locals_set=locals_set,
                    )
                return

        if node_type == "assignment" and not class_stack:
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            caller = self._ensure_file_scope_symbol(ctx)
            if left is not None and left.type == "identifier" and right is not None:
                target_name = self._node_text(left, ctx.content_bytes)
                inferred = self._infer_receiver_type(
                    right, ctx, ctx.toplevel_var_types, None
                )
                if target_name and inferred:
                    ctx.toplevel_var_types[target_name] = inferred
            if (
                left is not None
                and left.type == "call"
                and left.child_by_field_name("receiver") is not None
            ):
                # ``u.name = x`` is a setter call on ``name=``.
                self._record_call(
                    left,
                    ctx,
                    caller,
                    ctx.toplevel_var_types,
                    owner=None,
                    method_name=None,
                    method_suffix="=",
                )
            for child in node.children:
                if child is left:
                    continue
                self._traverse(child, ctx, class_stack)
            return

        if node_type == "call":
            # Calls at file/class body level (e.g. require, include, attr_accessor)
            method = self._node_text(node.child_by_field_name("method"), ctx.content_bytes)
            if method in ("require", "require_relative", "load"):
                argument = node.child_by_field_name("arguments")
                if argument is not None:
                    raw = ctx.text(argument).strip()
                    for quote in ("'", '"'):
                        raw = raw.strip(quote)
                    path = raw.strip("()")
                    if path:
                        ctx.imports.append(path)
            elif method in ("attr_accessor", "attr_reader", "attr_writer") and class_stack:
                self._register_attr_accessors(node, ctx, class_stack, method)
            elif not class_stack:
                # Top-level call (script entry point, e.g. ``Pricing.charge(1)``):
                # attribute it to a synthetic file-scope caller so cross-file
                # refs land in the index.
                caller = self._ensure_file_scope_symbol(ctx)
                self._record_call(
                    node, ctx, caller, ctx.toplevel_var_types, owner=None, method_name=None
                )

        for child in node.children:
            self._traverse(child, ctx, class_stack)

    # ── Attribute accessors ───────────────────────────────────────

    def _register_attr_accessors(
        self,
        node,
        ctx: "_Context",
        class_stack: List[str],
        method: str,
    ) -> None:
        """Materialize ``attr_accessor``/``attr_reader``/``attr_writer`` as
        method symbols (``User.name``, ``User.name=``) so receiver calls
        resolve to the declaring class."""
        owner = ".".join(class_stack)
        argument = node.child_by_field_name("arguments")
        if not owner or argument is None:
            return
        for name in self._extract_attr_names(argument, ctx):
            suffixes = []
            if method in ("attr_accessor", "attr_reader"):
                suffixes.append("")
            if method in ("attr_accessor", "attr_writer"):
                suffixes.append("=")
            for suffix in suffixes:
                full_name = f"{owner}.{name}{suffix}"
                symbol_id = ctx.symbol_id(full_name)
                if symbol_id in ctx.symbols:
                    continue
                ctx.symbols[symbol_id] = SymbolInfo(
                    type="method",
                    file=ctx.file_path,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    signature=self._first_line(node, ctx.content_bytes),
                )
                ctx.functions.append(full_name)
                ctx.symbol_lookup[full_name] = symbol_id

    def _extract_attr_names(self, node, ctx: "_Context") -> List[str]:
        names: List[str] = []
        if node.type in ("simple_symbol", "string", "string_content"):
            raw = ctx.text(node).strip().lstrip(":").strip("'\"")
            if raw and raw.replace("_", "").isalnum():
                names.append(raw)
            return names
        for child in node.children:
            names.extend(self._extract_attr_names(child, ctx))
        return names

    # ── Call collection ───────────────────────────────────────────

    def _ensure_file_scope_symbol(self, ctx: "_Context") -> str:
        """Lazily create a file-scope pseudo-symbol for top-level calls."""
        if ctx.file_scope_symbol_id is not None:
            return ctx.file_scope_symbol_id
        symbol_id = ctx.symbol_id(FILE_SCOPE_NAME)
        ctx.symbols[symbol_id] = SymbolInfo(
            type="module",
            file=ctx.file_path,
            line=1,
            end_line=1,
            signature=f"<file scope {ctx.file_path}>",
        )
        ctx.symbol_lookup[FILE_SCOPE_NAME] = symbol_id
        ctx.file_scope_symbol_id = symbol_id
        return symbol_id

    def _collect_local_names(
        self,
        method_node,
        ctx: "_Context",
    ) -> Set[str]:
        """Collect parameter, block-parameter and assigned-variable names.

        Ruby treats any name assigned anywhere in a method (or declared as
        a parameter) as a local variable for the whole scope; such bare
        identifiers must not be recorded as zero-argument calls.
        """
        names: Set[str] = set()

        def add_identifier(node) -> None:
            if node is not None and node.type == "identifier":
                text = self._node_text(node, ctx.content_bytes)
                if text:
                    names.add(text)

        def collect_target(target) -> None:
            if target is None:
                return
            if target.type == "identifier":
                add_identifier(target)
                return
            if target.type == "left_assignment_list":
                for child in target.children:
                    collect_target(child)

        def collect_parameters(params) -> None:
            for child in params.children:
                if child.type == "identifier":
                    add_identifier(child)
                elif child.type.endswith("_parameter"):
                    name_node = child.child_by_field_name("name")
                    if name_node is not None:
                        add_identifier(name_node)
                    else:
                        for grandchild in child.children:
                            if grandchild.type == "identifier":
                                add_identifier(grandchild)

        def walk(node) -> None:
            node_type = node.type
            if node_type in ("method_parameters", "block_parameters"):
                collect_parameters(node)
                return
            if node_type == "assignment":
                collect_target(node.child_by_field_name("left"))
            elif node_type == "operator_assignment":
                collect_target(node.child_by_field_name("left"))
            elif node_type == "rescue":
                for child in node.children:
                    if child.type == "exception_variable":
                        for grandchild in child.children:
                            if grandchild.type == "identifier":
                                add_identifier(grandchild)
            for child in node.children:
                walk(child)

        walk(method_node)
        return names

    def _collect_parameter_types(
        self,
        method_node,
        ctx: "_Context",
    ) -> Dict[str, str]:
        """Infer parameter types from constant constructor defaults.

        Ruby has no type annotations, but ``def go(w = Wallet.new)`` or a
        keyword default ``def go(w: Wallet.new)`` constrains ``w`` to that
        concrete type across the method body. Non-constant defaults are
        ignored (no guessing).
        """
        types: Dict[str, str] = {}

        def record(param) -> None:
            if param is None:
                return
            name_node = param.child_by_field_name("name")
            value_node = param.child_by_field_name("value")
            if name_node is None or name_node.type != "identifier" or value_node is None:
                return
            name = self._node_text(name_node, ctx.content_bytes)
            inferred = self._infer_receiver_type(value_node, ctx)
            if name and inferred:
                types.setdefault(name, inferred)

        def walk(node) -> None:
            if node.type in ("optional_parameter", "keyword_parameter"):
                record(node)
                return
            for child in node.children:
                walk(child)

        walk(method_node)
        return types

    def _collect_calls(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        method_name: Optional[str] = None,
        locals_set: Optional[Set[str]] = None,
    ) -> None:
        """Walk a method body, recording resolved call targets.

        Receiver types are tracked conservatively: ``svc = PricingService.new``
        types ``svc`` as ``PricingService`` so ``svc.rate_for(x)`` resolves to
        ``PricingService.rate_for``; a bare ``helper(x)`` resolves to ``helper``
        and a constant receiver ``PricingService.new`` to ``PricingService.new``.
        A bare identifier that is not a keyword and not a local/parameter is
        a zero-argument call: ``charge`` resolves like a bare call.
        """
        node_type = node.type
        if locals_set is None:
            locals_set = set()

        if node_type == "assignment":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None:
                target_name = self._node_text(left, ctx.content_bytes)
                inferred = self._infer_receiver_type(right, ctx, var_types, owner)
                if target_name and inferred:
                    var_types[target_name] = inferred
                if (
                    target_name
                    and right.type == "array"
                    and inferred
                ):
                    ctx.array_var_types[target_name] = inferred
                if (
                    target_name
                    and right.type == "hash"
                    and inferred
                ):
                    ctx.hash_var_types[target_name] = inferred
            if left is not None and left.type == "call" and left.child_by_field_name("receiver") is not None:
                # ``u.name = x`` is a setter call on ``name=``.
                self._record_call(left, ctx, caller, var_types, owner, method_name, method_suffix="=")
            for child in node.children:
                if child == left:
                    continue
                self._collect_calls(child, ctx, caller, var_types, owner, method_name, locals_set)
            return

        if node_type == "operator_assignment":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            op = node.child_by_field_name("operator")
            if (
                left is not None
                and right is not None
                and op is not None
                and ctx.text(op).strip() == "||="
            ):
                target_name = self._node_text(left, ctx.content_bytes)
                inferred = self._infer_receiver_type(right, ctx, var_types, owner)
                if target_name and inferred:
                    var_types[target_name] = inferred
            for child in node.children:
                if child == left:
                    continue
                self._collect_calls(child, ctx, caller, var_types, owner, method_name, locals_set)
            return

        if node_type == "identifier":
            method = self._node_text(node, ctx.content_bytes)
            if method and method not in _CALL_KEYWORDS and method not in locals_set:
                called = self._resolve_bare_call(method, ctx, owner)
                self._emit_call(ctx, caller, called)
            return

        if node_type == "super":
            if owner and method_name:
                parent = ctx.class_superclass.get(owner)
                if parent:
                    self._emit_call(ctx, caller, f"{parent}.{method_name}")
            return

        if node_type == "call":
            self._record_call(node, ctx, caller, var_types, owner, method_name)
            method_node = node.child_by_field_name("method")
            receiver_node = node.child_by_field_name("receiver")
            self._collect_ruby_block_call(
                node, ctx, caller, var_types, owner, method_name, locals_set
            )
            for child in node.children:
                # Child nodes are tree-sitter wrappers; compare by value
                # (``==``) rather than identity. The ``method`` field is the
                # callee name, not a call; a bare ``receiver`` identifier is
                # a variable, not a call.
                if child == method_node:
                    continue
                if child == receiver_node and child.type == "identifier":
                    continue
                self._collect_calls(child, ctx, caller, var_types, owner, method_name, locals_set)
            return

        self._collect_calls_children(node, ctx, caller, var_types, owner, method_name, locals_set)

    def _collect_ruby_block_call(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        method_name: Optional[str] = None,
        locals_set: Optional[Set[str]] = None,
    ) -> None:
        """Type block parameters of ``recv.each { |w| w.pay }`` and friends.

        - Element methods (``each``/``map``/``select``...): the first block
          parameter gets the element type of an array literal or an array
          variable (``ws = [Wallet.new]``).
        - Self-yield methods (``tap``/``then``...): the parameter gets the
          receiver's type.
        - ``&:sym`` block arguments record ``ReceiverType.sym`` calls.
        """
        method = self._node_text(node.child_by_field_name("method"), ctx.content_bytes)
        receiver_node = node.child_by_field_name("receiver")
        if not method or receiver_node is None:
            return
        block = node.child_by_field_name("block")
        block_argument = None
        if block is None:
            for child in node.children:
                if child.type in ("block", "do_block"):
                    block = child
                    break

        def find_block_argument(cur):
            if cur.type == "block_argument":
                return cur
            for sub in getattr(cur, "children", []) or []:
                if sub.type in ("argument_list", "block_argument"):
                    found = find_block_argument(sub)
                    if found is not None:
                        return found
            return None

        if block is None:
            block_argument = find_block_argument(node)

        if block_argument is not None:
            symbol = None
            for sub in block_argument.children:
                if sub.type == "simple_symbol":
                    symbol = ctx.text(sub).strip().lstrip(":")
                    break
            if symbol:
                recv_type = self._ruby_block_receiver_type(
                    method, receiver_node, ctx, var_types, owner
                )
                if recv_type:
                    self._emit_call(ctx, caller, f"{recv_type}.{symbol}")
            return

        if block is None:
            return
        block_type, hash_two_params = self._ruby_block_receiver_type_with_kind(
            method, receiver_node, ctx, var_types, owner
        )
        if not block_type:
            return
        param_names: List[str] = []
        for child in block.children:
            if child.type == "block_parameters":
                for sub in child.children:
                    if sub.type == "identifier":
                        text = self._node_text(sub, ctx.content_bytes)
                        if text:
                            param_names.append(text)
        if not param_names:
            return
        block_vars = dict(var_types)
        if hash_two_params:
            # A single-param hash block yields a [key, value] pair, not the
            # value type: skip rather than guess.
            if len(param_names) < 2:
                return
            # `h.each { |k, v| v.pay }`: second param holds the value type.
            block_vars[param_names[1]] = block_type
        else:
            block_vars[param_names[0]] = block_type
        self._collect_calls(
            block,
            ctx,
            caller,
            block_vars,
            owner,
            method_name,
            locals_set,
        )

    def _ruby_collection_element_type(
        self,
        receiver_node,
        ctx: "_Context",
        var_types: Dict[str, str],
        owner: Optional[str] = None,
    ) -> Optional[str]:
        """Element type of an array/hash literal or typed array/hash variable."""
        if receiver_node is None:
            return None
        if receiver_node.type == "array":
            return self._infer_receiver_type(
                receiver_node, ctx, var_types, owner
            )
        if receiver_node.type == "hash":
            return self._infer_receiver_type(
                receiver_node, ctx, var_types, owner
            )
        if receiver_node.type == "identifier":
            name = ctx.text(receiver_node).strip()
            return ctx.array_var_types.get(name) or ctx.hash_var_types.get(name)
        if receiver_node.type == "call":
            # `h.values.each { |v| }` / `[Wallet.new].select { }.each { }`:
            # element type of the collection call receiver.
            inner_recv = receiver_node.child_by_field_name("receiver")
            return self._ruby_collection_element_type(
                inner_recv, ctx, var_types, owner
            )
        return None

    def _ruby_block_receiver_type_with_kind(
        self,
        method: str,
        receiver_node,
        ctx: "_Context",
        var_types: Dict[str, str],
        owner: Optional[str] = None,
    ) -> Tuple[Optional[str], bool]:
        """Return ``(type, hash_two_params)`` for block parameter binding.

        ``hash_two_params`` is True when the receiver is a hash-like
        collection whose blocks yield ``|key, value|``.
        """
        if method in _RUBY_ARRAY_BLOCK_METHODS:
            elem = self._ruby_collection_element_type(
                receiver_node, ctx, var_types, owner
            )
            is_hash = False
            if receiver_node is not None:
                if receiver_node.type == "hash":
                    is_hash = True
                elif receiver_node.type == "identifier":
                    name = ctx.text(receiver_node).strip()
                    is_hash = name in ctx.hash_var_types
                elif receiver_node.type == "call":
                    inner = receiver_node.child_by_field_name("receiver")
                    if inner is not None and inner.type == "identifier":
                        is_hash = (
                            ctx.text(inner).strip() in ctx.hash_var_types
                            and self._node_text(
                                receiver_node.child_by_field_name("method"),
                                ctx.content_bytes,
                            )
                            != "values"
                        )
            return elem, is_hash
        if method in _RUBY_SELF_YIELD_BLOCK_METHODS:
            if receiver_node is not None and receiver_node.type == "self":
                return owner, False
            if receiver_node is not None and receiver_node.type == "identifier":
                name = ctx.text(receiver_node).strip()
                return (
                    var_types.get(name)
                    or self._infer_receiver_type(receiver_node, ctx, var_types, owner),
                    False,
                )
            return (
                self._infer_receiver_type(receiver_node, ctx, var_types, owner),
                False,
            )
        return None, False

    def _ruby_block_receiver_type(
        self,
        method: str,
        receiver_node,
        ctx: "_Context",
        var_types: Dict[str, str],
        owner: Optional[str] = None,
    ) -> Optional[str]:
        """Concrete type the block yields for ``receiver.method { |x| }``."""
        block_type, _ = self._ruby_block_receiver_type_with_kind(
            method, receiver_node, ctx, var_types, owner
        )
        return block_type

    def _collect_calls_children(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        method_name: Optional[str] = None,
        locals_set: Optional[Set[str]] = None,
    ) -> None:
        for child in node.children:
            self._collect_calls(child, ctx, caller, var_types, owner, method_name, locals_set)

    @staticmethod
    def _emit_call(ctx: "_Context", caller: str, called: str) -> None:
        if not called:
            return
        key = (caller, called)
        if key not in ctx.pending_call_set:
            ctx.pending_call_set.add(key)
            ctx.pending_calls.append(key)

    def _record_call(
        self,
        node,
        ctx: "_Context",
        caller: str,
        var_types: Dict[str, str],
        owner: Optional[str] = None,
        method_name: Optional[str] = None,
        method_suffix: str = "",
    ) -> None:
        method = self._node_text(node.child_by_field_name("method"), ctx.content_bytes)
        if not method:
            return
        method = f"{method}{method_suffix}"
        receiver_node = node.child_by_field_name("receiver")
        called: Optional[str] = None
        if receiver_node is None:
            called = self._resolve_bare_call(method, ctx, owner)
        else:
            receiver_text = ctx.text(receiver_node).strip()
            if receiver_text == "self":
                if owner:
                    called = f"{owner}.{method}"
            elif receiver_text == "super":
                parent = ctx.class_superclass.get(owner or "")
                if parent:
                    called = f"{parent}.{method}"
            elif receiver_node.type == "constant":
                called = f"{receiver_text}.{method}"
            elif receiver_node.type == "scope_resolution":
                qualified = receiver_text.lstrip(":").replace("::", ".")
                called = f"{qualified}.{method}"
            elif receiver_node.type == "call":
                # `self.wallet.pay`: receiver is an attr_reader/writer call
                # (`self.wallet`), a constructor (`Wallet.new`), a class
                # method (`Factory.make`) or an instance method call
                # (`w.make`). Resolve its concrete return type through the
                # typed-ivar (`@wallet = Wallet.new` exposed via attr_reader),
                # singleton-method and instance-method return tables.
                reader = self._node_text(
                    receiver_node.child_by_field_name("method"), ctx.content_bytes
                )
                inner = receiver_node.child_by_field_name("receiver")
                inferred = self._infer_receiver_type(
                    receiver_node, ctx, var_types, owner
                )
                if inferred is None and reader and inner is not None:
                    # Class-method return (`def self.wallet; Wallet.new; end`)
                    # on `self`/a typed receiver.
                    inner_type = None
                    if inner.type == "self" and owner:
                        inner_type = owner
                    elif inner.type == "identifier":
                        inner_type = var_types.get(ctx.text(inner).strip())
                    elif inner.type == "instance_variable" and owner:
                        inner_type = (
                            ctx.class_ivar_types.get(owner) or {}
                        ).get(ctx.text(inner).strip())
                    if inner_type:
                        inferred = (
                            ctx.class_method_returns.get(inner_type) or {}
                        ).get(reader)
                if (
                    inferred is None
                    and inner is not None
                    and inner.type == "call"
                    and inner.child_by_field_name("receiver") is None
                    and reader
                    and owner
                ):
                    # Receiver-less inner call: `new.pay` is the enclosing
                    # class, an own method uses its inferred return type.
                    if reader == "new":
                        inferred = owner
                    elif (
                        (owner, reader) not in ctx.ambiguous_instance_method_returns
                    ):
                        inferred = ctx.instance_method_returns.get((owner, reader))
                if inferred:
                    called = f"{inferred.replace('::', '.')}.{method}"
            else:
                inferred = var_types.get(receiver_text)
                if inferred is None and receiver_node.type == "instance_variable" and owner:
                    inferred = (ctx.class_ivar_types.get(owner) or {}).get(receiver_text)
                if inferred is None and receiver_node.type == "identifier" and owner:
                    # Bare reader call (`wallet.pay`) matching an ivar typed by
                    # `@wallet = Wallet.new` and exposed by attr_reader/accessor.
                    if f"{owner}.{receiver_text}" in ctx.symbol_lookup:
                        inferred = (ctx.class_ivar_types.get(owner) or {}).get(
                            f"@{receiver_text}"
                        )
                    if (
                        inferred is None
                        and (owner, receiver_text)
                        not in ctx.ambiguous_instance_method_returns
                    ):
                        # `make.pay` where `def make; Wallet.new; end`: bare
                        # receiver is a zero-arg method call on the owner.
                        inferred = ctx.instance_method_returns.get(
                            (owner, receiver_text)
                        )
                if inferred is None:
                    inferred = self._infer_receiver_type(
                        receiver_node, ctx, var_types, owner
                    )
                if inferred:
                    called = f"{inferred.replace('::', '.')}.{method}"
                # Unknown receiver: skip rather than falling back to a bare
                # method name that could suffix-match another class.
        if not called:
            return
        self._emit_call(ctx, caller, called)

    def _resolve_bare_call(
        self,
        method: str,
        ctx: "_Context",
        owner: Optional[str],
    ) -> Optional[str]:
        """Resolve a receiver-less call to the owning class, superclass or
        an included/prepended mixin, if the target is defined in-file.

        Falls back to the bare method name so the cross-file resolver can
        still suffix-match when the definition lives elsewhere.
        """
        if not owner:
            return method
        for candidate in self._owner_ancestors(owner, ctx):
            sym = ctx.symbol_lookup.get(f"{candidate}.{method}")
            if sym is not None:
                return f"{candidate}.{method}"
        # Cross-file mixin / superclass: qualify to the single known
        # ancestor so the builder suffix-match lands on the right module
        # (and does not fan out to an unrelated class method).
        external: List[str] = []
        for candidate in self._owner_ancestors(owner, ctx):
            if candidate != owner:
                external.append(candidate)
        # Only inherit through explicitly included/prepended mixins or the
        # declared superclass — not via arbitrary tail segments.
        direct: List[str] = []
        for mixin in ctx.class_mixins.get(owner, []):
            if mixin not in direct:
                direct.append(mixin)
        parent = ctx.class_superclass.get(owner)
        if parent and parent not in direct:
            direct.append(parent)
        if len(direct) == 1:
            return f"{direct[0]}.{method}"
        return method

    def _owner_ancestors(self, owner: str, ctx: "_Context") -> List[str]:
        """Return ``owner``, its superclasses and mixins (breadth-first,
        cycle-safe). Includes the tail segments so nested module classes
        (``Billing.Pricing``) match their own qualified methods."""
        seen: Set[str] = set()
        queue: List[str] = [owner]
        result: List[str] = []
        while queue:
            current = queue.pop(0)
            if not current or current in seen:
                continue
            seen.add(current)
            result.append(current)
            for mixin in ctx.class_mixins.get(current, []):
                if mixin not in seen:
                    queue.append(mixin)
            parent = ctx.class_superclass.get(current)
            if parent and parent not in seen:
                queue.append(parent)
            # Nested qualifier: ``Billing.Pricing`` -> try ``Pricing`` too.
            if "." in current:
                tail = current.rsplit(".", 1)[-1]
                if tail not in seen:
                    queue.append(tail)
        return result

    def _infer_receiver_type(
        self,
        node,
        ctx: "_Context",
        var_types: Optional[Dict[str, str]] = None,
        owner: Optional[str] = None,
    ) -> Optional[str]:
        """Infer the class name for a receiver expression."""
        if node is None:
            return None
        if node.type == "call":
            method = self._node_text(node.child_by_field_name("method"), ctx.content_bytes)
            receiver = node.child_by_field_name("receiver")
            if method == "new" and receiver is not None:
                receiver_text = ctx.text(receiver).strip()
                if receiver_text:
                    return receiver_text.lstrip(":").replace("::", ".")
            if method and receiver is not None:
                if receiver.type in ("constant", "scope_resolution"):
                    receiver_text = ctx.text(receiver).strip().lstrip(":").replace("::", ".")
                    returns = ctx.class_method_returns.get(receiver_text) or {}
                    returned = returns.get(method)
                    if returned:
                        return returned
                # `h.get.pay` / `self.get.pay`: instance-method return type.
                receiver_type = None
                if receiver.type == "self" and owner:
                    receiver_type = owner
                elif receiver.type == "identifier" and var_types:
                    receiver_type = var_types.get(ctx.text(receiver).strip())
                elif receiver.type == "instance_variable" and owner:
                    receiver_type = (ctx.class_ivar_types.get(owner) or {}).get(
                        ctx.text(receiver).strip()
                    )
                elif receiver.type == "call":
                    # `self.box.get.pay`: the receiver itself is a call
                    # (`self.box` / `h.box` / `box.get`) whose return type
                    # resolves through the same tables.
                    receiver_type = self._infer_receiver_type(
                        receiver, ctx, var_types, owner
                    )
                if receiver_type and (receiver_type, method) not in ctx.ambiguous_instance_method_returns:
                    returned = ctx.instance_method_returns.get((receiver_type, method))
                    if returned:
                        return returned
                    if method in (ctx.class_attr_readers.get(receiver_type) or set()):
                        # `h.w` where `attr_reader :w` is backed by a typed
                        # ivar (`@w = Wallet.new`) on the receiver's class.
                        returned = (
                            ctx.class_ivar_types.get(receiver_type) or {}
                        ).get(f"@{method}")
                        if returned:
                            return returned
                elif receiver_type:
                    return None
            return None
        if node.type == "identifier" and owner:
            # `w = make` where `def make; Wallet.new; end`: bare zero-arg
            # method call on the owner.
            name = ctx.text(node).strip()
            if name and (owner, name) not in ctx.ambiguous_instance_method_returns:
                returned = ctx.instance_method_returns.get((owner, name))
                if returned:
                    return returned
            return None
        if node.type == "array":
            # `[Wallet.new]` -> Wallet when every element has the same type.
            element_type = None
            for child in node.named_children:
                elem = self._infer_receiver_type(child, ctx, var_types, owner)
                if not elem:
                    return None
                if element_type is None:
                    element_type = elem
                elif element_type != elem:
                    return None
            return element_type
        if node.type == "hash":
            # `{ a: Wallet.new }` -> Wallet when every value has the same type.
            value_type = None
            for child in node.named_children:
                if child.type != "pair":
                    return None
                value = None
                if child.named_children:
                    value = child.named_children[-1]
                if value is None:
                    return None
                elem = self._infer_receiver_type(value, ctx, var_types, owner)
                if not elem:
                    return None
                if value_type is None:
                    value_type = elem
                elif value_type != elem:
                    return None
            return value_type
        if node.type == "element_reference":
            # `h[:a]` -> value type of a hash-typed variable.
            base = node.named_children[0] if node.named_children else None
            if base is None:
                return None
            if base.type == "identifier":
                return ctx.hash_var_types.get(ctx.text(base).strip())
            return None
        if node.type == "constant":
            return ctx.text(node).strip().lstrip(":").replace("::", ".")
        if node.type == "scope_resolution":
            text = ctx.text(node).strip().lstrip(":")
            return text.replace("::", ".")
        return None

    def _class_method_return_type(
        self,
        body,
        owner: str,
        ctx: "_Context",
        class_stack: List[str],
    ) -> Optional[str]:
        """Conservatively infer the class returned by a singleton method.

        Only the method's last expression (or an explicit ``return``) is
        inspected: ``Wallet.new`` → ``Wallet`` and a bare ``new`` → ``owner``.
        Anything else is left unresolved.
        """
        def _result_of(node) -> Optional[str]:
            if node is None:
                return None
            if node.type == "call":
                method = self._node_text(
                    node.child_by_field_name("method"), ctx.content_bytes
                )
                receiver = node.child_by_field_name("receiver")
                if method == "new":
                    if receiver is None:
                        return owner
                    inferred = self._infer_receiver_type(node, ctx)
                    if inferred:
                        return inferred
                return None
            if node.type == "identifier":
                if self._node_text(node, ctx.content_bytes) == "new":
                    return owner
                return None
            if node.type == "return":
                for child in node.children:
                    if child.is_named:
                        return _result_of(child)
                return None
            if node.type in ("body_statement", "parenthesized_statements"):
                last = None
                for child in node.children:
                    if child.is_named:
                        last = child
                return _result_of(last)
            return None

        return _result_of(body)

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
        self.class_superclass: Dict[str, str] = {}
        self.class_mixins: Dict[str, List[str]] = {}
        self.file_scope_symbol_id: Optional[str] = None
        self.toplevel_var_types: Dict[str, str] = {}
        # class_ivar_types[Class] = {"@ivar": "Type"}
        self.class_ivar_types: Dict[str, Dict[str, str]] = {}
        # class_method_returns[Class] = {"create": "Wallet"}
        self.class_method_returns: Dict[str, Dict[str, str]] = {}
        # instance_method_returns[(Class, method)] = "Wallet"
        self.instance_method_returns: Dict[Tuple[str, str], str] = {}
        # Methods whose inferred return type was contradicted by another
        # definition: never guess.
        self.ambiguous_instance_method_returns: Set[Tuple[str, str]] = set()
        # class_attr_readers[Class] = {"wallet"} (attr_reader/accessor names).
        self.class_attr_readers: Dict[str, Set[str]] = {}
        # Variables assigned an array literal -> element type
        # (`ws = [Wallet.new]` -> {"ws": "Wallet"}).
        self.array_var_types: Dict[str, str] = {}
        # Variables assigned a hash literal -> value type
        # (`h = { a: Wallet.new }` -> {"h": "Wallet"}).
        self.hash_var_types: Dict[str, str] = {}

    def text(self, node) -> str:
        return self.content_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def symbol_id(self, name: str) -> str:
        normalized = self.file_path.replace("\\", "/").lstrip("/")
        if normalized.startswith("./"):
            normalized = normalized[2:]
        return f"{normalized}::{name}"
