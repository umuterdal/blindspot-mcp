"""
PHP parsing strategy using tree-sitter - Optimized single-pass version.
Supports PHP classes, methods, functions, traits, interfaces, enums,
use statements, and Blade templates (.blade.php).

Cross-file call resolution notes
--------------------------------
PHP code is a mix of OOP and top-level scripting. To keep
``pending_calls`` emission useful on both styles, this strategy:

* Synthesizes a ``__file_scope__`` caller for every call that lives
  outside a function/method. Without this, files like Laravel
  bootstrap scripts or WordPress-style entry points never show up as
  cross-file callers even when they clearly wire services together.
* Tracks constructor-promoted DI properties
  (``__construct(private Foo $bar)``) so ``$this->bar->baz()`` resolves
  to ``Foo.baz`` instead of the unqualified ``baz`` — killing a large
  chunk of FPs on service-heavy Laravel / Symfony projects.
* Tracks simple local-variable types inside a method
  (``$x = new Foo();`` or ``$x = Foo::make();``) so the subsequent
  ``$x->bar()`` resolves to ``Foo.bar``.
* Tracks typed class property declarations (``private Foo $bar;``) and
  traditional constructor-body DI (``public function __construct(Foo $x)
  { $this->x = $x; }``) alongside the PHP 8.0+ promoted form.

FP risk: variable shadowing / reassignment is not modeled. If the same
local is reassigned to a different class, the last seen type wins.
Constructor body capture is restricted to direct ``$this->p = $param``
assignments where ``$param`` has a typed signature; opaque RHS
(factory calls, ternaries) is ignored rather than guessed.
FN risk: assignments that go through a factory or a ternary branch are
not captured; the unqualified method-name fallback still fires.
"""

import logging
import re
from typing import Dict, List, Tuple, Optional
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo

logger = logging.getLogger(__name__)

import tree_sitter
from tree_sitter_php import language_php


# Stable sentinel used as the "callee owner" when a call originates
# outside any function/method. Kept unique and non-identifier-like so
# downstream filters can recognize it (see
# ``context_engine_service._is_generic_hook``).
FILE_SCOPE_NAME = "__file_scope__"


def _node_text(content_bytes: bytes, node) -> str:
    """Extract text from a tree-sitter node using byte offsets."""
    return content_bytes[node.start_byte:node.end_byte].decode('utf8', errors='replace')


class PHPParsingStrategy(ParsingStrategy):
    """PHP-specific parsing strategy using tree-sitter - Single Pass Optimized."""

    def __init__(self):
        self.php_language = tree_sitter.Language(language_php())

    def get_language_name(self) -> str:
        return "php"

    def get_supported_extensions(self) -> List[str]:
        return ['.php']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse PHP file using tree-sitter with single-pass optimization."""
        symbols = {}
        functions = []
        classes = []
        imports = []
        methods_list = []
        traits = []
        interfaces = []

        symbol_lookup = {}

        parser = tree_sitter.Parser(self.php_language)
        context = PHPTraversalContext(
            content_bytes=b'',
            file_path=file_path,
            symbols=symbols,
            functions=functions,
            classes=classes,
            imports=imports,
            methods_list=methods_list,
            traits=traits,
            interfaces=interfaces,
            symbol_lookup=symbol_lookup,
        )

        try:
            content_bytes = content.encode('utf8')
            tree = parser.parse(content_bytes)
            context.content_bytes = content_bytes

            self._traverse_node(tree.root_node, context)

        except Exception as e:
            logger.warning(f"Error parsing PHP file {file_path}: {e}")

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={
                "functions": functions,
                "classes": classes,
                "methods": methods_list,
                "traits": traits,
                "interfaces": interfaces,
            },
            imports=imports,
            package=context.namespace,
        )
        if context.pending_calls:
            file_info.pending_calls = list(dict.fromkeys(context.pending_calls))

        return symbols, file_info

    def _traverse_node(
        self,
        node,
        ctx: 'PHPTraversalContext',
        current_class: Optional[str] = None,
        current_method: Optional[str] = None,
    ):
        """Single-pass traversal that extracts symbols and analyzes calls."""
        cb = ctx.content_bytes

        # Namespace declaration
        if node.type == 'namespace_definition':
            ns_name = self._get_child_text(node, 'namespace_name', cb)
            if ns_name:
                ctx.namespace = ns_name
            for child in node.children:
                self._traverse_node(child, ctx, current_class, current_method)
            return

        # Use (import) statements
        if node.type == 'namespace_use_declaration':
            self._extract_use_statements(node, ctx)
            return

        # Class declaration
        if node.type == 'class_declaration':
            name = self._get_child_text(node, 'name', cb)
            if name:
                symbol_id = self._create_symbol_id(ctx.file_path, name)
                docstring = self._get_docblock(node, cb)
                parent_class = self._get_parent_class(node, cb)
                implemented = self._get_implemented_interfaces(node, cb)

                sig_parts = [f"class {name}"]
                if parent_class:
                    sig_parts.append(f"extends {parent_class}")
                if implemented:
                    sig_parts.append(f"implements {', '.join(implemented)}")

                ctx.symbols[symbol_id] = SymbolInfo(
                    type="class", file=ctx.file_path,
                    line=self._decl_line(node), end_line=node.end_point[0] + 1,
                    signature=' '.join(sig_parts), docstring=docstring,
                )
                ctx.symbol_lookup[name] = symbol_id
                ctx.classes.append(name)

                # Capture typed property declarations before descending
                # so body assignments / member-calls can resolve them.
                self._capture_class_property_types(node, cb, ctx, name)
                # Record used traits so unresolved ``$this->method()`` can
                # fall back to a single used trait (same-file or cross-file).
                ctx.class_traits[name] = self._extract_used_traits(node, cb)
                ctx.class_trait_aliases[name] = self._extract_trait_aliases(node, cb)
                ctx.class_trait_insteadof[name] = self._extract_trait_insteadof(node, cb)
                if parent_class:
                    ctx.class_parents[name] = parent_class.lstrip("\\").split("\\")[-1]

                for child in node.children:
                    self._traverse_node(child, ctx, current_class=name, current_method=current_method)
                return

        # Interface declaration
        if node.type == 'interface_declaration':
            name = self._get_child_text(node, 'name', cb)
            if name:
                symbol_id = self._create_symbol_id(ctx.file_path, name)
                ctx.symbols[symbol_id] = SymbolInfo(
                    type="interface", file=ctx.file_path,
                    line=self._decl_line(node), end_line=node.end_point[0] + 1,
                    signature=f"interface {name}", docstring=self._get_docblock(node, cb),
                )
                ctx.symbol_lookup[name] = symbol_id
                ctx.interfaces.append(name)
                for child in node.children:
                    self._traverse_node(child, ctx, current_class=name, current_method=current_method)
                return

        # Trait declaration
        if node.type == 'trait_declaration':
            name = self._get_child_text(node, 'name', cb)
            if name:
                symbol_id = self._create_symbol_id(ctx.file_path, name)
                ctx.symbols[symbol_id] = SymbolInfo(
                    type="trait", file=ctx.file_path,
                    line=self._decl_line(node), end_line=node.end_point[0] + 1,
                    signature=f"trait {name}", docstring=self._get_docblock(node, cb),
                )
                ctx.symbol_lookup[name] = symbol_id
                ctx.traits.append(name)
                for child in node.children:
                    self._traverse_node(child, ctx, current_class=name, current_method=current_method)
                return

        # Enum declaration (PHP 8.1+)
        if node.type == 'enum_declaration':
            name = self._get_child_text(node, 'name', cb)
            if name:
                symbol_id = self._create_symbol_id(ctx.file_path, name)
                ctx.symbols[symbol_id] = SymbolInfo(
                    type="enum", file=ctx.file_path,
                    line=self._decl_line(node), end_line=node.end_point[0] + 1,
                    signature=f"enum {name}", docstring=self._get_docblock(node, cb),
                )
                ctx.symbol_lookup[name] = symbol_id
                ctx.classes.append(name)
                for child in node.children:
                    self._traverse_node(child, ctx, current_class=name, current_method=current_method)
                return

        # Method declaration
        if node.type == 'method_declaration':
            name = self._get_child_text(node, 'name', cb)
            if name:
                full_name = f"{current_class}.{name}" if current_class else name
                symbol_id = self._create_symbol_id(ctx.file_path, full_name)

                ctx.symbols[symbol_id] = SymbolInfo(
                    type="method", file=ctx.file_path,
                    line=self._decl_line(node), end_line=node.end_point[0] + 1,
                    signature=self._get_signature(node, cb),
                    docstring=self._get_docblock(node, cb),
                )
                ctx.symbol_lookup[full_name] = symbol_id
                ctx.symbol_lookup[name] = symbol_id
                ctx.methods_list.append(full_name)
                ctx.functions.append(full_name)

                # Capture constructor-promoted DI properties so
                # ``$this->service->method()`` can resolve to the
                # declared type later. PHP 8.0+ pattern. Also capture
                # traditional ``$this->x = $x`` body assignments for
                # legacy codebases that predate constructor promotion.
                if name == '__construct' and current_class:
                    self._capture_promoted_properties(node, cb, ctx, current_class)
                    self._capture_constructor_body_assignments(node, cb, ctx, current_class)

                # Capture typed formal parameters so ``$param->method()``
                # inside the body resolves to the declared type.
                self._capture_param_types(node, cb, ctx, symbol_id)

                # Record the declared return type so ``$x = Foo::make()``
                # and ``Foo::make()->pay()`` resolve later.
                ret_node = node.child_by_field_name('return_type')
                if ret_node is not None:
                    ret_type = self._extract_type_name(ret_node, cb, ctx)
                    if ret_type in ('self', 'static') and current_class:
                        # `: self` / `: static` return the enclosing class.
                        ret_type = current_class
                    if ret_type:
                        owner_key = current_class or full_name
                        ctx.method_return_types[(owner_key, name)] = ret_type

                for child in node.children:
                    self._traverse_node(child, ctx, current_class=current_class, current_method=symbol_id)
                return

        # Track simple local variable types inside methods/functions and
        # at top-level (file scope) so ``$x->bar()`` can resolve:
        #   $x = new Foo();
        #   $x = Foo::make();
        #   $xs = [new Foo()];          -> array_element_types[$xs] = Foo
        if node.type == 'assignment_expression':
            self._capture_local_type(node, cb, ctx, current_method,
                                     current_class=current_class)

        # Bind foreach loop variables from a known array element type
        # (variadic parameters, typed variadic params, array literals):
        #   foreach ($ws as $w)          { $w->pay(); }
        #   foreach ($ws as $k => $w)    { $w->pay(); }
        if node.type == 'foreach_statement':
            self._capture_foreach_bindings(node, cb, ctx, current_method,
                                           current_class=current_class)

        # Closures: bind typed formal parameters for the body only so the
        # names do not leak to the enclosing scope.
        if node.type in ('arrow_function', 'anonymous_function'):
            scope_id = current_method or self._ensure_file_scope_symbol(ctx)
            saved_locals = dict(ctx.local_types.get(scope_id, {}))
            saved_arrays = dict(ctx.array_element_types.get(scope_id, {}))
            saved_scope_local = ctx.local_types.get(scope_id)
            saved_scope_array = ctx.array_element_types.get(scope_id)
            try:
                ctx.local_types[scope_id] = dict(saved_locals)
                ctx.array_element_types[scope_id] = dict(saved_arrays)
                self._capture_closure_params(node, cb, ctx, scope_id)
                for child in node.children:
                    self._traverse_node(child, ctx, current_class=current_class,
                                        current_method=current_method)
            finally:
                if saved_scope_local is None:
                    ctx.local_types.pop(scope_id, None)
                else:
                    ctx.local_types[scope_id] = saved_scope_local
                if saved_scope_array is None:
                    ctx.array_element_types.pop(scope_id, None)
                else:
                    ctx.array_element_types[scope_id] = saved_scope_array
            return

        # Function declaration (top-level)
        if node.type == 'function_definition':
            name = self._get_child_text(node, 'name', cb)
            if name:
                symbol_id = self._create_symbol_id(ctx.file_path, name)
                ctx.symbols[symbol_id] = SymbolInfo(
                    type="function", file=ctx.file_path,
                    line=self._decl_line(node), end_line=node.end_point[0] + 1,
                    signature=self._get_signature(node, cb),
                    docstring=self._get_docblock(node, cb),
                )
                ctx.symbol_lookup[name] = symbol_id
                ctx.functions.append(name)

                self._capture_param_types(node, cb, ctx, symbol_id)

                for child in node.children:
                    self._traverse_node(child, ctx, current_class=current_class, current_method=symbol_id)
                return

        # Method/function calls + object instantiation
        if node.type in ('member_call_expression', 'nullsafe_member_call_expression',
                         'scoped_call_expression', 'function_call_expression',
                         'object_creation_expression'):
            # Use a synthetic file-scope caller when the call is not
            # wrapped in a function/method — this is the common case
            # for Laravel bootstrap, WordPress plugins, and standalone
            # entry scripts. Without it, those edges were invisible.
            caller_id = current_method or self._ensure_file_scope_symbol(ctx)
            called = self._get_called_name(node, cb, current_class=current_class,
                                           current_method=current_method, ctx=ctx)
            if called:
                if called.startswith("__chain__:"):
                    # Cross-file return-type chain: keep the plain
                    # ``Owner.member`` ref for same-file callers and emit the
                    # builder chain marker as well so cross-file signatures
                    # can resolve it.
                    inner = called[len("__chain__:"):]
                    callee_part, _, member_part = inner.rpartition("|")
                    owner_part = callee_part.rsplit(".", 1)[0]
                    if owner_part and member_part:
                        self._register_call(ctx, caller_id, f"{owner_part}.{member_part}")
                self._register_call(ctx, caller_id, called)

        # ``Foo::class`` references (e.g. route action arrays or
        # ``app(Foo::class)``) point at the class symbol itself.
        if node.type == 'class_constant_access_expression':
            class_ref = self._get_class_constant_reference_name(
                node, cb, current_class=current_class, ctx=ctx)
            if class_ref:
                caller_id = current_method or self._ensure_file_scope_symbol(ctx)
                self._register_call(ctx, caller_id, class_ref)

        # Continue traversing children
        for child in node.children:
            self._traverse_node(child, ctx, current_class=current_class, current_method=current_method)

    # ── Helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _get_child_text(node, child_type: str, cb: bytes) -> Optional[str]:
        """Get text of the first child matching the given type."""
        for child in node.children:
            if child.type == child_type:
                return cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
        return None

    @staticmethod
    def _extract_used_traits(node, cb: bytes) -> List[str]:
        """Return trait names from ``use Charges, Fees;`` inside a class body."""
        names: List[str] = []
        for child in node.children:
            if child.type != 'declaration_list':
                continue
            for member in child.children:
                if member.type != 'use_declaration':
                    continue
                for sub in member.children:
                    if sub.type in ('name', 'qualified_name'):
                        trait = cb[sub.start_byte:sub.end_byte].decode('utf8', errors='replace')
                        trait = trait.lstrip('\\').split('\\')[-1]
                        if trait and trait not in names:
                            names.append(trait)
        return names

    @staticmethod
    def _extract_trait_aliases(node, cb: bytes) -> Dict[str, Tuple[str, str]]:
        """Map ``use Charges { charge as pay; }`` renames to
        ``{local_alias: (trait_name, original_method)}``."""
        aliases: Dict[str, Tuple[str, str]] = {}
        for child in node.children:
            if child.type != 'declaration_list':
                continue
            for member in child.children:
                if member.type != 'use_declaration':
                    continue
                trait: Optional[str] = None
                for sub in member.children:
                    if sub.type in ('name', 'qualified_name'):
                        trait = cb[sub.start_byte:sub.end_byte].decode('utf8', errors='replace')
                        trait = trait.lstrip('\\').split('\\')[-1]
                        break
                if not trait:
                    continue
                for sub in member.children:
                    if sub.type != 'use_list':
                        continue
                    for clause in sub.children:
                        if clause.type != 'use_as_clause':
                            continue
                        names = [c for c in clause.children if c.type == 'name']
                        if len(names) >= 2:
                            original = cb[names[0].start_byte:names[0].end_byte].decode('utf8', errors='replace')
                            alias = cb[names[1].start_byte:names[1].end_byte].decode('utf8', errors='replace')
                            if original and alias and alias != original:
                                aliases[alias] = (trait, original)
        return aliases

    @staticmethod
    def _extract_trait_insteadof(node, cb: bytes) -> Dict[str, Tuple[str, str]]:
        """Map ``use A, B { A::charge insteadof B; }`` entries.

        Returns ``{method_name: (preferred_trait, excluded_trait)}`` so a
        ``$this->charge()`` resolves to ``A`` even when several traits are
        used.
        """
        winners: Dict[str, Tuple[str, str]] = {}
        for child in node.children:
            if child.type != 'declaration_list':
                continue
            for member in child.children:
                if member.type != 'use_declaration':
                    continue
                for sub in member.children:
                    if sub.type != 'use_list':
                        continue
                    for clause in sub.children:
                        if clause.type != 'use_instead_of_clause':
                            continue
                        access = None
                        loser = None
                        for part in clause.children:
                            if part.type == 'class_constant_access_expression':
                                access = cb[part.start_byte:part.end_byte].decode('utf8', errors='replace')
                            elif part.type == 'name':
                                loser = cb[part.start_byte:part.end_byte].decode('utf8', errors='replace')
                        if not access or not loser or '::' not in access:
                            continue
                        winner, method = access.rsplit('::', 1)
                        winner = winner.lstrip('\\').split('\\')[-1]
                        method = method.strip()
                        if winner and method:
                            winners[method] = (winner, loser.lstrip('\\').split('\\')[-1])
        return winners

    @staticmethod
    def _get_parent_class(node, cb: bytes) -> Optional[str]:
        for child in node.children:
            if child.type == 'base_clause':
                for sub in child.children:
                    if sub.type in ('name', 'qualified_name'):
                        return cb[sub.start_byte:sub.end_byte].decode('utf8', errors='replace')
        return None

    @staticmethod
    def _get_implemented_interfaces(node, cb: bytes) -> List[str]:
        interfaces = []
        for child in node.children:
            if child.type == 'class_interface_clause':
                for sub in child.children:
                    if sub.type in ('name', 'qualified_name'):
                        interfaces.append(cb[sub.start_byte:sub.end_byte].decode('utf8', errors='replace'))
        return interfaces

    @staticmethod
    def _decl_line(node) -> int:
        """Line of the declared name, skipping leading attributes.

        ``#[Route(...)]`` sits on its own line above the declaration, so
        ``node.start_point`` would point at the attribute instead of the
        class/method/function itself.
        """
        name_node = node.child_by_field_name('name')
        if name_node is not None:
            return name_node.start_point[0] + 1
        for child in node.children:
            if child.type != 'attribute_list':
                return child.start_point[0] + 1
        return node.start_point[0] + 1

    @staticmethod
    def _get_signature(node, cb: bytes) -> str:
        """Extract signature up to opening brace, without attributes."""
        start_byte = node.start_byte
        for child in node.children:
            if child.type in ('attribute_list', 'comment'):
                start_byte = child.end_byte
            else:
                break
        text = cb[start_byte:node.end_byte].decode('utf8', errors='replace')
        if text.lstrip().startswith('#['):
            text = re.sub(r'^\s*(?:#\[.*?\]\s*)+', '', text, flags=re.DOTALL)
        brace = text.find('{')
        if brace > 0:
            return text[:brace].strip()
        semi = text.find(';')
        if semi > 0:
            return text[:semi].strip()
        return text.split('\n')[0].strip()

    @staticmethod
    def _parse_docblock(comment_node, cb: bytes) -> Optional[str]:
        text = cb[comment_node.start_byte:comment_node.end_byte].decode(
            'utf8', errors='replace').strip()
        if not text.startswith('/**'):
            return None
        lines = text.split('\n')
        cleaned = []
        for line in lines:
            line = line.strip()
            if line.startswith('/**'):
                line = line[3:]
            elif line.startswith('/*'):
                line = line[2:]
            if line.endswith('*/'):
                line = line[:-2]
            line = line.strip().lstrip('*').strip()
            if line:
                cleaned.append(line)
        return '\n'.join(cleaned).strip() if cleaned else None

    @classmethod
    def _get_docblock(cls, node, cb: bytes) -> Optional[str]:
        """Extract PHPDoc block preceding a declaration.

        Attributes may sit between the docblock and the declaration
        (either as direct children or as siblings), so skip
        ``attribute_list`` nodes while looking backwards for the
        nearest ``comment``.
        """
        for child in reversed(node.children):
            if child.type == 'comment':
                doc = cls._parse_docblock(child, cb)
                if doc:
                    return doc
        prev = node.prev_named_sibling
        while prev is not None and prev.type == 'attribute_list':
            prev = prev.prev_named_sibling
        if prev is not None and prev.type == 'comment':
            return cls._parse_docblock(prev, cb)
        return None

    @staticmethod
    def _extract_use_statements(node, ctx: 'PHPTraversalContext'):
        """Extract use (import) statements, including aliases and groups."""
        cb = ctx.content_bytes

        def record(full_name: str, alias: Optional[str], is_function: bool = False) -> None:
            full_name = full_name.strip().lstrip('\\')
            if not full_name:
                return
            last = full_name.split('\\')[-1].strip()
            if not last:
                return
            ctx.imports.append(full_name)
            local = (alias or last).strip()
            if local:
                if is_function:
                    ctx.function_aliases[local] = last
                else:
                    ctx.import_aliases[local] = last

        def clause_info(clause, decl_is_function: bool = False):
            is_function = decl_is_function or any(
                c.type == 'function' for c in clause.children
            )
            if any(c.type == 'const' for c in clause.children):
                return None
            name_text = None
            alias = None
            saw_as = False
            for c in clause.children:
                if c.type in ('qualified_name', 'name', 'namespace_name'):
                    text = _node_text(cb, c).strip()
                    if saw_as or alias is not None:
                        alias = text
                    elif name_text is None:
                        name_text = text
                elif c.type == 'as':
                    saw_as = True
            if not name_text:
                return None
            return name_text, alias, is_function

        prefix = None
        group = None
        clauses = []
        decl_is_function = any(c.type == 'function' for c in node.children)
        for child in node.children:
            if child.type == 'namespace_name' and prefix is None:
                prefix = _node_text(cb, child).strip().strip('\\')
            elif child.type == 'namespace_use_group':
                group = child
            elif child.type == 'namespace_use_clause':
                clauses.append(child)

        for clause in clauses:
            info = clause_info(clause, decl_is_function)
            if info:
                record(info[0], info[1], info[2])

        if group is not None:
            for clause in group.children:
                if clause.type != 'namespace_use_clause':
                    continue
                info = clause_info(clause, decl_is_function)
                if not info:
                    continue
                name_text, alias, is_function = info
                full = f"{prefix}\\{name_text}" if prefix else name_text
                record(full, alias, is_function)

    @staticmethod
    def _resolve_type_text(text: str, ctx: Optional['PHPTraversalContext']) -> Optional[str]:
        """Normalize a declared type to its short class name and apply use aliases."""
        unqualified = text.strip().lstrip('?')
        clean = unqualified.lstrip('\\')
        if not clean:
            return None
        short = clean.split('\\')[-1].strip()
        if not short:
            return None
        if ctx is not None and '\\' not in unqualified:
            return ctx.import_aliases.get(short, short)
        return short

    def _extract_type_name(
        self,
        type_node,
        cb: bytes,
        ctx: Optional['PHPTraversalContext'],
    ) -> Optional[str]:
        """Extract a class type from ``named_type`` / optional / union nodes."""
        if type_node is None:
            return None
        if type_node.type in ('optional_type', 'union_type', 'intersection_type'):
            for child in type_node.children:
                if child.type in ('named_type', 'qualified_name', 'name'):
                    return self._resolve_type_text(_node_text(cb, child), ctx)
            return None
        if type_node.type in ('named_type', 'qualified_name', 'name'):
            return self._resolve_type_text(_node_text(cb, type_node), ctx)
        return None

    def _extract_param_type(
        self,
        param,
        cb: bytes,
        ctx: Optional['PHPTraversalContext'],
    ) -> Optional[str]:
        for child in param.children:
            if child.type in ('named_type', 'optional_type', 'union_type',
                              'intersection_type', 'qualified_name'):
                type_name = self._extract_type_name(child, cb, ctx)
                if type_name:
                    return type_name
        return None

    def _get_called_name(
        self,
        node,
        cb: bytes,
        current_class: Optional[str] = None,
        current_method: Optional[str] = None,
        ctx: Optional['PHPTraversalContext'] = None,
    ) -> Optional[str]:
        """Extract called function/method name from a call/new expression.

        When ``ctx`` is supplied, receiver-type resolution is attempted
        for ``member_call_expression``: if the receiver is a tracked
        local variable or a promoted DI property, the owning class name
        is prefixed so the cross-file resolver can disambiguate
        overloads sharing a method name.
        """
        if node.type == 'function_call_expression':
            for child in node.children:
                if child.type in ('name', 'qualified_name'):
                    text = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
                    # Strip leading namespace separator \Foo -> Foo
                    short = text.lstrip('\\').split('\\')[-1]
                    if ctx is not None and '\\' not in text:
                        short = ctx.function_aliases.get(short, short)
                    return short

        elif node.type in ('member_call_expression', 'nullsafe_member_call_expression'):
            method_name: Optional[str] = None
            for child in node.children:
                if child.type == 'name':
                    method_name = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
                    break
            if not method_name:
                return None
            # Try to resolve receiver type when ctx is available.
            if ctx is not None:
                owner = self._resolve_member_call_receiver_type(
                    node, cb, ctx, current_class=current_class,
                    current_method=current_method,
                )
                if owner and owner.startswith("__chain__:"):
                    # Cross-file return-type chain: builder resolves the
                    # factory's signature return type then the member.
                    return f"{owner}|{method_name}"
                if owner:
                    # ``$this->charge()`` resolving to the enclosing class but
                    # not declared there: fall back to a single used trait so
                    # the cross-file resolver finds the trait method.
                    if (
                        owner == current_class
                        and f"{owner}.{method_name}" not in ctx.symbol_lookup
                    ):
                        aliases = ctx.class_trait_aliases.get(current_class or "") or {}
                        renamed = aliases.get(method_name)
                        if renamed:
                            trait_name, original = renamed
                            return f"{trait_name}.{original}"
                        insteadof = ctx.class_trait_insteadof.get(current_class or "") or {}
                        winner = insteadof.get(method_name)
                        if winner:
                            return f"{winner[0]}.{method_name}"
                        traits = ctx.class_traits.get(current_class or "") or []
                        if len(traits) == 1:
                            return f"{traits[0]}.{method_name}"
                        if len(traits) > 1:
                            matching = [
                                t for t in traits
                                if f"{t}.{method_name}" in ctx.symbol_lookup
                            ]
                            if len(matching) == 1:
                                return f"{matching[0]}.{method_name}"
                        # Inherited from a parent class declared in this file
                        # (``class Child extends Money``): qualify to the
                        # nearest ancestor that owns the method. Traits win
                        # over inherited methods (PHP precedence).
                        parent = ctx.class_parents.get(current_class or "")
                        seen_parents: set = set()
                        while parent and parent not in seen_parents:
                            seen_parents.add(parent)
                            if f"{parent}.{method_name}" in ctx.symbol_lookup:
                                return f"{parent}.{method_name}"
                            parent = ctx.class_parents.get(parent)
                        # Parent declared in another file: qualify to its
                        # short name so suffix resolution finds the method.
                        direct_parent = ctx.class_parents.get(current_class or "")
                        if direct_parent:
                            return f"{direct_parent}.{method_name}"
                    return f"{owner}.{method_name}"
            return method_name

        elif node.type == 'scoped_call_expression':
            parts = []
            for child in node.children:
                if child.type == 'relative_scope':
                    scope_text = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace').strip()
                    if scope_text in ('self', 'static') and current_class:
                        parts.append(current_class)
                    elif scope_text != 'parent':
                        parts.append(scope_text)
                elif child.type in ('name', 'qualified_name'):
                    text = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
                    raw = text.lstrip('\\')
                    short = raw.split('\\')[-1]
                    if ctx is not None and '\\' not in raw:
                        short = ctx.import_aliases.get(short, short)
                    parts.append(short)
            if len(parts) >= 2:
                return f"{parts[0]}.{parts[1]}"
            elif parts:
                return parts[0]

        elif node.type == 'object_creation_expression':
            for child in node.children:
                if child.type in ('name', 'qualified_name'):
                    text = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
                    raw = text.lstrip('\\')
                    short = raw.split('\\')[-1]
                    if short in ('self', 'static'):
                        return current_class
                    if ctx is not None and '\\' not in raw:
                        short = ctx.import_aliases.get(short, short)
                    return short

        return None

    # ── Receiver-type resolution helpers ──────────────────────────────

    def _member_call_receiver_node(self, node):
        """Return the receiver sub-node of a member call expression."""
        receiver = None
        for child in node.children:
            if child.type in (
                'variable_name', 'member_access_expression',
                'parenthesized_expression', 'object_creation_expression',
                'scoped_call_expression', 'function_call_expression',
                'member_call_expression', 'nullsafe_member_call_expression',
            ):
                receiver = child
                break
        return receiver

    def _infer_php_receiver_type(
        self,
        receiver,
        cb: bytes,
        ctx: 'PHPTraversalContext',
        current_class: Optional[str],
        current_method: Optional[str],
    ) -> Optional[str]:
        """Static type of a receiver expression (best-effort, no guessing)."""
        if receiver is None:
            return None
        if receiver.type == 'parenthesized_expression':
            for child in receiver.children:
                if child.is_named:
                    return self._infer_php_receiver_type(
                        child, cb, ctx, current_class, current_method
                    )
            return None
        if receiver.type == 'object_creation_expression':
            for child in receiver.children:
                if child.type in ('name', 'qualified_name'):
                    text = _node_text(cb, child)
                    short = text.lstrip('\\').split('\\')[-1]
                    if short in ('self', 'static'):
                        return current_class
                    return self._resolve_type_text(short, ctx)
            return None
        if receiver.type == 'variable_name':
            var = self._variable_name_text(receiver, cb)
            if not var:
                return None
            if var == 'this':
                return current_class
            scope_id = current_method or ctx.file_scope_symbol_id
            if scope_id and var in ctx.local_types.get(scope_id, {}):
                return ctx.local_types[scope_id][var]
            return None
        if receiver.type == 'member_access_expression':
            base = None
            prop = None
            for child in receiver.children:
                if child.type == 'variable_name' and base is None:
                    base = self._variable_name_text(child, cb)
                elif child.type == 'name' and prop is None:
                    prop = _node_text(cb, child)
            if base == 'this' and prop and current_class:
                return ctx.class_properties.get(current_class, {}).get(prop)
            return None
        if receiver.type == 'scoped_call_expression':
            # `Wallet::make()` / `self::make()` -> declared return type.
            scope_node = receiver.child_by_field_name('scope')
            name_node = receiver.child_by_field_name('name')
            class_text = _node_text(cb, scope_node) if scope_node is not None else None
            method_name = _node_text(cb, name_node) if name_node is not None else None
            if class_text and method_name:
                short = class_text.lstrip('\\').split('\\')[-1]
                owner = (
                    current_class if short in ('self', 'static') else
                    self._resolve_type_text(short, ctx)
                )
                if owner:
                    known = ctx.method_return_types.get((owner, method_name))
                    if known:
                        return known
                    # Cross-file static factory: defer to the builder's
                    # stored-signature return chain.
                    return f"__chain__:{owner}.{method_name}"
            return None
        if receiver.type in ('member_call_expression', 'nullsafe_member_call_expression'):
            method_name = None
            for child in receiver.children:
                if child.type == 'name':
                    method_name = _node_text(cb, child)
                    break
            inner_receiver = self._member_call_receiver_node(receiver)
            owner = self._infer_php_receiver_type(
                inner_receiver, cb, ctx, current_class, current_method
            )
            if owner and method_name:
                if owner.startswith("__chain__:"):
                    return f"{owner}.{method_name}"
                known = ctx.method_return_types.get((owner, method_name))
                if known:
                    return known
        return None

    def _resolve_member_call_receiver_type(
        self,
        node,
        cb: bytes,
        ctx: 'PHPTraversalContext',
        current_class: Optional[str],
        current_method: Optional[str],
    ) -> Optional[str]:
        """Walk the receiver of a ``member_call_expression`` and return
        the owning class if we can determine it statically.

        Handles:
            * ``$local->foo()``            via local_types
            * ``$this->prop->foo()``       via class_properties
            * ``Wallet::make()->foo()``    via method_return_types
            * ``(new Wallet())->foo()``
        Everything else returns ``None`` and falls back to unqualified
        method-name matching.
        """
        receiver = self._member_call_receiver_node(node)
        if receiver is None:
            return None
        return self._infer_php_receiver_type(
            receiver, cb, ctx, current_class, current_method
        )

    @staticmethod
    def _variable_name_text(node, cb: bytes) -> Optional[str]:
        """Strip the leading ``$`` from a ``variable_name`` node."""
        text = cb[node.start_byte:node.end_byte].decode('utf8', errors='replace').strip()
        if text.startswith('$'):
            text = text[1:]
        return text or None

    def _capture_promoted_properties(self, ctor_node, cb: bytes,
                                     ctx: 'PHPTraversalContext',
                                     class_name: str) -> None:
        """Extract ``__construct(private Foo $bar)`` pairs into
        ``ctx.class_properties[class_name]``. Silently skips untyped or
        non-promoted parameters.
        """
        props = ctx.class_properties.setdefault(class_name, {})
        for child in ctor_node.children:
            if child.type != 'formal_parameters':
                continue
            for param in child.children:
                if param.type not in ('property_promotion_parameter', 'simple_parameter'):
                    continue
                has_visibility = False
                prop_name: Optional[str] = None
                for sub in param.children:
                    if sub.type == 'visibility_modifier':
                        has_visibility = True
                    elif sub.type == 'variable_name':
                        prop_name = self._variable_name_text(sub, cb)
                type_name = self._extract_param_type(param, cb, ctx)
                if has_visibility and prop_name and type_name:
                    props[prop_name] = type_name

    def _bind_formal_params(self, func_node, locals_map: Dict[str, str],
                            arrays_map: Dict[str, str], cb: bytes,
                            ctx: 'PHPTraversalContext') -> None:
        """Bind typed formal parameters into the given scope maps.

        Variadic parameters (``Wallet ...$ws``) behave like arrays of
        ``Wallet``, so they are recorded as array element types rather
        than direct variable types.
        """
        for child in func_node.children:
            if child.type != 'formal_parameters':
                continue
            for param in child.children:
                if param.type not in ('simple_parameter', 'property_promotion_parameter',
                                      'variadic_parameter'):
                    continue
                var_name: Optional[str] = None
                for sub in param.children:
                    if sub.type == 'variable_name':
                        var_name = self._variable_name_text(sub, cb)
                        break
                if not var_name:
                    continue
                type_name = self._extract_param_type(param, cb, ctx)
                if not type_name:
                    continue
                if param.type == 'variadic_parameter':
                    arrays_map[var_name] = type_name
                    locals_map.pop(var_name, None)
                else:
                    locals_map[var_name] = type_name
                    arrays_map.pop(var_name, None)

    def _capture_param_types(self, func_node, cb: bytes,
                             ctx: 'PHPTraversalContext',
                             method_symbol_id: str) -> None:
        """Record typed formal parameters into ``ctx.local_types`` so
        ``$param->method()`` in the body resolves to its declared class.
        """
        self._bind_formal_params(
            func_node,
            ctx.local_types.setdefault(method_symbol_id, {}),
            ctx.array_element_types.setdefault(method_symbol_id, {}),
            cb,
            ctx,
        )

    def _capture_closure_params(self, closure_node, cb: bytes,
                                ctx: 'PHPTraversalContext',
                                scope_id: str) -> None:
        """Bind typed closure parameters into the closure's scoped copy
        of ``ctx.local_types`` / ``ctx.array_element_types``.
        """
        self._bind_formal_params(
            closure_node,
            ctx.local_types.setdefault(scope_id, {}),
            ctx.array_element_types.setdefault(scope_id, {}),
            cb,
            ctx,
        )

    def _infer_array_element_type(self, expr_node, cb: bytes,
                                  ctx: 'PHPTraversalContext',
                                  current_class: Optional[str] = None,
                                  current_method: Optional[str] = None) -> Optional[str]:
        """Best-effort static element type of an array expression.

        Only consistent array literals count: every element must be an
        unkeyed ``new Foo(...)`` of the same class. Anything mixed,
        keyed, spread, unknown, or empty returns ``None``.
        """
        if expr_node is None or expr_node.type != 'array_creation_expression':
            return None
        elements = []
        for child in expr_node.children:
            if child.type == 'array_element_initializer':
                named = [c for c in child.children if c.is_named]
                elements.append(named)
            elif child.is_named and child.type != 'comment':
                # Unexpected element shape (e.g. spread/unpacking) — bail.
                return None
        if not elements:
            return None
        inferred: Optional[str] = None
        for named in elements:
            # Keyed element (``'k' => v``) has two named children.
            if len(named) != 1:
                return None
            elem = named[0]
            if elem.type != 'object_creation_expression':
                return None
            elem_type = self._infer_php_receiver_type(
                elem, cb, ctx, current_class, current_method
            )
            if not elem_type:
                return None
            if inferred is None:
                inferred = elem_type
            elif inferred != elem_type:
                return None
        return inferred

    def _capture_foreach_bindings(self, foreach_node, cb: bytes,
                                  ctx: 'PHPTraversalContext',
                                  method_symbol_id: Optional[str],
                                  current_class: Optional[str] = None) -> None:
        """Bind ``foreach ($xs as $v)`` / ``foreach ($xs as $k => $v)``
        value variables to the known array element type of ``$xs``.

        Element types come from variadic parameters and consistent array
        literals. Unknown element types are left unbound (no guessing).
        """
        named = [
            c for c in foreach_node.children
            if c.is_named and c.type != 'comment'
        ]
        if len(named) < 3:
            return
        collection, target = named[0], named[1]

        scope_id = method_symbol_id or self._ensure_file_scope_symbol(ctx)
        element_type: Optional[str] = None
        if collection.type == 'variable_name':
            var = self._variable_name_text(collection, cb)
            if var:
                element_type = ctx.array_element_types.get(scope_id, {}).get(var)
        elif collection.type == 'array_creation_expression':
            element_type = self._infer_array_element_type(
                collection, cb, ctx, current_class, method_symbol_id
            )
        if not element_type:
            return

        value_node = target
        if target.type == 'pair':
            pair_named = [c for c in target.children if c.is_named]
            if len(pair_named) < 2:
                return
            value_node = pair_named[-1]
        if value_node.type == 'by_ref':
            for c in value_node.children:
                if c.type == 'variable_name':
                    value_node = c
                    break
        if value_node.type != 'variable_name':
            return
        var = self._variable_name_text(value_node, cb)
        if not var:
            return
        locals_map = ctx.local_types.setdefault(scope_id, {})
        locals_map[var] = element_type
        ctx.array_element_types.setdefault(scope_id, {}).pop(var, None)

    def _capture_class_property_types(self, class_node, cb: bytes,
                                      ctx: 'PHPTraversalContext',
                                      class_name: str) -> None:
        """Record typed ``property_declaration`` entries at class scope.

        Covers the legacy, non-promoted form ``private Foo $bar;`` so
        downstream ``$this->bar->baz()`` resolves to ``Foo.baz`` even
        when the project predates PHP 8.0 constructor promotion.
        Existing entries (e.g. set by promotion) are preserved — this
        method only fills in missing properties.
        """
        props = ctx.class_properties.setdefault(class_name, {})
        for child in class_node.children:
            if child.type != 'declaration_list':
                continue
            for member in child.children:
                if member.type != 'property_declaration':
                    continue
                type_name: Optional[str] = None
                for sub in member.children:
                    if sub.type in ('named_type', 'primitive_type', 'qualified_name',
                                    'optional_type', 'union_type', 'intersection_type'):
                        type_name = self._extract_type_name(sub, cb, ctx)
                        break
                if not type_name:
                    continue
                for sub in member.children:
                    if sub.type != 'property_element':
                        continue
                    for leaf in sub.children:
                        if leaf.type == 'variable_name':
                            prop_name = self._variable_name_text(leaf, cb)
                            if prop_name and prop_name not in props:
                                props[prop_name] = type_name

    def _capture_constructor_body_assignments(self, ctor_node, cb: bytes,
                                              ctx: 'PHPTraversalContext',
                                              class_name: str) -> None:
        """Record ``$this->prop = $param`` pairs inside a ctor body.

        Only typed formal parameters flow through. Opaque RHS
        expressions (factories, ternaries, chained calls) are ignored
        rather than guessed to avoid false-positive type links.
        """
        param_types: Dict[str, str] = {}
        body_node = None
        for child in ctor_node.children:
            if child.type == 'formal_parameters':
                for param in child.children:
                    if param.type not in ('simple_parameter', 'property_promotion_parameter'):
                        continue
                    var_name: Optional[str] = None
                    for sub in param.children:
                        if sub.type == 'variable_name':
                            var_name = self._variable_name_text(sub, cb)
                            break
                    type_name = self._extract_param_type(param, cb, ctx)
                    if var_name and type_name:
                        param_types[var_name] = type_name
            elif child.type == 'compound_statement':
                body_node = child

        if not body_node or not param_types:
            return

        props = ctx.class_properties.setdefault(class_name, {})
        for stmt in body_node.children:
            if stmt.type != 'expression_statement':
                continue
            for expr in stmt.children:
                if expr.type != 'assignment_expression':
                    continue
                named = [c for c in expr.children if c.is_named]
                if len(named) < 2:
                    continue
                lhs, rhs = named[0], named[-1]
                if lhs.type != 'member_access_expression' or rhs.type != 'variable_name':
                    continue
                base: Optional[str] = None
                prop: Optional[str] = None
                for leaf in lhs.children:
                    if leaf.type == 'variable_name' and base is None:
                        base = self._variable_name_text(leaf, cb)
                    elif leaf.type == 'name' and prop is None:
                        prop = cb[leaf.start_byte:leaf.end_byte].decode('utf8', errors='replace')
                if base != 'this' or not prop:
                    continue
                rhs_var = self._variable_name_text(rhs, cb)
                if not rhs_var:
                    continue
                type_name = param_types.get(rhs_var)
                if type_name and prop not in props:
                    props[prop] = type_name

    def _capture_local_type(self, assign_node, cb: bytes,
                            ctx: 'PHPTraversalContext',
                            method_symbol_id: Optional[str],
                            current_class: Optional[str] = None) -> None:
        """Record ``$x = new Foo()`` / ``$x = Foo::make()`` locals so
        later calls on ``$x`` can resolve to ``Foo``.
        """
        left = None
        right = None
        # assignment_expression is binary: first named child is LHS, last is RHS.
        named = [c for c in assign_node.children if c.is_named]
        if len(named) >= 2:
            left, right = named[0], named[-1]
        if left is None or right is None or left.type != 'variable_name':
            return
        var = self._variable_name_text(left, cb)
        if not var:
            return
        scope_id = method_symbol_id or self._ensure_file_scope_symbol(ctx)
        if right.type == 'array_creation_expression':
            elem_type = self._infer_array_element_type(
                right, cb, ctx, current_class, method_symbol_id
            )
            arrays_map = ctx.array_element_types.setdefault(scope_id, {})
            if elem_type:
                arrays_map[var] = elem_type
            else:
                arrays_map.pop(var, None)
            ctx.local_types.setdefault(scope_id, {}).pop(var, None)
            return
        type_name: Optional[str] = None
        if right.type == 'object_creation_expression':
            for child in right.children:
                if child.type in ('name', 'qualified_name'):
                    text = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
                    short = text.lstrip('\\').split('\\')[-1]
                    if short in ('self', 'static'):
                        type_name = current_class
                    else:
                        type_name = self._resolve_type_text(short, ctx)
                    break
        elif right.type == 'scoped_call_expression':
            for child in right.children:
                if child.type in ('name', 'qualified_name'):
                    text = cb[child.start_byte:child.end_byte].decode('utf8', errors='replace')
                    short = text.lstrip('\\').split('\\')[-1]
                    if short in ('self', 'static'):
                        type_name = current_class
                    else:
                        type_name = self._resolve_type_text(short, ctx)
                    break
            if type_name:
                method_node = right.child_by_field_name('name')
                method_name = _node_text(cb, method_node) if method_node is not None else None
                if method_name and not ctx.method_return_types.get((type_name, method_name)):
                    type_name = f"__chain__:{type_name}.{method_name}"
        elif right.type == 'member_access_expression':
            # ``$w = $this->wallet``: copy the property's declared/inferred type.
            type_name = self._infer_php_receiver_type(
                right, cb, ctx, current_class, method_symbol_id
            )
        elif right.type == 'member_call_expression' or right.type == 'nullsafe_member_call_expression':
            type_name = self._infer_php_receiver_type(
                right, cb, ctx, current_class, method_symbol_id
            )
        elif right.type == 'parenthesized_expression':
            for child in right.children:
                if child.is_named:
                    type_name = self._infer_php_receiver_type(
                        child, cb, ctx, current_class, method_symbol_id
                    )
                    break
        if type_name:
            ctx.local_types.setdefault(scope_id, {})[var] = type_name
            ctx.array_element_types.setdefault(scope_id, {}).pop(var, None)

    def _get_class_constant_reference_name(
        self,
        node,
        cb: bytes,
        current_class: Optional[str] = None,
        ctx: Optional['PHPTraversalContext'] = None,
    ) -> Optional[str]:
        """Return the class name for ``Foo::class`` expressions (other
        constants are variables, not class references).
        """
        names = [c for c in node.children if c.is_named]
        if len(names) < 2:
            return None
        const_name = _node_text(cb, names[-1]).strip()
        if const_name != 'class':
            return None
        scope_node = names[0]
        if scope_node.type == 'relative_scope':
            scope_text = _node_text(cb, scope_node).strip()
            if scope_text in ('self', 'static') and current_class:
                return current_class
            return None
        scope_text = _node_text(cb, scope_node).strip()
        if not scope_text:
            return None
        raw = scope_text.lstrip('\\')
        short = raw.split('\\')[-1]
        if ctx is not None and '\\' not in raw:
            short = ctx.import_aliases.get(short, short)
        return short

    def _ensure_file_scope_symbol(self, ctx: 'PHPTraversalContext') -> str:
        """Lazily create a file-scope pseudo-symbol for top-level calls.

        Keeps the symbols table free of ghost entries on files that do
        not actually have top-level activity.
        """
        if ctx.file_scope_symbol_id is not None:
            return ctx.file_scope_symbol_id
        symbol_id = self._create_symbol_id(ctx.file_path, FILE_SCOPE_NAME)
        ctx.symbols[symbol_id] = SymbolInfo(
            type="module", file=ctx.file_path,
            line=1, end_line=1,
            signature=f"<file scope {ctx.file_path}>",
            docstring=None,
        )
        ctx.symbol_lookup[FILE_SCOPE_NAME] = symbol_id
        ctx.file_scope_symbol_id = symbol_id
        return symbol_id

    @staticmethod
    def _register_call(ctx: 'PHPTraversalContext', caller: str, called: str):
        """Record a call edge.

        Intra-file: updates the target symbol's ``called_by`` list so the
        same-file lookup stays deterministic. Cross-file: queued as a
        ``pending_call`` so the builder can resolve it against the
        global index when populating the ``refs`` table.
        """
        if called in ctx.symbol_lookup:
            si = ctx.symbols[ctx.symbol_lookup[called]]
            if caller not in si.called_by:
                si.called_by.append(caller)
            ctx.pending_calls.append((caller, called))
            return
        for name, sid in ctx.symbol_lookup.items():
            if name.endswith(f".{called}"):
                si = ctx.symbols[sid]
                if caller not in si.called_by:
                    si.called_by.append(caller)
                ctx.pending_calls.append((caller, called))
                return
        # Unknown locally — defer entirely to the cross-file resolver.
        ctx.pending_calls.append((caller, called))


class PHPTraversalContext:
    """Context object for PHP single-pass traversal."""

    def __init__(self, content_bytes: bytes, file_path: str, symbols: Dict,
                 functions: List, classes: List, imports: List,
                 methods_list: List, traits: List, interfaces: List,
                 symbol_lookup: Dict):
        self.content_bytes = content_bytes
        self.file_path = file_path
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.methods_list = methods_list
        self.traits = traits
        self.interfaces = interfaces
        self.symbol_lookup = symbol_lookup
        self.namespace: Optional[str] = None
        self.pending_calls: List[Tuple[str, str]] = []
        # import_aliases[local_alias] = short original class name
        # (e.g. ``use App\Services\Billing as BillingService;``).
        self.import_aliases: Dict[str, str] = {}
        # function_aliases[local_alias] = original function name
        # (e.g. ``use function App\Helpers\charge as pay;``).
        self.function_aliases: Dict[str, str] = {}
        # Receiver-type resolution tables:
        #   class_properties[ClassName] = {prop_name: TypeName}
        #     populated from constructor promotion.
        #   local_types[method_symbol_id] = {var_name: TypeName}
        #     populated from ``$x = new Foo()`` / ``$x = Foo::y()``.
        #   file_scope_symbol_id: lazily created on the first top-level
        #     call so files without top-level activity stay clean.
        self.class_properties: Dict[str, Dict[str, str]] = {}
        self.local_types: Dict[str, Dict[str, str]] = {}
        # array_element_types[scope_id] = {var_name: ElementTypeName}
        # populated from variadic parameters and consistent array literals.
        self.array_element_types: Dict[str, Dict[str, str]] = {}
        # method_return_types[(Owner, method)] = ReturnTypeName
        self.method_return_types: Dict[Tuple[str, str], str] = {}
        # class_traits[ClassName] = [used trait names] (in declaration order)
        self.class_traits: Dict[str, List[str]] = {}
        # class_trait_aliases[ClassName] = {local_alias: (trait, original)}
        self.class_trait_aliases: Dict[str, Dict[str, Tuple[str, str]]] = {}
        # class_trait_insteadof[ClassName] = {method: (winner_trait, loser_trait)}
        self.class_trait_insteadof: Dict[str, Dict[str, Tuple[str, str]]] = {}
        # class_parents[ClassName] = parent class short name
        self.class_parents: Dict[str, str] = {}
        self.file_scope_symbol_id: Optional[str] = None
