"""
Python parsing strategy using AST - Optimized single-pass version.
"""

import ast
import inspect
import logging
import os
import threading
from typing import Dict, List, Tuple, Optional, Set
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo

logger = logging.getLogger(__name__)

# Synthetic caller for calls that live outside any function/method.
# Mirrors the PHP/TypeScript strategies so module-level edges resolve
# through the refs table instead of being dropped.
FILE_SCOPE_NAME = "__file_scope__"
CLASS_SCOPE_SUFFIX = "<class>"

# Type names that appear in annotations as wrappers or builtins and must
# not be mistaken for project classes.
# Type names that appear in annotations as wrappers or builtins and must
# not be mistaken for project classes.
_CLASS_BODY_CONTAINERS = tuple(
    t for t in (
        ast.If, ast.Try, getattr(ast, "TryStar", None),
        ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While,
        getattr(ast, "Match", None),
    ) if t is not None
)

_IGNORED_ANNOTATION_NAMES = frozenset({
    "Any", "Optional", "Union", "List", "Dict", "Tuple", "Set", "FrozenSet",
    "Callable", "Sequence", "Mapping", "MutableMapping", "MutableSequence",
    "Iterable", "Iterator", "Generator", "AsyncIterator", "AsyncIterable",
    "ClassVar", "Final", "Literal", "Type", "TypeVar", "Annotated",
    "ReadOnly", "Self",
    "str", "int", "float", "bool", "bytes", "bytearray", "complex", "object",
    "list", "dict", "set", "tuple", "frozenset", "type", "None",
})

_SEQ_CONTAINER_NAMES = frozenset({
    "list", "List", "Sequence", "MutableSequence", "Iterable", "Iterator",
    "Generator", "set", "Set", "frozenset", "FrozenSet", "tuple", "Tuple",
    "Collection", "Reversible", "deque", "Deque",
})

_DICT_CONTAINER_NAMES = frozenset({
    "dict", "Dict", "Mapping", "MutableMapping", "DefaultDict", "defaultdict",
    "OrderedDict", "ChainMap",
})


# Module-level cache of parsed import-target facts:
# (abs_path, mtime_ns, size) -> module facts dict.
_MODULE_FACTS_CACHE: Dict[Tuple[str, int, int], Dict[str, object]] = {}
_MODULE_FACTS_LOCK = threading.Lock()
_MODULE_FACTS_LIMIT = 256


def _expr_dotted_name(expr: ast.AST) -> Optional[str]:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _expr_dotted_name(expr.value)
        if base:
            return f"{base}.{expr.attr}"
    return None


def _plain_annotation_type(
    annotation: Optional[ast.AST],
) -> Optional[Tuple[str, Optional[str]]]:
    """Plain class type of an annotation (``Wallet`` / ``mod.Wallet``)."""
    if annotation is None:
        return None
    if isinstance(annotation, ast.Subscript):
        return None
    return _plain_return_annotation(annotation)


def _is_property_getter(node: ast.AST) -> bool:
    """True for ``@property`` / ``@cached_property`` getter definitions."""
    for dec in getattr(node, "decorator_list", None) or []:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = None
        if isinstance(target, ast.Name):
            name = target.id
        elif isinstance(target, ast.Attribute):
            name = target.attr
        if name in ("property", "cached_property"):
            return True
    return False


def _plain_return_annotation(
    annotation: Optional[ast.AST], _depth: int = 0
) -> Optional[Tuple[str, Optional[str]]]:
    """Return ``(class_name, module_qualifier)`` for a plain return annotation.

    Only a single class name (``-> Svc``), a dotted class (``-> models.Svc``)
    or a string form (``-> "Svc"``) qualifies. Generic wrappers such as
    ``Iterator[Svc]`` / ``Optional[Svc]`` are intentionally skipped because
    the returned value is not guaranteed to be an ``Svc`` instance.
    """
    if annotation is None or _depth > 4:
        return None
    if isinstance(annotation, ast.Name):
        if annotation.id in _IGNORED_ANNOTATION_NAMES:
            return None
        return annotation.id, None
    if isinstance(annotation, ast.Attribute):
        if annotation.attr in _IGNORED_ANNOTATION_NAMES:
            return None
        dotted = _expr_dotted_name(annotation)
        qualifier = dotted.rsplit(".", 1)[0] if dotted and "." in dotted else None
        return annotation.attr, qualifier
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        text = annotation.value.strip().strip("'\"")
        if not text:
            return None
        try:
            parsed = ast.parse(text, mode="eval").body
        except Exception:
            if "." in text:
                qualifier, text = text.rsplit(".", 1)
            else:
                qualifier = None
            if text and text.isidentifier() and text not in _IGNORED_ANNOTATION_NAMES:
                return text, qualifier
            return None
        return _plain_return_annotation(parsed, _depth + 1)
    return None


def _iter_top_level_statements(stmts: List[ast.stmt]):
    """Yield module-level statements, descending into control-flow blocks."""
    for stmt in stmts or []:
        yield stmt
        if isinstance(stmt, _CLASS_BODY_CONTAINERS):
            nested = list(getattr(stmt, "body", None) or [])
            nested.extend(getattr(stmt, "orelse", None) or [])
            nested.extend(getattr(stmt, "finalbody", None) or [])
            for handler in getattr(stmt, "handlers", None) or []:
                nested.extend(getattr(handler, "body", None) or [])
            for case in getattr(stmt, "cases", None) or []:
                nested.extend(getattr(case, "body", None) or [])
            yield from _iter_top_level_statements(nested)


def _iter_class_method_defs(body: List[ast.stmt]):
    """Yield method defs in a class body without descending into methods."""
    for stmt in body or []:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt
        elif isinstance(stmt, ast.ClassDef):
            continue
        elif isinstance(stmt, _CLASS_BODY_CONTAINERS):
            nested = list(getattr(stmt, "body", None) or [])
            nested.extend(getattr(stmt, "orelse", None) or [])
            nested.extend(getattr(stmt, "finalbody", None) or [])
            for handler in getattr(stmt, "handlers", None) or []:
                nested.extend(getattr(handler, "body", None) or [])
            for case in getattr(stmt, "cases", None) or []:
                nested.extend(getattr(case, "body", None) or [])
            yield from _iter_class_method_defs(nested)


def _empty_module_facts() -> Dict[str, object]:
    return {
        "classes": set(),
        "functions": set(),
        "returns": {},
        "method_returns": {},
        "attribute_types": {},
        "from_imports": {},
        "module_aliases": {},
        "star_imports": [],
        "all_names": None,
    }


def _literal_str_sequence(node) -> Optional[Set[str]]:
    """Return string literals from ``[...]``/``(...)``/``{...}``, else None."""
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    names: Set[str] = set()
    for element in node.elts:
        if isinstance(element, ast.Constant) and isinstance(element.value, str):
            names.add(element.value)
        else:
            return None
    return names


def _collect_module_facts(tree: ast.Module) -> Dict[str, object]:
    """Extract class names, plain return annotations, and imports from a module."""
    facts = _empty_module_facts()
    classes: Set[str] = facts["classes"]
    function_names: Set[str] = facts["functions"]
    returns: Dict[str, Tuple[str, Optional[str]]] = facts["returns"]
    method_returns: Dict[Tuple[str, str], Tuple[str, Optional[str]]] = facts["method_returns"]
    attribute_types: Dict[Tuple[str, str], Tuple[str, Optional[str]]] = facts["attribute_types"]
    from_imports: Dict[str, Tuple[str, str]] = facts["from_imports"]
    module_aliases: Dict[str, str] = facts["module_aliases"]
    star_imports: List[str] = facts["star_imports"]
    conflicts: Set[object] = set()
    all_names: Optional[Set[str]] = facts["all_names"]

    def _record(mapping, key, raw) -> None:
        if raw is None or key in conflicts:
            return
        if key in mapping:
            if mapping[key] != raw:
                mapping.pop(key, None)
                conflicts.add(key)
            return
        mapping[key] = raw

    for stmt in _iter_top_level_statements(getattr(tree, "body", None) or []):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function_names.add(stmt.name)
            _record(returns, stmt.name, _plain_return_annotation(stmt.returns))
        elif isinstance(stmt, ast.ClassDef):
            classes.add(stmt.name)
            for method in _iter_class_method_defs(stmt.body):
                _record(
                    method_returns,
                    (stmt.name, method.name),
                    _plain_return_annotation(method.returns),
                )
                if _is_property_getter(method):
                    _record(
                        attribute_types,
                        (stmt.name, method.name),
                        _plain_return_annotation(method.returns),
                    )
            for cls_stmt in stmt.body:
                if (
                    isinstance(cls_stmt, ast.AnnAssign)
                    and isinstance(cls_stmt.target, ast.Name)
                ):
                    _record(
                        attribute_types,
                        (stmt.name, cls_stmt.target.id),
                        _plain_annotation_type(cls_stmt.annotation),
                    )
            for method in _iter_class_method_defs(stmt.body):
                for inner in ast.walk(method):
                    if isinstance(inner, ast.AnnAssign) and isinstance(
                        inner.target, ast.Attribute
                    ) and isinstance(inner.target.value, ast.Name) and (
                        inner.target.value.id == "self"
                    ):
                        _record(
                            attribute_types,
                            (stmt.name, inner.target.attr),
                            _plain_annotation_type(inner.annotation),
                        )
                    elif isinstance(inner, ast.Assign):
                        value = inner.value
                        value_name = None
                        if isinstance(value, ast.Call) and isinstance(
                            value.func, ast.Name
                        ):
                            value_name = value.func.id
                        if value_name:
                            for target in inner.targets:
                                if (
                                    isinstance(target, ast.Attribute)
                                    and isinstance(target.value, ast.Name)
                                    and target.value.id == "self"
                                ):
                                    _record(
                                        attribute_types,
                                        (stmt.name, target.attr),
                                        (value_name, None),
                                    )
        elif isinstance(stmt, ast.ImportFrom):
            base = "." * (stmt.level or 0) + (stmt.module or "")
            for alias in stmt.names:
                if alias.name == "*":
                    # ``from pkg.mod import *``: every public name of the
                    # module enters this namespace. Keep the module path so
                    # bare calls can be attributed to that one module.
                    if base:
                        star_imports.append(base)
                    continue
                local = alias.asname or alias.name
                from_imports[local] = (base, alias.name)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname:
                    module_aliases[alias.asname] = alias.name
                else:
                    root = alias.name.split(".", 1)[0]
                    module_aliases.setdefault(root, root)
        elif isinstance(stmt, ast.Assign):
            # ``__all__ = ["a", "b"]``: only these names are exported by
            # ``from mod import *``. Ignore non-literal / dynamic forms.
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    values = _literal_str_sequence(stmt.value)
                    if values is not None:
                        all_names = set(values)
    facts["all_names"] = all_names
    return facts


def _parse_module_facts(source: str) -> Dict[str, object]:
    try:
        tree = ast.parse(source)
    except Exception:
        return _empty_module_facts()
    return _collect_module_facts(tree)


def _load_module_facts(path: str) -> Dict[str, object]:
    """Read and cache parsed facts for an imported module file."""
    abs_path = os.path.abspath(path)
    try:
        stat = os.stat(abs_path)
    except OSError:
        return _empty_module_facts()
    key = (abs_path, stat.st_mtime_ns, stat.st_size)
    with _MODULE_FACTS_LOCK:
        cached = _MODULE_FACTS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
            source = handle.read()
    except OSError:
        return _empty_module_facts()
    facts = _parse_module_facts(source)
    with _MODULE_FACTS_LOCK:
        if len(_MODULE_FACTS_CACHE) >= _MODULE_FACTS_LIMIT:
            _MODULE_FACTS_CACHE.clear()
        _MODULE_FACTS_CACHE[key] = facts
    return facts


def _current_project_root_hint() -> Optional[str]:
    """Best-effort project root for resolving imported module files.

    The strategy only receives the relative source path and content, so
    when it needs to read an imported module file it looks up the active
    project root from the request context or the index builder on the
    call stack.
    """
    try:
        from ...request_context import get_request_project_path

        path = get_request_project_path()
        if path and os.path.isdir(path):
            return path
    except Exception:
        pass
    frame = None
    try:
        frame = inspect.currentframe()
        depth = 0
        while frame is not None and depth < 256:
            owner = frame.f_locals.get("self")
            if (
                owner is not None
                and (
                    hasattr(owner, "strategy_factory")
                    or hasattr(owner, "index_builder")
                )
            ):
                candidate = getattr(owner, "project_path", None)
                if isinstance(candidate, str) and os.path.isdir(candidate):
                    return candidate
            frame = frame.f_back
            depth += 1
    except Exception:
        pass
    finally:
        frame = None
    return None


def _module_file_candidates(
    module_path: str, current_file: str, project_root: Optional[str]
) -> List[str]:
    """Return candidate filesystem paths for a (possibly relative) module path."""
    if not module_path:
        return []
    level = len(module_path) - len(module_path.lstrip("."))
    cleaned = module_path.lstrip(".").strip(".")
    relative = cleaned.replace(".", os.sep) if cleaned else ""
    normalized_file = (current_file or "").replace("\\", "/")
    bases: List[str] = []
    if level == 0:
        if project_root:
            bases.append(project_root)
            current_dir = os.path.dirname(normalized_file)
            if current_dir and not os.path.isabs(normalized_file):
                fallback = os.path.join(project_root, current_dir)
                if os.path.normpath(fallback) != os.path.normpath(project_root):
                    bases.append(fallback)
        elif normalized_file and os.path.isabs(normalized_file):
            bases.append(os.path.dirname(normalized_file))
    else:
        if project_root:
            base_dir = os.path.dirname(
                os.path.join(project_root, normalized_file)
            )
            for _ in range(level - 1):
                base_dir = os.path.dirname(base_dir)
            bases.append(base_dir)
        elif normalized_file and os.path.isabs(normalized_file):
            base_dir = os.path.dirname(normalized_file)
            for _ in range(level - 1):
                base_dir = os.path.dirname(base_dir)
            bases.append(base_dir)

    seen: Set[str] = set()
    candidates: List[str] = []
    for base in bases:
        if relative:
            paths = (
                relative + ".py",
                relative + ".pyi",
                os.path.join(relative, "__init__.py"),
            )
        else:
            paths = ("__init__.py",)
        for suffix in paths:
            candidate = os.path.normpath(os.path.join(base, suffix))
            if candidate not in seen:
                seen.add(candidate)
                candidates.append(candidate)
    return candidates


def _find_module_file(
    module_path: str, current_file: str, project_root: Optional[str]
) -> Optional[str]:
    for candidate in _module_file_candidates(module_path, current_file, project_root):
        if os.path.isfile(candidate):
            return candidate
    return None


class PythonParsingStrategy(ParsingStrategy):
    """Python-specific parsing strategy using Python's built-in AST - Single Pass Optimized."""

    def get_language_name(self) -> str:
        return "python"

    def get_supported_extensions(self) -> List[str]:
        return ['.py', '.pyw']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Python file using AST with single-pass optimization."""
        symbols = {}
        functions = []
        classes = []
        imports = []

        visitor = None
        try:
            tree = ast.parse(content)
            module_facts = _collect_module_facts(tree)
            # Single-pass visitor that handles everything at once
            visitor = SinglePassVisitor(
                symbols, functions, classes, imports, file_path,
                module_facts=module_facts,
            )
            visitor.visit(tree)
        except SyntaxError as e:
            # Keep the builder contract: an unparseable file must fail the
            # parse so reindex preserves the previous rows and returns False.
            logger.warning(f"Syntax error in Python file {file_path}: {e}")
            raise
        except Exception as e:
            logger.warning(f"Error parsing Python file {file_path}: {e}")

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(content.splitlines()),
            symbols={"functions": functions, "classes": classes},
            imports=imports
        )

        pending_calls = visitor.resolve_deferred_calls() if visitor is not None else []
        if pending_calls:
            file_info.pending_calls = pending_calls

        return symbols, file_info


class SinglePassVisitor(ast.NodeVisitor):
    """Single-pass AST visitor that extracts symbols and analyzes calls in one traversal."""

    def __init__(self, symbols: Dict[str, SymbolInfo], functions: List[str],
                 classes: List[str], imports: List[str], file_path: str,
                 module_facts: Optional[Dict[str, object]] = None):
        self.symbols = symbols
        self.functions = functions
        self.classes = classes
        self.imports = imports
        self.file_path = file_path

        # Context tracking for call analysis
        self.current_function_stack: List[str] = []
        self.current_class: Optional[str] = None
        self.current_class_bases: List[str] = []
        self.variable_type_stack: List[Dict[str, str]] = [{}]
        # Element type per variable whose annotation is a known container
        # (e.g. ``items: list[Money]`` / ``mapping: dict[str, Money]``).
        self.container_type_stack: List[Dict[str, Tuple[str, Optional[str], Optional[str]]]] = [{}]
        self.class_body_depth = 0

        # Symbol lookup index for O(1) access
        self.symbol_lookup: Dict[str, str] = {}  # name -> symbol_id mapping for fast lookups
        # Methods keyed by (class_name, method_name) so same-named methods
        # in different classes never overwrite each other.
        self.class_methods: Dict[Tuple[str, str], str] = {}
        self.registered_classes: Set[str] = set()
        self._method_decorator_kinds: Dict[str, str] = {}

        # Track processed nodes to avoid duplicates
        self.processed_nodes: Set[int] = set()
        # Deferred call relationships for forward references
        self.deferred_calls: List[Tuple[str, str]] = []
        # Per-class attribute types from `self.x = Cls()` / `self.x: Cls = ...`
        # (assigned in __init__ or class body, consumed in any method).
        self.class_attribute_types: Dict[str, str] = {}
        # Class attribute container types: class -> attr -> (kind, elem, value)
        self._all_class_container_types: Dict[str, Dict[str, Tuple[str, Optional[str], Optional[str]]]] = {}
        self._class_container_types: Dict[str, Tuple[str, Optional[str], Optional[str]]] = {}
        # Per-class attribute type tables shared across classes so
        # `other.field.method()` can resolve when `other`'s class declares
        # a typed attribute (`field: Svc` / `self.field = Cls()`).
        self._all_class_attribute_types: Dict[str, Dict[str, str]] = {}
        self._class_attribute_types: Dict[str, str] = {}

        # Import alias tracking
        self.symbol_aliases: Dict[str, str] = {}   # local name -> actual imported symbol
        self.module_aliases: Dict[str, str] = {}   # local name -> dotted module path
        self.module_paths: Set[str] = set()         # known dotted module paths
        # `from pkg import mod` local name -> dotted target ("pkg.mod").
        self.from_imports: Dict[str, str] = {}
        # Modules pulled in with ``from pkg.mod import *`` (dotted paths).
        self.star_import_modules: List[str] = []

        # Lazily materialized synthetic scope caller symbols
        self.file_scope_symbol_id: Optional[str] = None
        self._scope_short_names: Dict[str, str] = {}

        # Return-type inference from explicit annotations (module/class
        # functions in this file). Populated from `module_facts` collected
        # before the single pass so forward references resolve.
        facts = module_facts or _empty_module_facts()
        self._function_returns: Dict[str, Tuple[str, Optional[str]]] = dict(
            facts.get("returns") or {}
        )
        self._method_returns: Dict[Tuple[str, str], Tuple[str, Optional[str]]] = dict(
            facts.get("method_returns") or {}
        )
        self._imported_returns_cache: Dict[str, Dict[str, object]] = {}
        self._project_root_cache: Optional[str] = None
        self._project_root_resolved = False
        self._module_classes: Set[str] = set(facts.get("classes") or set())
        self._module_functions: Set[str] = set(facts.get("functions") or set())
        self._module_from_imports: Dict[str, Tuple[str, str]] = dict(
            facts.get("from_imports") or {}
        )
        self._module_star_imports: List[str] = list(
            facts.get("star_imports") or []
        )

    # ── Scope caller helpers ──────────────────────────────────────────

    def _ensure_scope_symbol(self, symbol_id: str, short_name: str) -> str:
        if symbol_id not in self.symbols:
            self.symbols[symbol_id] = SymbolInfo(
                type="module",
                file=self.file_path,
                line=1,
                end_line=1,
                signature=f"<scope {short_name}>",
                docstring=None,
            )
        return symbol_id

    def _ensure_file_scope_symbol(self) -> str:
        if self.file_scope_symbol_id is None:
            symbol_id = self._create_symbol_id(self.file_path, FILE_SCOPE_NAME)
            self._ensure_scope_symbol(symbol_id, FILE_SCOPE_NAME)
            self.symbol_lookup.setdefault(FILE_SCOPE_NAME, symbol_id)
            self.file_scope_symbol_id = symbol_id
        return self.file_scope_symbol_id

    def _class_scope_caller_id(self, class_name: str) -> str:
        short_name = f"{class_name}.{CLASS_SCOPE_SUFFIX}"
        symbol_id = self._create_symbol_id(self.file_path, short_name)
        self._scope_short_names[symbol_id] = short_name
        return symbol_id

    def _current_caller(self) -> str:
        if self.current_function_stack:
            caller = self.current_function_stack[-1]
            if caller in self._scope_short_names and caller not in self.symbols:
                self._ensure_scope_symbol(caller, self._scope_short_names[caller])
            return caller
        return self._ensure_file_scope_symbol()

    def _record_call(self, caller: str, called: Optional[str]) -> None:
        if not called:
            return
        self._register_call_relationship(caller, called)
        self.deferred_calls.append((caller, called))

    # ── Class / function definitions ──────────────────────────────────

    def visit_ClassDef(self, node: ast.ClassDef):
        """Visit class definition - extract symbol and analyze in single pass."""
        # Decorator and base expressions execute in the enclosing scope.
        for dec in getattr(node, "decorator_list", None) or []:
            self.visit(dec)
        bases: List[str] = []
        for base in node.bases or []:
            self.visit(base)
            base_name = self._base_name(base)
            if base_name:
                bases.append(base_name)

        class_name = node.name
        symbol_id = self._create_symbol_id(self.file_path, class_name)

        # Extract docstring
        docstring = ast.get_docstring(node)

        # Create symbol info
        symbol_info = SymbolInfo(
            type="class",
            file=self.file_path,
            line=self._start_line(node),
            end_line=getattr(node, 'end_lineno', None),
            signature=self._class_signature(node),
            docstring=docstring
        )

        # Store in symbols and lookup index
        self.symbols[symbol_id] = symbol_info
        self.symbol_lookup[class_name] = symbol_id
        self.classes.append(class_name)
        self.registered_classes.add(class_name)

        # Track class context for method processing
        old_class = self.current_class
        old_attr_types = self.class_attribute_types
        old_method_attr_types = self._class_attribute_types
        old_class_container = self._class_container_types
        old_bases = self.current_class_bases
        self.current_class = class_name
        self.class_attribute_types = {}
        self._class_attribute_types = self._all_class_attribute_types.setdefault(class_name, {})
        self._class_container_types = self._all_class_container_types.setdefault(class_name, {})
        self.current_class_bases = bases
        # Class-level annotated attributes (`BADGE: BadgeClass`) are visible
        # to every method, so capture them before visiting method bodies.
        for child in node.body:
            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                annotated = self._annotation_type_name(child.annotation)
                if annotated:
                    resolved_attr = self._resolve_class_alias(annotated)
                    self.class_attribute_types[child.target.id] = resolved_attr
                    self._class_attribute_types[child.target.id] = resolved_attr
                container = self._container_element_type(child.annotation)
                if container:
                    self._class_container_types[child.target.id] = container
        # ``@property def wallet(self) -> Wallet`` behaves like an attribute
        # whose value is the getter's annotated return type.
        for prop_node in self._iter_class_method_nodes(node.body):
            if not _is_property_getter(prop_node):
                continue
            parsed_ret = _plain_return_annotation(
                getattr(prop_node, "returns", None)
            )
            if not parsed_ret:
                continue
            resolved_prop = self._return_class_from_annotation(parsed_ret)
            if resolved_prop:
                self.class_attribute_types[prop_node.name] = resolved_prop
                self._class_attribute_types[prop_node.name] = resolved_prop

        method_nodes = []
        # First pass: register methods (including ones nested inside
        # control-flow blocks such as `if TYPE_CHECKING:`) so forward
        # references resolve.
        for child in self._iter_class_method_nodes(node.body):
            self._register_method(child, class_name)
            method_nodes.append(child)

        # Class-body expressions run in class-definition scope, not module scope.
        class_scope_id = self._class_scope_caller_id(class_name)
        self.current_function_stack.append(class_scope_id)
        self.variable_type_stack.append({})
        self.container_type_stack.append({})
        self.class_body_depth += 1
        try:
            for child in node.body:
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.visit(child)
        finally:
            self.class_body_depth -= 1
            self.container_type_stack.pop()
            self.variable_type_stack.pop()
            self.current_function_stack.pop()

        # Second pass: visit method bodies for call analysis
        for method_node in method_nodes:
            self._visit_registered_method(method_node, class_name)

        # Restore previous class context
        self.current_class = old_class
        self.class_attribute_types = old_attr_types
        self._class_attribute_types = old_method_attr_types
        self._class_container_types = old_class_container
        self.current_class_bases = old_bases

    def _class_signature(self, node: ast.ClassDef) -> str:
        """Render a class declaration signature including bases/keywords."""
        parts: List[str] = []
        for base in node.bases or []:
            try:
                parts.append(ast.unparse(base))
            except Exception:
                pass
        for kw in getattr(node, "keywords", None) or []:
            try:
                parts.append(ast.unparse(kw))
            except Exception:
                if getattr(kw, "arg", None):
                    parts.append(kw.arg)
        if parts:
            return f"class {node.name}({', '.join(parts)}):"
        return f"class {node.name}:"

    def _iter_class_method_nodes(self, body: List[ast.stmt]):
        """Yield method defs including ones inside class-body control flow.

        Methods guarded by ``if TYPE_CHECKING:`` / ``if True:`` / ``try:``
        still belong to the class, but must not descend into an already
        defined function body (those are nested functions, not methods).
        """
        methods: List[ast.AST] = []

        def walk(stmts):
            for stmt in stmts or []:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.append(stmt)
                elif isinstance(stmt, ast.ClassDef):
                    continue
                elif isinstance(stmt, _CLASS_BODY_CONTAINERS):
                    nested = list(getattr(stmt, "body", None) or [])
                    nested.extend(getattr(stmt, "orelse", None) or [])
                    nested.extend(getattr(stmt, "finalbody", None) or [])
                    for handler in getattr(stmt, "handlers", None) or []:
                        nested.extend(getattr(handler, "body", None) or [])
                    for case in getattr(stmt, "cases", None) or []:
                        nested.extend(getattr(case, "body", None) or [])
                    walk(nested)

        walk(body)
        return methods

    def _top_is_class_scope(self) -> bool:
        return bool(self.current_function_stack) and (
            self.current_function_stack[-1] in self._scope_short_names
        )

    def _base_name(self, base: ast.AST) -> Optional[str]:
        """Extract the rightmost class name from a base expression."""
        node = base
        while isinstance(node, ast.Subscript):
            node = node.value
        if isinstance(node, ast.Name):
            return self._resolve_class_alias(node.id)
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip().strip("'\"")
            if "." in text:
                text = text.rsplit(".", 1)[-1]
            if text.isidentifier():
                return self._resolve_class_alias(text)
        return None

    def visit_FunctionDef(self, node: ast.FunctionDef):
        """Visit function definition - extract symbol and track context."""
        self._process_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        """Visit async function definition - extract symbol and track context."""
        self._process_function(node)

    def _process_function(self, node):
        """Process both sync and async function definitions."""
        class_scope = self._top_is_class_scope()
        # Methods (including conditional class-body methods) are registered
        # and visited by ClassDef handling.
        if class_scope:
            return
        if self.current_class and not self.current_function_stack:
            return

        # Skip if already processed
        node_id = id(node)
        if node_id in self.processed_nodes:
            return
        self.processed_nodes.add(node_id)

        # Nested function (inside a module-level function or a method).
        if self.current_function_stack:
            self._process_nested_function(node)
            return

        func_name = node.name
        symbol_id = self._create_symbol_id(self.file_path, func_name)

        # Extract function signature and docstring
        signature = self._extract_function_signature(node)
        docstring = ast.get_docstring(node)

        # Create symbol info
        symbol_info = SymbolInfo(
            type="function",
            file=self.file_path,
            line=self._start_line(node),
            end_line=getattr(node, 'end_lineno', None),
            signature=signature,
            docstring=docstring
        )

        # Store in symbols and lookup index
        self.symbols[symbol_id] = symbol_info
        self.symbol_lookup[func_name] = symbol_id
        self.functions.append(func_name)

        # Decorators run in the enclosing scope, before the function body.
        for dec in getattr(node, "decorator_list", None) or []:
            self.visit(dec)

        # Track function context for call analysis
        function_id = self._create_symbol_id(self.file_path, func_name)
        param_types = self._collect_param_types(node)
        param_containers = self._collect_param_containers(node)
        self.variable_type_stack.append(param_types)
        self.container_type_stack.append(param_containers)
        self.current_function_stack.append(function_id)

        # Visit function body to analyze calls (decorators already visited)
        try:
            for child in node.body:
                self.visit(child)
        finally:
            # Pop function from stack
            self.current_function_stack.pop()
            self.container_type_stack.pop()
            self.variable_type_stack.pop()

    def _process_nested_function(self, node):
        """Register a function nested inside another function/method.

        Qualified as ``enclosing.qualname.name`` (e.g. ``a.helper`` or
        ``C.m.inner``) so same-named nested helpers in different functions
        never overwrite each other.
        """
        enclosing = self.current_function_stack[-1].split("::", 1)[-1]
        qualified = f"{enclosing}.{node.name}"
        symbol_id = self._create_symbol_id(self.file_path, qualified)

        signature = self._extract_function_signature(node)
        docstring = ast.get_docstring(node)
        self.symbols[symbol_id] = SymbolInfo(
            type="function",
            file=self.file_path,
            line=self._start_line(node),
            end_line=getattr(node, "end_lineno", None),
            signature=signature,
            docstring=docstring,
        )
        self.symbol_lookup[qualified] = symbol_id
        if qualified not in self.functions:
            self.functions.append(qualified)

        # Decorators evaluate in the enclosing function scope.
        for dec in getattr(node, "decorator_list", None) or []:
            self.visit(dec)

        param_types = self._collect_param_types(node)
        param_containers = self._collect_param_containers(node)
        self.variable_type_stack.append(param_types)
        self.container_type_stack.append(param_containers)
        self.current_function_stack.append(symbol_id)
        try:
            for child in node.body:
                self.visit(child)
        finally:
            self.current_function_stack.pop()
            self.container_type_stack.pop()
            self.variable_type_stack.pop()

    def _collect_param_types(self, node) -> Dict[str, str]:
        param_types: Dict[str, str] = {}
        args = getattr(node, "args", None)
        if args is None:
            return param_types
        all_args = (
            list(getattr(args, "posonlyargs", None) or [])
            + list(getattr(args, "args", None) or [])
            + list(getattr(args, "kwonlyargs", None) or [])
        )
        extra = [getattr(args, "vararg", None), getattr(args, "kwarg", None)]
        for arg in all_args + [a for a in extra if a is not None]:
            if arg.arg in ("self", "cls"):
                continue
            annotated = self._annotation_type_name(getattr(arg, "annotation", None))
            if annotated:
                param_types[arg.arg] = self._resolve_class_alias(annotated)
        return param_types

    def _collect_param_containers(self, node) -> Dict[str, Tuple[str, Optional[str], Optional[str]]]:
        """Element/key-value types for parameters annotated as containers."""
        containers: Dict[str, Tuple[str, Optional[str], Optional[str]]] = {}
        args = getattr(node, "args", None)
        if args is None:
            return containers
        all_args = (
            list(getattr(args, "posonlyargs", None) or [])
            + list(getattr(args, "args", None) or [])
            + list(getattr(args, "kwonlyargs", None) or [])
        )
        for arg in all_args:
            if arg.arg in ("self", "cls"):
                continue
            info = self._container_element_type(getattr(arg, "annotation", None))
            if info:
                containers[arg.arg] = info
        vararg = getattr(args, "vararg", None)
        if vararg is not None and vararg.arg not in ("self", "cls"):
            elem = self._annotation_type_name(getattr(vararg, "annotation", None))
            if elem:
                containers[vararg.arg] = (
                    "seq", self._resolve_class_alias(elem), None
                )
        kwarg = getattr(args, "kwarg", None)
        if kwarg is not None and kwarg.arg not in ("self", "cls"):
            value = self._annotation_type_name(getattr(kwarg, "annotation", None))
            if value:
                containers[kwarg.arg] = (
                    "dict", None, self._resolve_class_alias(value)
                )
        return containers

    # ── Assignments / annotations ─────────────────────────────────────

    def _infer_value_class(self, value: Optional[ast.AST]) -> Optional[str]:
        """Infer a receiver class for an assignment RHS.

        Evidence order: constructor call, known variable, known attribute,
        function/method call with an explicit return annotation, subscript
        on a typed container. Unknown expressions return ``None``.
        """
        if value is None:
            return None
        class_name = self._infer_class_name(value)
        if class_name:
            return class_name
        if isinstance(value, ast.Name):
            return self._current_var_types().get(value.id)
        if isinstance(value, ast.Attribute):
            return self._infer_attribute_qualifier(value)
        if isinstance(value, ast.Call):
            return self._infer_call_result_class(value)
        if isinstance(value, ast.Subscript):
            return self._infer_subscript_class(value)
        return None

    def _infer_subscript_class(self, value: ast.Subscript) -> Optional[str]:
        """Element/value class for ``name[...]`` where name is a typed container."""
        container = value.value
        info = None
        if isinstance(container, ast.Name):
            info = self._current_container_types().get(container.id)
        elif (
            isinstance(container, ast.Attribute)
            and isinstance(container.value, ast.Name)
            and container.value.id in ("self", "cls")
        ):
            info = self._class_container_types.get(container.attr)
        if not info:
            return None
        kind, first, second = info
        if kind == "dict":
            return second
        return first

    def visit_Assign(self, node: ast.Assign):
        """Track simple variable assignments to class instances."""
        class_name = self._infer_value_class(node.value)
        if class_name:
            class_name = self._resolve_class_alias(class_name)
            current_scope = self._current_var_types()
            for target in node.targets:
                if isinstance(target, ast.Name):
                    if self.class_body_depth > 0 and self.current_class:
                        self.class_attribute_types[target.id] = class_name
                        self._class_attribute_types[target.id] = class_name
                    else:
                        current_scope[target.id] = class_name
                elif (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    and self.current_class
                ):
                    if class_name:
                        self.class_attribute_types[target.attr] = class_name
                        self._class_attribute_types[target.attr] = class_name
                    container = (
                        self._current_container_types().get(node.value.id)
                        if isinstance(node.value, ast.Name)
                        else None
                    )
                    if container:
                        self._class_container_types[target.attr] = container
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        """Track annotated assignments that instantiate classes."""
        # Prefer the declared annotation over value inference.
        class_name = self._annotation_type_name(node.annotation)
        if not class_name:
            class_name = self._infer_value_class(node.value)
        if class_name:
            class_name = self._resolve_class_alias(class_name)
        if isinstance(node.target, ast.Name):
            container = self._container_element_type(node.annotation)
            if container:
                self._current_container_types()[node.target.id] = container
            if class_name:
                if self.class_body_depth > 0 and self.current_class:
                    self.class_attribute_types[node.target.id] = class_name
                    self._class_attribute_types[node.target.id] = class_name
                else:
                    self._current_var_types()[node.target.id] = class_name
        elif (
            isinstance(node.target, ast.Attribute)
            and isinstance(node.target.value, ast.Name)
            and node.target.value.id == "self"
            and class_name
        ):
            self.class_attribute_types[node.target.attr] = class_name
            self._class_attribute_types[node.target.attr] = class_name
        self.generic_visit(node)

    def _annotation_type_name(self, annotation: Optional[ast.AST], _depth: int = 0) -> Optional[str]:
        """Return the class name from a type annotation.

        Unwraps Subscript (``Optional[User]`` / ``list[User]``), tuple
        slices, PEP 604 unions and string forward references.
        """
        if annotation is None or _depth > 8:
            return None
        if isinstance(annotation, ast.Name):
            if annotation.id in _IGNORED_ANNOTATION_NAMES:
                return None
            return annotation.id
        if isinstance(annotation, ast.Attribute):
            if annotation.attr in _IGNORED_ANNOTATION_NAMES:
                return None
            return annotation.attr
        if isinstance(annotation, ast.Subscript):
            return self._annotation_type_name(annotation.slice, _depth + 1)
        index_cls = getattr(ast, "Index", None)
        if index_cls is not None and isinstance(annotation, index_cls):
            return self._annotation_type_name(annotation.value, _depth + 1)
        if isinstance(annotation, ast.Tuple):
            for elt in reversed(annotation.elts):
                name = self._annotation_type_name(elt, _depth + 1)
                if name:
                    return name
            return None
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            return (
                self._annotation_type_name(annotation.left, _depth + 1)
                or self._annotation_type_name(annotation.right, _depth + 1)
            )
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            # Forward reference string annotation: `"Cls"`, `"mod.Cls"` or
            # `"Optional[Cls]"`.
            text = annotation.value.strip().strip("'\"")
            if not text:
                return None
            try:
                parsed = ast.parse(text, mode="eval").body
            except Exception:
                if "." in text:
                    text = text.rsplit(".", 1)[-1]
                if text and text.isidentifier() and text not in _IGNORED_ANNOTATION_NAMES:
                    return text
                return None
            return self._annotation_type_name(parsed, _depth + 1)
        return None

    def _current_var_types(self) -> Dict[str, str]:
        return self.variable_type_stack[-1]

    def _current_container_types(self) -> Dict[str, Tuple[str, Optional[str], Optional[str]]]:
        return self.container_type_stack[-1]

    def _container_element_type(
        self, annotation: Optional[ast.AST], _depth: int = 0
    ) -> Optional[Tuple[str, Optional[str], Optional[str]]]:
        """Return ``(kind, element, value)`` for a container annotation.

        ``kind`` is ``"seq"`` (element type in slot 2) or ``"dict"``
        (value type in slot 3). Only annotations wrapping a single known
        class qualify; unknown or mixed generics return ``None``.
        """
        if annotation is None or _depth > 4:
            return None
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            text = annotation.value.strip().strip("'\"")
            if not text:
                return None
            try:
                parsed = ast.parse(text, mode="eval").body
            except Exception:
                return None
            return self._container_element_type(parsed, _depth + 1)
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            # PEP 604 union: `list[Wallet] | None` -> container of the
            # non-None side only when the union names None/NoneType.
            left = self._container_element_type(annotation.left, _depth + 1)
            right = self._container_element_type(annotation.right, _depth + 1)
            if left and right and left != right:
                return None
            if left and self._is_none_annotation(annotation.right):
                return left
            if right and self._is_none_annotation(annotation.left):
                return right
            return left if left == right else None
        if isinstance(annotation, ast.Subscript):
            base = annotation.value
            if isinstance(base, ast.Name):
                name = base.id
            elif isinstance(base, ast.Attribute):
                name = base.attr
            else:
                return None
            slice_node = annotation.slice
            if name in _DICT_CONTAINER_NAMES:
                if not isinstance(slice_node, ast.Tuple) or len(slice_node.elts) != 2:
                    return None
                value = self._annotation_type_name(slice_node.elts[1])
                if value:
                    return ("dict", None, self._resolve_class_alias(value))
                return None
            if name in _SEQ_CONTAINER_NAMES:
                if isinstance(slice_node, ast.Tuple):
                    types: Set[str] = set()
                    for elt in slice_node.elts:
                        if isinstance(elt, ast.Constant) and elt.value is Ellipsis:
                            continue
                        elem = self._annotation_type_name(elt)
                        if elem:
                            types.add(self._resolve_class_alias(elem))
                    if len(types) == 1:
                        return ("seq", next(iter(types)), None)
                    return None
                elem = self._annotation_type_name(slice_node)
                if elem:
                    return ("seq", self._resolve_class_alias(elem), None)
                return None
        return None

    @staticmethod
    def _is_none_annotation(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant) and node.value is None:
            return True
        return isinstance(node, ast.Name) and node.id == "None"

    def _iterable_element_info(
        self, iterable: Optional[ast.AST]
    ) -> Optional[Tuple[str, Optional[str], Optional[str]]]:
        """Describe ``(kind, element, value)`` yielded by a ``for`` iterable."""
        if iterable is None:
            return None
        if isinstance(iterable, ast.Name):
            return self._current_container_types().get(iterable.id)
        if (
            isinstance(iterable, ast.Attribute)
            and isinstance(iterable.value, ast.Name)
            and iterable.value.id in ("self", "cls")
        ):
            return self._class_container_types.get(iterable.attr)
        if isinstance(iterable, ast.BoolOp) and isinstance(iterable.op, ast.Or):
            # `for w in ws or []`: element type of the truthy-typed operand.
            info = None
            for value in iterable.values:
                candidate = self._iterable_element_info(value)
                if candidate is None:
                    continue
                if info is not None and candidate != info:
                    return None
                info = candidate
            return info
        if isinstance(iterable, ast.Call):
            func = iterable.func
            if isinstance(func, ast.Name) and func.id in (
                "enumerate", "reversed", "sorted", "iter", "list",
                "tuple", "set", "frozenset",
            ):
                if iterable.args:
                    return self._iterable_element_info(iterable.args[0])
            if isinstance(func, ast.Attribute) and func.attr in ("items", "values"):
                info = None
                if isinstance(func.value, ast.Name):
                    info = self._current_container_types().get(func.value.id)
                elif (
                    isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id in ("self", "cls")
                ):
                    info = self._class_container_types.get(func.value.attr)
                elif isinstance(func.value, ast.BoolOp) and isinstance(func.value.op, ast.Or):
                    # `(m or {}).items()`: dict of the truthy-typed operand.
                    for operand in func.value.values:
                        candidate = self._iterable_element_info(operand)
                        if candidate is not None and candidate[0] == "dict":
                            info = candidate
                            break
                if info and info[0] == "dict":
                    return ("seq", info[2], None) if func.attr == "values" else ("items", None, info[2])
            return None
        if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
            types: Set[str] = set()
            for elt in iterable.elts:
                inferred = self._infer_value_class(elt)
                if not inferred:
                    return None
                types.add(self._resolve_class_alias(inferred))
            if len(types) == 1:
                return ("seq", next(iter(types)), None)
            return None
        return None

    def _bind_target(
        self,
        target: ast.AST,
        info: Optional[Tuple[str, Optional[str], Optional[str]]],
        saved: Dict[str, Optional[str]],
        saved_containers: Dict[str, object],
    ) -> None:
        """Bind a with/for target name to the inferred class type."""
        if info is None:
            return
        kind, elem, value = info
        if isinstance(target, ast.Name):
            if kind == "dict":
                # Iterating a mapping directly yields keys; they are not
                # the tracked value class, so do not bind a receiver type.
                return
            target_class = elem
            if target_class:
                saved.setdefault(target.id, self._current_var_types().get(target.id))
                self._current_var_types()[target.id] = target_class
                saved_containers.setdefault(
                    target.id, self._current_container_types().get(target.id)
                )
                if target.id in self._current_container_types():
                    del self._current_container_types()[target.id]
        elif isinstance(target, ast.Tuple) and len(target.elts) == 2:
            # `for k, v in mapping.items()` -> v gets the value type;
            # `for i, m in enumerate(items)` -> m gets the element type.
            second = target.elts[1]
            if isinstance(second, ast.Name):
                target_class = value if kind == "items" else elem
                if target_class:
                    saved.setdefault(second.id, self._current_var_types().get(second.id))
                    self._current_var_types()[second.id] = target_class
                    saved_containers.setdefault(
                        second.id, self._current_container_types().get(second.id)
                    )
                    if second.id in self._current_container_types():
                        del self._current_container_types()[second.id]

    def _restore_bindings(
        self,
        saved: Dict[str, Optional[str]],
        saved_containers: Dict[str, object],
    ) -> None:
        current = self._current_var_types()
        for name, prev in saved.items():
            if prev is None:
                current.pop(name, None)
            else:
                current[name] = prev
        containers = self._current_container_types()
        for name, prev in saved_containers.items():
            if prev is None:
                containers.pop(name, None)
            else:
                containers[name] = prev

    def _visit_with(self, node) -> None:
        saved: Dict[str, Optional[str]] = {}
        saved_containers: Dict[str, object] = {}
        try:
            for item in getattr(node, "items", None) or []:
                expr = getattr(item, "context_expr", None)
                target = getattr(item, "optional_vars", None)
                if target is not None:
                    inferred = self._infer_value_class(expr)
                    # A context manager's target is the __enter__ result when
                    # it is annotated (`with Box() as w` -> Wallet); otherwise
                    # fall back to the manager class itself.
                    entered = None
                    if inferred:
                        entered = self._return_type_for_method(inferred, "__enter__")
                    if entered:
                        inferred = entered
                    if inferred:
                        self._bind_target(
                            target,
                            ("seq", self._resolve_class_alias(inferred), None),
                            saved,
                            saved_containers,
                        )
            self.generic_visit(node)
        finally:
            self._restore_bindings(saved, saved_containers)

    def visit_With(self, node: ast.With):
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith):
        self._visit_with(node)

    def _narrow_class_for_expr(self, expr: Optional[ast.AST]) -> Optional[str]:
        """Resolve a class expression used in ``isinstance``/match patterns.

        Only a single known class name (or dotted attribute) qualifies;
        tuples, unions and unknown names return ``None`` so narrowing never
        guesses a receiver type.
        """
        local_name: Optional[str] = None
        if isinstance(expr, ast.Name):
            local_name = expr.id
            name = self._resolve_class_alias(local_name) or local_name
        elif isinstance(expr, ast.Attribute):
            name = expr.attr
        else:
            return None
        if not name or name in _IGNORED_ANNOTATION_NAMES:
            return None
        if self._has_class_evidence(name):
            return name
        if (
            local_name
            and local_name != name
            and self._has_class_evidence(local_name)
        ):
            return name
        return None

    def _bind_narrowed_type(
        self,
        name: str,
        class_name: str,
        saved: Dict[str, Optional[str]],
        saved_containers: Dict[str, object],
    ) -> None:
        """Bind ``name`` to ``class_name`` for a guarded body/arm."""
        if not name or not class_name:
            return
        saved.setdefault(name, self._current_var_types().get(name))
        self._current_var_types()[name] = class_name
        containers = self._current_container_types()
        saved_containers.setdefault(name, containers.get(name))
        containers.pop(name, None)

    def _isinstance_narrowing(
        self, test: Optional[ast.AST]
    ) -> Optional[Tuple[str, str]]:
        """Return ``(variable, class_name)`` for ``isinstance(x, Class)``."""
        if not isinstance(test, ast.Call):
            return None
        func = test.func
        if not (isinstance(func, ast.Name) and func.id == "isinstance"):
            return None
        if len(test.args) != 2 or test.keywords:
            return None
        target, class_expr = test.args
        if not isinstance(target, ast.Name):
            return None
        class_name = self._narrow_class_for_expr(class_expr)
        if not class_name:
            return None
        return target.id, class_name

    def visit_If(self, node: ast.If):
        """Narrow ``isinstance(x, Class)`` receivers inside the ``if`` body."""
        self.visit(node.test)
        narrowing = self._isinstance_narrowing(node.test)
        saved: Dict[str, Optional[str]] = {}
        saved_containers: Dict[str, object] = {}
        try:
            if narrowing is not None:
                self._bind_narrowed_type(
                    narrowing[0], narrowing[1], saved, saved_containers
                )
            for child in node.body:
                self.visit(child)
        finally:
            self._restore_bindings(saved, saved_containers)
        for child in node.orelse or []:
            self.visit(child)

    def _match_class_pattern_name(self, pattern: Optional[ast.AST]) -> Optional[str]:
        """Class matched by a top-level class pattern (through ``as``)."""
        if isinstance(pattern, ast.MatchClass):
            return self._narrow_class_for_expr(pattern.cls)
        if isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
            return self._match_class_pattern_name(pattern.pattern)
        return None

    def _match_pattern_bindings(self, pattern: Optional[ast.AST], bindings: Dict[str, str]) -> None:
        """Collect ``name -> class`` bindings from nested ``as`` class patterns."""
        if isinstance(pattern, ast.MatchClass):
            for sub in list(pattern.patterns or []) + list(pattern.kwd_patterns or []):
                self._match_pattern_bindings(sub, bindings)
        elif isinstance(pattern, ast.MatchAs):
            if pattern.pattern is not None:
                self._match_pattern_bindings(pattern.pattern, bindings)
                if pattern.name:
                    class_name = self._match_class_pattern_name(pattern.pattern)
                    if class_name:
                        bindings[pattern.name] = class_name
        elif isinstance(pattern, ast.MatchSequence):
            for sub in pattern.patterns or []:
                self._match_pattern_bindings(sub, bindings)
        elif isinstance(pattern, ast.MatchMapping):
            for sub in pattern.patterns or []:
                self._match_pattern_bindings(sub, bindings)
        elif isinstance(pattern, ast.MatchOr):
            merged: Optional[Dict[str, str]] = None
            for alternative in pattern.patterns or []:
                alt_bindings: Dict[str, str] = {}
                self._match_pattern_bindings(alternative, alt_bindings)
                if merged is None:
                    merged = alt_bindings
                else:
                    merged = {
                        name: class_name
                        for name, class_name in merged.items()
                        if alt_bindings.get(name) == class_name
                    }
            if merged:
                bindings.update(merged)

    def visit_Match(self, node: ast.Match):
        """Narrow match-subject / ``as`` bindings inside each case arm."""
        self.visit(node.subject)
        subject_name = node.subject.id if isinstance(node.subject, ast.Name) else None
        for case in node.cases or []:
            saved: Dict[str, Optional[str]] = {}
            saved_containers: Dict[str, object] = {}
            try:
                bindings: Dict[str, str] = {}
                self._match_pattern_bindings(case.pattern, bindings)
                subject_class = self._match_class_pattern_name(case.pattern)
                if subject_name and subject_class:
                    bindings.setdefault(subject_name, subject_class)
                for name, class_name in bindings.items():
                    self._bind_narrowed_type(
                        name, class_name, saved, saved_containers
                    )
                guard = getattr(case, "guard", None)
                if guard is not None:
                    self.visit(guard)
                for child in case.body or []:
                    self.visit(child)
            finally:
                self._restore_bindings(saved, saved_containers)

    def _visit_for(self, node) -> None:
        saved: Dict[str, Optional[str]] = {}
        saved_containers: Dict[str, object] = {}
        try:
            info = self._iterable_element_info(getattr(node, "iter", None))
            if node.target is not None:
                self._bind_target(node.target, info, saved, saved_containers)
            self.generic_visit(node)
        finally:
            self._restore_bindings(saved, saved_containers)

    def visit_For(self, node: ast.For):
        self._visit_for(node)

    def visit_AsyncFor(self, node: ast.AsyncFor):
        self._visit_for(node)

    def _visit_comprehension(self, node) -> None:
        """Bind comprehension targets (`[m.charge() for m in items]`)."""
        saved: Dict[str, Optional[str]] = {}
        saved_containers: Dict[str, object] = {}
        try:
            for generator in getattr(node, "generators", None) or []:
                info = self._iterable_element_info(getattr(generator, "iter", None))
                if info is not None and generator.target is not None:
                    self._bind_target(generator.target, info, saved, saved_containers)
                if getattr(generator, "iter", None) is not None:
                    self.visit(generator.iter)
                for condition in getattr(generator, "ifs", None) or []:
                    self.visit(condition)
            elt = getattr(node, "elt", None)
            if elt is not None:
                self.visit(elt)
            key = getattr(node, "key", None)
            if key is not None:
                self.visit(key)
            value = getattr(node, "value", None)
            if value is not None:
                self.visit(value)
        except Exception:
            pass
        finally:
            self._restore_bindings(saved, saved_containers)

    def visit_ListComp(self, node: ast.ListComp):
        self._visit_comprehension(node)

    def visit_SetComp(self, node: ast.SetComp):
        self._visit_comprehension(node)

    def visit_GeneratorExp(self, node: ast.GeneratorExp):
        self._visit_comprehension(node)

    def visit_DictComp(self, node: ast.DictComp):
        self._visit_comprehension(node)

    def visit_NamedExpr(self, node: ast.NamedExpr):
        """Walrus assignment `if (m := Money()): m.charge()`."""
        try:
            inferred = self._infer_value_class(getattr(node, "value", None))
            target = getattr(node, "target", None)
            if inferred and isinstance(target, ast.Name):
                self._current_var_types()[target.id] = self._resolve_class_alias(inferred)
        except Exception:
            pass
        self.generic_visit(node)

    def _infer_class_name(self, value: Optional[ast.AST]) -> Optional[str]:
        """Infer a constructor class name from a call expression.

        Only calls whose callee looks like a class (uppercase name or a
        known class symbol) are treated as instantiations, so factory
        calls like ``container.resolve()`` do not invent a class named
        ``resolve``.
        """
        if isinstance(value, ast.Call):
            func = value.func
            if isinstance(func, ast.Name):
                name = self._resolve_class_alias(func.id)
                if self._looks_like_class(name):
                    return name
            elif isinstance(func, ast.Attribute):
                attr = func.attr
                if self._looks_like_class(attr):
                    return attr
        return None

    def _looks_like_class(self, name: Optional[str]) -> bool:
        if not name:
            return False
        if name in self.registered_classes:
            return True
        symbol_id = self.symbol_lookup.get(name)
        if symbol_id:
            info = self.symbols.get(symbol_id)
            if info is not None and info.type == "class":
                return True
        stripped = name.lstrip("_")
        return bool(stripped) and stripped[0].isupper()

    # ── Return-type inference ─────────────────────────────────────────

    def _project_root(self) -> Optional[str]:
        if not self._project_root_resolved:
            self._project_root_cache = _current_project_root_hint()
            self._project_root_resolved = True
        return self._project_root_cache

    def _module_facts_for(self, module_path: str) -> Dict[str, object]:
        """Facts for an imported module, or empty facts when unresolvable."""
        cached = self._imported_returns_cache.get(module_path)
        if cached is not None:
            return cached
        path = _find_module_file(module_path, self.file_path, self._project_root())
        facts = _load_module_facts(path) if path else _empty_module_facts()
        self._imported_returns_cache[module_path] = facts
        return facts

    def _has_class_evidence(self, class_name: Optional[str]) -> bool:
        if not class_name:
            return False
        if class_name in self._module_classes or class_name in self.registered_classes:
            return True
        symbol_id = self.symbol_lookup.get(class_name)
        info = self.symbols.get(symbol_id) if symbol_id else None
        if info is not None and info.type == "class":
            return True
        return (
            class_name in self.symbol_aliases
            or class_name in self.from_imports
            or class_name in self._module_from_imports
        )

    def _has_import_evidence(self, class_name: Optional[str], facts: Dict[str, object]) -> bool:
        if not class_name:
            return False
        if class_name in (facts.get("classes") or set()):
            return True
        for original in (facts.get("from_imports") or {}).values():
            if original[1] == class_name:
                return True
        return class_name in (facts.get("from_imports") or {})

    def _return_class_from_annotation(
        self,
        parsed: Optional[Tuple[str, Optional[str]]],
        facts: Optional[Dict[str, object]] = None,
    ) -> Optional[str]:
        """Validate a plain return annotation against known classes."""
        if not parsed:
            return None
        class_name, qualifier = parsed
        if facts is not None:
            imported = facts.get("from_imports") or {}
            if class_name in imported:
                # ``from models import Svc as S; def make() -> S`` — map
                # the module-local alias back to the real class name.
                class_name = imported[class_name][1]
            resolved = self._resolve_class_alias(class_name) or class_name
            if qualifier:
                module_aliases = facts.get("module_aliases") or {}
                root = qualifier.split(".", 1)[0]
                if (
                    root not in module_aliases
                    and root not in imported
                    and module_aliases.get(root) != qualifier
                ):
                    if not self._has_import_evidence(resolved, facts):
                        return None
            if not self._has_import_evidence(class_name, facts) and not self._has_import_evidence(resolved, facts):
                return None
            return resolved
        resolved = self._resolve_class_alias(class_name) or class_name
        if not self._has_class_evidence(resolved):
            return None
        return resolved

    def _return_type_for_function_name(self, name: str) -> Optional[str]:
        """Return the inferred return class for a direct function call."""
        if not name:
            return None
        if name in self._function_returns:
            return self._return_class_from_annotation(self._function_returns[name])
        imported = self._module_from_imports.get(name)
        if imported:
            base, original = imported
            facts = self._module_facts_for(base)
            raw = (facts.get("returns") or {}).get(original)
            return self._return_class_from_annotation(raw, facts)
        return None

    def _imported_class_facts(
        self, class_name: Optional[str]
    ) -> Optional[Tuple[Dict[str, object], str]]:
        """Facts of the module that defines an imported class, if known."""
        if not class_name:
            return None
        imported = self._module_from_imports.get(class_name)
        if not imported:
            return None
        base, original = imported
        facts = self._module_facts_for(base)
        if original in (facts.get("classes") or set()):
            return facts, original
        parent = base.rsplit(".", 1)[0] if "." in base else ""
        if parent:
            parent_facts = self._module_facts_for(parent)
            if original in (parent_facts.get("classes") or set()):
                return parent_facts, original
        return None

    def _return_type_for_method(self, owner: Optional[str], method: str) -> Optional[str]:
        """Return the inferred return class for a method on a known class."""
        if not owner or not method:
            return None
        parsed = self._method_returns.get((owner, method))
        if parsed:
            return self._return_class_from_annotation(parsed)
        if owner in self.symbol_aliases:
            owner = self._resolve_class_alias(owner) or owner
            parsed = self._method_returns.get((owner, method))
            if parsed:
                return self._return_class_from_annotation(parsed)
        imported = self._imported_class_facts(owner)
        if imported:
            facts, original = imported
            raw = (facts.get("method_returns") or {}).get((original, method))
            return self._return_class_from_annotation(raw, facts)
        return None

    def _imported_attribute_type(
        self, class_name: Optional[str], attr: str
    ) -> Optional[str]:
        """Declared type of ``attr`` on an imported class."""
        imported = self._imported_class_facts(class_name)
        if not imported:
            return None
        facts, original = imported
        raw = (facts.get("attribute_types") or {}).get((original, attr))
        resolved = self._return_class_from_annotation(raw, facts)
        if resolved:
            return self._resolve_class_alias(resolved) or resolved
        return None

    def _infer_call_result_class(self, value: ast.AST) -> Optional[str]:
        """Infer a receiver class from a call whose callee has a return annotation.

        Only explicit plain return annotations on same-file functions (or
        methods of known receivers) and functions imported from another
        source file are used. Unknown callees return ``None`` so the
        existing unknown-receiver guard still suppresses bare method names.
        """
        if not isinstance(value, ast.Call):
            return None
        func = value.func
        if isinstance(func, ast.Name):
            if func.id == "cast" and len(value.args) >= 1 and not value.keywords:
                # ``w = cast(Wallet, x)``: typing.cast returns its type arg.
                return self._narrow_class_for_expr(value.args[0])
            return self._return_type_for_function_name(func.id)
        if isinstance(func, ast.Attribute):
            if func.attr == "cast" and len(value.args) >= 1 and not value.keywords:
                # ``w = typing.cast(Wallet, x)`` / ``mod.cast(Wallet, x)``.
                return self._narrow_class_for_expr(value.args[0])
            if isinstance(func.value, ast.Name):
                rid = func.value.id
                if rid in ("self", "cls") and self.current_class:
                    return self._return_type_for_method(self.current_class, func.attr)
                # `App.make().pay()`: static/classmethod call on a known
                # class name resolves through the method's return annotation.
                resolved_owner = self._resolve_class_alias(rid) or rid
                if self._looks_like_class(resolved_owner):
                    returned = self._return_type_for_method(
                        resolved_owner, func.attr
                    )
                    if returned:
                        return returned
                if rid in self.module_aliases:
                    facts = self._module_facts_for(self.module_aliases[rid])
                    raw = (facts.get("returns") or {}).get(func.attr)
                    return self._return_class_from_annotation(raw, facts)
                if rid in self.from_imports:
                    target = self.from_imports[rid].lstrip(".")
                    facts = self._module_facts_for(target)
                    raw = (facts.get("returns") or {}).get(func.attr)
                    if raw:
                        return self._return_class_from_annotation(raw, facts)
                    parent = target.rsplit(".", 1)[0] if "." in target else ""
                    if parent:
                        facts = self._module_facts_for(parent)
                        raw = (facts.get("returns") or {}).get(func.attr)
                        return self._return_class_from_annotation(raw, facts)
                owner = self._infer_attribute_qualifier(func.value)
                if owner:
                    return self._return_type_for_method(
                        self._resolve_class_alias(owner) or owner, func.attr
                    )
            elif isinstance(func.value, ast.Attribute):
                owner = self._infer_attribute_qualifier(func.value)
                if owner:
                    return self._return_type_for_method(
                        self._resolve_class_alias(owner) or owner, func.attr
                    )
        return None

    # ── Methods ───────────────────────────────────────────────────────

    def _decorator_kind(self, node) -> str:
        """Classify a method definition by decorator kind."""
        for dec in getattr(node, "decorator_list", None) or []:
            target = dec.func if isinstance(dec, ast.Call) else dec
            name = None
            if isinstance(target, ast.Name):
                name = target.id
            elif isinstance(target, ast.Attribute):
                name = target.attr
            if name in ("setter", "deleter"):
                return "accessor"
            if name == "overload":
                return "overload"
        return "primary"

    def _register_method(self, node: ast.FunctionDef, class_name: str):
        """Register a method symbol without visiting its body."""
        method_name = f"{class_name}.{node.name}"
        method_symbol_id = self._create_symbol_id(self.file_path, method_name)
        new_kind = self._decorator_kind(node)

        existing_id = self.class_methods.get((class_name, node.name))
        if existing_id is not None and existing_id in self.symbols:
            existing_kind = self._method_decorator_kinds.get(existing_id, "primary")
            # Prefer the getter / real implementation over setter/deleter
            # and typing.overload stubs.
            if new_kind == "overload" and existing_kind in ("overload", "accessor"):
                return
            if new_kind in ("accessor", "overload") and existing_kind == "primary":
                return
            if new_kind == "accessor" and existing_kind == "accessor":
                return

        method_signature = self._extract_function_signature(node)
        method_docstring = ast.get_docstring(node)

        symbol_info = SymbolInfo(
            type="method",
            file=self.file_path,
            line=self._start_line(node),
            end_line=getattr(node, 'end_lineno', None),
            signature=method_signature,
            docstring=method_docstring
        )

        self.symbols[method_symbol_id] = symbol_info
        self.class_methods[(class_name, node.name)] = method_symbol_id
        self.symbol_lookup[method_name] = method_symbol_id
        self._method_decorator_kinds[method_symbol_id] = new_kind
        if method_name not in self.functions:
            self.functions.append(method_name)

    def _visit_registered_method(self, node: ast.FunctionDef, class_name: str):
        """Visit a previously registered method body for call analysis."""
        method_name = f"{class_name}.{node.name}"
        function_id = self._create_symbol_id(self.file_path, method_name)

        # Method decorators execute in class-definition scope, not body scope.
        class_scope_id = self._class_scope_caller_id(class_name)
        self.current_function_stack.append(class_scope_id)
        try:
            for dec in getattr(node, "decorator_list", None) or []:
                self.visit(dec)
        finally:
            self.current_function_stack.pop()

        # Constructor-injected / annotated parameters: `def __init__(self, svc: Service)`.
        param_types = self._collect_param_types(node)
        param_containers = self._collect_param_containers(node)
        self.variable_type_stack.append(param_types)
        self.container_type_stack.append(param_containers)
        self.current_function_stack.append(function_id)
        try:
            for child in node.body:
                self.visit(child)
        finally:
            self.current_function_stack.pop()
            self.container_type_stack.pop()
            self.variable_type_stack.pop()

    # ── Imports ───────────────────────────────────────────────────────

    def visit_Import(self, node: ast.Import):
        """Handle import statements."""
        for alias in node.names:
            self.imports.append(alias.name)
            self.module_paths.add(alias.name)
            if alias.asname:
                self.module_aliases[alias.asname] = alias.name
            else:
                root = alias.name.split(".", 1)[0]
                self.module_aliases.setdefault(root, root)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        """Handle from...import statements."""
        base = "." * (node.level or 0) + (node.module or "")
        for alias in node.names:
            if alias.name == "*":
                if base:
                    self.imports.append(f"{base}.*")
                    if base not in self.star_import_modules:
                        self.star_import_modules.append(base)
                continue
            if base:
                if base.endswith("."):
                    target = f"{base}{alias.name}"
                else:
                    target = f"{base}.{alias.name}"
            else:
                target = alias.name
            self.imports.append(target)
            local_name = alias.asname or alias.name
            self.symbol_aliases[local_name] = alias.name
            self.from_imports[local_name] = target
            self.module_paths.add(target)
        self.generic_visit(node)

    def _resolve_class_alias(self, name: Optional[str]) -> Optional[str]:
        if not name:
            return name
        return self.symbol_aliases.get(name, name)

    # ── Calls ─────────────────────────────────────────────────────────

    def visit_Call(self, node: ast.Call):
        """Visit function call and record relationship using O(1) lookup."""
        try:
            called_function = None
            func = node.func

            if isinstance(func, ast.Attribute):
                if self._is_super_call(func):
                    caller = self._current_caller()
                    for base in self.current_class_bases:
                        base_target = self._resolve_class_alias(base)
                        self._record_call(caller, f"{base_target}.{func.attr}")
                    # Visit arguments without visiting the synthetic super()
                    # call as a regular call edge.
                    for arg in node.args:
                        self.visit(arg)
                    for kw in node.keywords:
                        self.visit(kw.value)
                    return
                called_function = self._resolve_attribute_call(func)
            elif isinstance(func, ast.Name):
                if func.id != "super":
                    local_nested = self._find_local_nested_symbol(func.id)
                    if local_nested:
                        called_function = local_nested
                    else:
                        resolved = self.symbol_aliases.get(func.id, func.id)
                        qualified = self._qualify_name(resolved)
                        imported_target = self._resolved_import_call_target(
                            func.id, resolved, qualified
                        )
                        called_function = (
                            qualified if imported_target is None else imported_target
                        )

            if called_function:
                caller = self._current_caller()
                self._record_call(caller, called_function)
        except Exception:
            # Silently handle parsing errors for complex call patterns
            pass

        # Continue visiting child nodes
        self.generic_visit(node)

    def _resolved_import_call_target(
        self, local_name: str, resolved: str, qualified: str
    ) -> Optional[str]:
        """Return the qualified import target for a bare ``name(...)`` call.

        Local symbols always win: a same-file function/class or nested def
        keeps its existing resolution. Imported classes keep the legacy
        ``Class.__init__`` shape. For imported functions, return the
        module-qualified target (e.g. ``app.a.charge`` / ``.service.charge``)
        so same-named symbols in unrelated modules never collide, but only
        when the imported module can be located next to the file.
        """
        if not local_name:
            return None
        # Local definitions (including forward references later in the file)
        # always take precedence over imported names.
        if local_name in self._module_functions or local_name in self._module_classes:
            return None
        if local_name in self.registered_classes:
            return None
        sid = self.symbol_lookup.get(local_name)
        if sid:
            info = self.symbols.get(sid)
            if info is not None and info.type in ("function", "method", "class"):
                return None
        if local_name not in self.from_imports:
            # ``from pkg.mod import *``: attribute the bare call to the
            # single star-imported module that defines this name.
            return self._resolved_star_import_target(local_name, qualified)
        # Constructor-style qualification (``Class.__init__``) keeps the
        # existing bare behavior.
        if "." in qualified:
            return None
        target = self.from_imports[local_name]
        if not target:
            return None
        if target.startswith("."):
            stripped = target.lstrip(".")
            if "." not in stripped:
                # ``from . import name``: package-relative without module
                # context; keep the legacy bare-name resolution.
                return None
            module_path = target.rsplit(".", 1)[0]
        else:
            if "." not in target:
                return None
            module_path = target.rsplit(".", 1)[0]
        if not module_path:
            return None
        root = self._project_root()
        if not root:
            return None
        if _find_module_file(module_path, self.file_path, root) is None:
            return None
        return target

    def _resolved_star_import_target(
        self, local_name: str, qualified: str
    ) -> Optional[str]:
        """Resolve a bare call through ``from pkg.mod import *``.

        Returns ``pkg.mod.name`` when exactly one star-imported module
        defines ``local_name`` as a top-level function/class. Multiple
        candidates stay ambiguous (``None``) so the builder does not pick
        a wrong module.
        """
        if "." in qualified:
            return None
        bases: List[str] = []
        for base in list(self.star_import_modules) + list(self._module_star_imports):
            if base and not base.startswith(".") and base not in bases:
                bases.append(base)
        if not bases:
            return None
        root = self._project_root()
        if not root:
            return None
        matches: List[str] = []
        excluded = False
        for base in bases:
            if _find_module_file(base, self.file_path, root) is None:
                continue
            facts = self._module_facts_for(base)
            exported = facts.get("all_names")
            if exported is not None and local_name not in exported:
                # Explicit ``__all__`` excludes this name from ``import *``.
                excluded = True
                continue
            if (
                local_name in (facts.get("functions") or set())
                or local_name in (facts.get("classes") or set())
            ):
                matches.append(base)
        if len(matches) == 1:
            return f"{matches[0]}.{local_name}"
        if not matches and excluded:
            # The only star-imported module explicitly hides this name via
            # ``__all__``; do not let it fall through to a bare-name suffix
            # match elsewhere.
            return ""
        return None

    def _resolve_attribute_call(self, func: ast.Attribute) -> Optional[str]:
        attr = func.attr
        receiver = func.value

        if isinstance(receiver, ast.Name):
            rid = receiver.id
            if rid in ("self", "cls") and self.current_class:
                return f"{self.current_class}.{attr}"
            resolved = self._resolve_class_alias(rid) or rid
            if self._looks_like_class(resolved):
                return f"{resolved}.{attr}"
            if rid in self.module_aliases:
                return f"{self.module_aliases[rid]}.{attr}"
            qualifier = self._infer_attribute_qualifier(receiver)
            if qualifier:
                return f"{self._resolve_class_alias(qualifier)}.{attr}"
            imported_target = self.from_imports.get(rid)
            if imported_target:
                cleaned = imported_target.lstrip(".")
                if cleaned:
                    return f"{cleaned}.{attr}"
            return None

        if isinstance(receiver, ast.Attribute):
            dotted = self._module_dotted_name(receiver)
            if dotted and (
                self._is_module_path(dotted)
                or self._is_imported_module_dotted(dotted)
            ):
                return f"{dotted}.{attr}"
            qualifier = self._infer_attribute_qualifier(receiver)
            if qualifier:
                return f"{self._resolve_class_alias(qualifier)}.{attr}"
            return None

        qualifier = self._infer_attribute_qualifier(receiver)
        if qualifier:
            return f"{self._resolve_class_alias(qualifier)}.{attr}"
        return None

    def _module_dotted_name(self, expr: ast.AST) -> Optional[str]:
        if isinstance(expr, ast.Name):
            if expr.id in self.module_aliases:
                return self.module_aliases[expr.id]
            if expr.id in self.from_imports:
                return self.from_imports[expr.id].lstrip(".")
            if expr.id in self.symbol_aliases:
                return self.symbol_aliases[expr.id]
            return expr.id
        if isinstance(expr, ast.Attribute):
            base = self._module_dotted_name(expr.value)
            if base:
                return f"{base}.{expr.attr}"
        return None

    def _is_module_path(self, name: Optional[str]) -> bool:
        if not name:
            return False
        return (
            name in self.module_paths
            or name in self.module_aliases
            or name in self.module_aliases.values()
        )

    def _is_imported_module_dotted(self, dotted: Optional[str]) -> bool:
        """True when a dotted expression is rooted in an imported module.

        Handles ``import pkg`` followed by ``pkg.mod.func()``: only ``pkg``
        is in ``module_paths``, so checking the root/alias prefix is needed.
        """
        if not dotted:
            return False
        if self._is_module_path(dotted):
            return True
        root = dotted.split(".", 1)[0]
        if root in self.module_aliases or root in self.from_imports:
            return True
        for mod in list(self.module_aliases.values()) + list(self.from_imports.values()):
            cleaned = mod.lstrip(".")
            if cleaned and (dotted == cleaned or dotted.startswith(cleaned + ".")):
                return True
        return False

    def _find_local_nested_symbol(self, name: str) -> Optional[str]:
        """Resolve ``name`` against nested defs visible in the current stack."""
        if not name or not self.current_function_stack:
            return None
        for caller in reversed(self.current_function_stack):
            if caller in self._scope_short_names:
                continue
            short = caller.split("::", 1)[-1]
            candidate = f"{short}.{name}"
            sid = self.symbol_lookup.get(candidate)
            info = self.symbols.get(sid) if sid else None
            if info is not None and info.type in ("function", "method"):
                return candidate
        return None

    def _resolve_relative_nested(self, caller_function: str, called_function: str) -> Optional[str]:
        """Return symbol_id for a nested def resolved relative to the caller."""
        if not called_function or "." in called_function:
            return None
        caller_short = caller_function.split("::", 1)[-1]
        parts = caller_short.split(".")
        prefixes = []
        for j in range(len(parts), 0, -1):
            prefix = ".".join(parts[:j])
            if j < len(parts) and prefix in self.registered_classes:
                break
            prefixes.append(prefix)
        for prefix in prefixes:
            name = f"{prefix}.{called_function}"
            sid = self.symbol_lookup.get(name)
            info = self.symbols.get(sid) if sid else None
            if info is not None and info.type in ("function", "method"):
                return sid
        return None

    def _caller_is_function_scope(self, caller_function: str) -> bool:
        info = self.symbols.get(caller_function)
        return info is not None and info.type in ("function", "method")

    def _register_call_relationship(self, caller_function: str, called_function: str) -> bool:
        """Attempt to resolve a call relationship immediately."""
        try:
            relative_id = self._resolve_relative_nested(caller_function, called_function)
            if relative_id is not None:
                info = self.symbols.get(relative_id)
                if info is not None and caller_function not in info.called_by:
                    info.called_by.append(caller_function)
                return True

            if called_function in self.symbol_lookup:
                symbol_id = self.symbol_lookup[called_function]
                symbol_info = self.symbols[symbol_id]
                if symbol_info.type in ["function", "method"]:
                    if caller_function not in symbol_info.called_by:
                        symbol_info.called_by.append(caller_function)
                return True

            if "." not in called_function and self._caller_is_function_scope(caller_function):
                return False

            for name, symbol_id in self.symbol_lookup.items():
                if name.endswith(f".{called_function}"):
                    symbol_info = self.symbols[symbol_id]
                    if symbol_info.type in ["function", "method"]:
                        if caller_function not in symbol_info.called_by:
                            symbol_info.called_by.append(caller_function)
                    return True
        except Exception:
            return False

        return False

    def _qualify_name(self, name: str) -> str:
        """Map bare identifiers to fully qualified symbol names."""
        if not name:
            return name
        name = self.symbol_aliases.get(name, name)
        symbol_id = self.symbol_lookup.get(name)
        info = self.symbols.get(symbol_id) if symbol_id else None
        if info is not None:
            if info.type in ("function", "method"):
                return name
            if info.type == "class" or name in self.registered_classes:
                if (name, "__init__") in self.class_methods:
                    return f"{name}.__init__"
                return name
        if name in self.registered_classes:
            if (name, "__init__") in self.class_methods:
                return f"{name}.__init__"
            return name
        stripped = name.lstrip("_")
        if stripped and stripped[0].isupper():
            return f"{name}.__init__"
        return name

    def _infer_attribute_qualifier(self, value: ast.AST) -> Optional[str]:
        """Infer class name for attribute-based calls.

        Returns a qualifier only when the receiver type is actually known;
        unknown receivers return ``None`` rather than a bare attribute name
        that would suffix-match unrelated symbols elsewhere.
        """
        if isinstance(value, ast.Name):
            return self._current_var_types().get(value.id)
        if isinstance(value, ast.Call):
            return self._infer_class_name(value) or self._infer_call_result_class(value)
        if isinstance(value, ast.Subscript):
            return self._infer_subscript_class(value)
        if isinstance(value, ast.Attribute):
            if isinstance(value.value, ast.Name):
                if value.value.id in ("self", "cls") and self.current_class:
                    # `self.svc.method()` / `self.svc.method2()`: types set
                    # in __init__ or the class body apply to every method.
                    typed = self.class_attribute_types.get(value.attr)
                    if typed:
                        return typed
                    owner = self._return_type_for_method(self.current_class, value.attr)
                    if owner:
                        return owner
                receiver_type = self._infer_attribute_qualifier(value.value)
                if receiver_type:
                    return self._attribute_type_on_class(receiver_type, value.attr)
            else:
                receiver_type = self._infer_attribute_qualifier(value.value)
                if receiver_type:
                    return self._attribute_type_on_class(receiver_type, value.attr)
                if isinstance(value.value, ast.Call):
                    receiver_type = self._infer_call_result_class(value.value)
                    if receiver_type:
                        return self._attribute_type_on_class(receiver_type, value.attr)
            return None
        return None

    def _attribute_type_on_class(self, class_name: Optional[str], attr: str) -> Optional[str]:
        """Return the declared/assigned type of ``attr`` on a known class."""
        if not class_name or not attr:
            return None
        info = self._all_class_attribute_types.get(class_name)
        if info and attr in info:
            return self._resolve_class_alias(info[attr])
        # Also allow class attributes recorded on an aliased class name.
        resolved = self._resolve_class_alias(class_name)
        if resolved != class_name:
            info = self._all_class_attribute_types.get(resolved)
            if info and attr in info:
                return self._resolve_class_alias(info[attr])
        imported = self._imported_attribute_type(class_name, attr)
        if imported:
            return imported
        return None

    def resolve_deferred_calls(self) -> List[Tuple[str, str]]:
        """Resolve stored call relationships once all symbols are known.

        Returns every call edge for the SQLite builder so in-file callers
        also land in the ``refs`` table (the resolver reads refs, not
        ``called_by``). Resolved targets are emitted with their qualified
        symbol name so same-named symbols in other files do not fan out.
        """
        if not self.deferred_calls:
            return []
        current = list(self.deferred_calls)
        self.deferred_calls.clear()
        pending: List[Tuple[str, str]] = []
        unresolved: List[Tuple[str, str]] = []
        for caller, called in current:
            resolved_name = self._resolve_call_relationship(caller, called)
            if resolved_name:
                pending.append((caller, resolved_name))
            else:
                unresolved.append((caller, called))
                pending.append((caller, called))
        self.deferred_calls = unresolved
        return pending

    def _resolve_call_relationship(self, caller_function: str, called_function: str) -> Optional[str]:
        """Register called_by and return the target's qualified symbol name."""
        try:
            relative_id = self._resolve_relative_nested(caller_function, called_function)
            if relative_id is not None:
                info = self.symbols.get(relative_id)
                if info is not None and caller_function not in info.called_by:
                    info.called_by.append(caller_function)
                return relative_id.split("::", 1)[-1] or None

            if called_function in self.symbol_lookup:
                symbol_id = self.symbol_lookup[called_function]
                symbol_info = self.symbols[symbol_id]
                if symbol_info.type in ["function", "method"]:
                    if caller_function not in symbol_info.called_by:
                        symbol_info.called_by.append(caller_function)
                return symbol_id.split("::", 1)[-1] or None

            if "." not in called_function and self._caller_is_function_scope(caller_function):
                return None

            for name, symbol_id in self.symbol_lookup.items():
                if name.endswith(f".{called_function}"):
                    symbol_info = self.symbols[symbol_id]
                    if symbol_info.type in ["function", "method"]:
                        if caller_function not in symbol_info.called_by:
                            symbol_info.called_by.append(caller_function)
                    return symbol_id.split("::", 1)[-1] or None
        except Exception:
            return None
        return None

    @staticmethod
    def _is_super_call(attr_node: ast.Attribute) -> bool:
        """Detect super().method(...) patterns."""
        value = attr_node.value
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            return value.func.id == "super"
        return False

    def _create_symbol_id(self, file_path: str, symbol_name: str) -> str:
        """Create a unique symbol ID using base path normalization."""
        relative_path = ParsingStrategy._get_relative_path(self, file_path)
        return f"{relative_path}::{symbol_name}"

    @staticmethod
    def _start_line(node) -> int:
        """Return the first line of a decorated declaration.

        ``ast`` reports ``lineno`` at the ``def``/``class`` keyword and puts
        decorators in ``decorator_list``. Agents reading ``get_symbol_body``
        or ``get_edit_region`` must see the decorators too (route/DI markers
        live there), so the symbol starts at the topmost decorator.
        """
        decorators = getattr(node, "decorator_list", None) or []
        lines = [getattr(d, "lineno", None) for d in decorators]
        lines = [ln for ln in lines if isinstance(ln, int)]
        if lines:
            return min(lines)
        return node.lineno

    def _extract_function_signature(self, node: ast.FunctionDef) -> str:
        """Extract a faithful signature (annotations, defaults, ``*``/``/``).

        Uses ``ast.unparse`` on the real arguments when available so the
        agent sees default values, type annotations, positional-only ``/``,
        keyword-only ``*`` and the return annotation instead of bare names.
        """
        try:
            args_src = ast.unparse(node.args) if hasattr(ast, "unparse") else ""
        except Exception:
            args_src = ""
        if not args_src:
            names = [arg.arg for arg in node.args.args]
            if node.args.vararg:
                names.append(f"*{node.args.vararg.arg}")
            if node.args.kwarg:
                names.append(f"**{node.args.kwarg.arg}")
            args_src = ", ".join(names)
        prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
        ret = ""
        if getattr(node, "returns", None) is not None:
            try:
                ret = f" -> {ast.unparse(node.returns)}"
            except Exception:
                ret = ""
        return f"{prefix}{node.name}({args_src}){ret}:"
