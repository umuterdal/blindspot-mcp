"""Resolve relative JS/TS import specifiers to project-relative modules.

The SQLite builder resolves module-qualified pending calls such as
``src/pricing/service.charge`` against indexed files. The TypeScript and
JavaScript strategies use these helpers to turn
``import { charge } from '../pricing/service'`` into that qualified
shape, so a same-named symbol defined in an unrelated module never
receives a false-positive caller edge via bare-name matching.

All helpers are best-effort: without a project root (for example when a
strategy is exercised directly in unit tests) or when the target file
cannot be located, they return ``None`` and callers keep the previous
bare-name behavior.
"""

from __future__ import annotations

import inspect
import os
import re
import threading
from typing import Dict, List, Optional, Tuple

_JS_EXTENSIONS = (
    ".ts", ".tsx", ".mts", ".cts",
    ".js", ".jsx", ".mjs", ".cjs",
)

_EXPORT_NAMED_RE = re.compile(
    r"""export\s*(?:type\s*)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""",
)
_EXPORT_STAR_RE = re.compile(
    r"""export\s*\*\s*from\s*['"]([^'"]+)['"]""",
)
_DEFAULT_DECL_RE = re.compile(
    r"""export\s+default\s+(?:async\s+)?(?:class|function)\s+([A-Za-z_$][\w$]*)""",
)
_DEFAULT_ANON_RE = re.compile(
    r"""export\s+default\s+(?:async\s+)?(?:class|function)\b""",
)
_DEFAULT_IDENT_RE = re.compile(
    r"""export\s+default\s+([A-Za-z_$][\w$]*)\s*;?\s*$""",
    re.MULTILINE,
)
_DEFAULT_REEXPORT_RE = re.compile(
    r"""export\s*\{\s*([A-Za-z_$][\w$]*)\s+as\s+default\s*\}\s*from\s*['"]([^'"]+)['"]""",
)
_DEFAULT_FROM_RE = re.compile(
    r"""export\s*\{\s*default\s*\}\s*from\s*['"]([^'"]+)['"]""",
)
_EXPORT_STAR_AS_RE = re.compile(
    r"""export\s*\*\s*as\s+([A-Za-z_$][\w$]*)\s+from\s*['"]([^'"]+)['"]""",
)
_CJS_NAMED_DEFAULT_RE = re.compile(
    r"""module\s*\.\s*exports\s*=\s*(?:async\s+)?(?:class|function)\s+([A-Za-z_$][\w$]*)""",
)
_CJS_ANON_DEFAULT_RE = re.compile(
    r"""module\s*\.\s*exports\s*=\s*(?:async\s+)?(?:class|function)\s*(?:\(|\{)""",
)
_CJS_REEXPORT_RE = re.compile(
    r"""module\s*\.\s*exports\s*=\s*require\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)

_CACHE_LOCK = threading.Lock()
_MODULE_EXPORT_CACHE: Dict[Tuple[str, int, int], Tuple[str, Dict[str, Tuple[str, str]], List[str]]] = {}
_MODULE_EXPORT_CACHE_LIMIT = 2048


def current_project_root() -> Optional[str]:
    """Best-effort active project root for file lookups during parsing.

    Strategies receive only the relative source path and content, so the
    root is recovered from the request context or the index builder on
    the call stack (mirrors the Python strategy's helper).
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


def _normalize_rel(path: str) -> str:
    normalized = (path or "").replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def resolve_module_base(
    file_path: str,
    specifier: Optional[str],
    project_root: Optional[str],
) -> Optional[str]:
    """Map a relative import specifier to an existing project module base.

    Returns the project-relative path without its extension
    (``src/pricing/service`` or ``src/pricing/index``), or ``None`` when
    the specifier is not relative, the root is unknown, or no matching
    source file exists on disk.
    """
    if not specifier or not isinstance(specifier, str) or not project_root:
        return None
    spec = specifier.strip()
    if not spec.startswith("./") and spec != "." and not spec.startswith("../"):
        return None
    if not file_path:
        return None
    base_dir = os.path.dirname(_normalize_rel(file_path))
    target = os.path.normpath(os.path.join(base_dir, spec)).replace("\\", "/")
    if target == ".." or target.startswith("../") or os.path.isabs(target):
        return None
    if target == ".":
        target = ""
    elif target.startswith("./"):
        target = target[2:]

    def _exists(rel: str) -> bool:
        return os.path.isfile(os.path.join(project_root, rel.replace("/", os.sep)))

    explicit_ext = os.path.splitext(target)[1].lower()
    if explicit_ext in _JS_EXTENSIONS:
        if _exists(target):
            return target[: -len(explicit_ext)]
        # TypeScript ESM imports spell ``./foo.js`` for a ``foo.ts`` file.
        stem = target[: -len(explicit_ext)]
        for alt in (".ts", ".tsx", ".mts", ".cts"):
            if _exists(stem + alt):
                return _normalize_rel(stem)
        return None
    for ext in _JS_EXTENSIONS:
        if _exists(target + ext):
            return _normalize_rel(target)
    for ext in _JS_EXTENSIONS:
        if _exists(f"{target}/index{ext}" if target else f"index{ext}"):
            return _normalize_rel(f"{target}/index" if target else "index")
    return None


def _module_file(project_root: str, module_base: str) -> Optional[str]:
    base = _normalize_rel(module_base)
    if not base:
        return None
    if os.path.splitext(base)[1].lower() in _JS_EXTENSIONS:
        path = os.path.join(project_root, base.replace("/", os.sep))
        return path if os.path.isfile(path) else None
    for ext in _JS_EXTENSIONS:
        path = os.path.join(project_root, (base + ext).replace("/", os.sep))
        if os.path.isfile(path):
            return path
    return None


def _split_export_items(clause: str) -> Dict[str, Tuple[str, str]]:
    """Parse ``a, b as c, default as d`` into exported -> original names."""
    mapping: Dict[str, Tuple[str, str]] = {}
    for raw_item in clause.split(","):
        item = raw_item.strip()
        if not item or item.startswith("type "):
            continue
        item = item[len("type "):].strip() if item.startswith("type ") else item
        parts = re.split(r"\s+as\s+", item)
        original = parts[0].strip()
        exported = parts[1].strip() if len(parts) > 1 else original
        if original and exported:
            mapping[exported] = (original, exported)
    return mapping


def _read_module_exports(
    project_root: str,
    module_base: str,
) -> Optional[Tuple[str, Dict[str, Tuple[str, str]], List[str]]]:
    """Return ``(content, named_reexports, star_specs)`` for a module file.

    ``named_reexports`` maps the exported name to
    ``(original_name, from_specifier)``. Results are cached per file
    version (path + mtime + size).
    """
    path = _module_file(project_root, module_base)
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        cached = _MODULE_EXPORT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return None
    named: Dict[str, Tuple[str, str]] = {}
    for clause, spec in _EXPORT_NAMED_RE.findall(content):
        parsed = _split_export_items(clause)
        for exported, (original, _) in parsed.items():
            named[exported] = (original, spec)
    stars = [spec for spec in _EXPORT_STAR_RE.findall(content)]
    result: Tuple[str, Dict[str, Tuple[str, str]], List[str]] = (content, named, stars)
    with _CACHE_LOCK:
        if len(_MODULE_EXPORT_CACHE) >= _MODULE_EXPORT_CACHE_LIMIT:
            _MODULE_EXPORT_CACHE.clear()
        _MODULE_EXPORT_CACHE[key] = result
    return result


def follow_cjs_reexports(
    module_base: Optional[str],
    project_root: Optional[str],
    depth: int = 0,
) -> Optional[str]:
    """Follow ``module.exports = require('./other')`` barrel chains.

    Returns the defining module base (or the original base when there is
    no re-export). Cycle-safe and depth-bounded.
    """
    if not module_base or not project_root or depth > 6:
        return module_base
    exports = _read_module_exports(project_root, module_base)
    if exports is None:
        return module_base
    content, _named, _stars = exports
    match = _CJS_REEXPORT_RE.search(content)
    if not match:
        return module_base
    next_base = resolve_module_base(
        f"{module_base}.ts", match.group(1), project_root,
    )
    if not next_base or next_base == module_base:
        return module_base
    return follow_cjs_reexports(next_base, project_root, depth + 1)


def _defines_symbol(content: str, symbol: str) -> bool:
    escaped = re.escape(symbol)
    if re.search(
        rf"\b(?:function|class|const|let|var|interface|type|enum)\s+{escaped}\b",
        content,
    ):
        return True
    return _defines_cjs_export(content, symbol)


def _defines_cjs_export(content: str, symbol: str) -> bool:
    """True when a CommonJS module exports ``symbol``.

    Recognises ``exports.x = ...``, ``module.exports.x = ...`` and
    members of a ``module.exports = { ... }`` object literal (shorthand,
    key/value pairs, method shorthand and object methods).
    """
    escaped = re.escape(symbol)
    if re.search(
        rf"(?:^|[^\w$])(?:module\s*\.\s*)?exports\s*\.\s*{escaped}\s*=",
        content,
    ):
        return True
    if re.search(r"module\s*\.\s*exports\s*=\s*\{", content) and re.search(
        rf"[{{,]\s*{escaped}\s*(?:\([^)]*\)\s*\{{|:|,|\}})",
        content,
    ):
        return True
    return False


def _resolve_symbol(
    module_base: Optional[str],
    symbol: str,
    project_root: Optional[str],
    depth: int,
    visited: set,
) -> Optional[Tuple[str, str]]:
    if not module_base or not symbol or not project_root or depth > 6:
        return None
    if module_base in visited:
        return None
    visited.add(module_base)
    exports = _read_module_exports(project_root, module_base)
    if exports is None:
        return None
    content, named, stars = exports
    if _defines_symbol(content, symbol):
        return (module_base, symbol)
    reexport = _CJS_REEXPORT_RE.search(content)
    if reexport:
        target_base = resolve_module_base(
            f"{module_base}.ts", reexport.group(1), project_root,
        )
        if target_base and target_base != module_base:
            found = _resolve_symbol(
                target_base, symbol, project_root, depth + 1, visited,
            )
            if found:
                return found
    if symbol in named:
        original, spec = named[symbol]
        next_base = resolve_module_base(f"{module_base}.ts", spec, project_root)
        if not next_base:
            return None
        if original == "default":
            return _resolve_default(next_base, project_root, depth + 1, visited)
        return _resolve_symbol(next_base, original, project_root, depth + 1, visited)
    found: Optional[Tuple[str, str]] = None
    for spec in stars:
        next_base = resolve_module_base(f"{module_base}.ts", spec, project_root)
        if not next_base:
            continue
        candidate = _resolve_symbol(next_base, symbol, project_root, depth + 1, visited)
        if not candidate:
            continue
        if found is None:
            found = candidate
        elif candidate != found:
            # Two ``export *`` modules both export the same name: ambiguous,
            # do not guess which one the import binds to.
            return None
    return found


def _resolve_default(
    module_base: Optional[str],
    project_root: Optional[str],
    depth: int = 0,
    visited: Optional[set] = None,
) -> Optional[Tuple[str, str]]:
    """Resolve ``import X from './m'`` to ``(base, declared_name)``."""
    if not module_base or not project_root or depth > 6:
        return None
    visited = visited if visited is not None else set()
    if module_base in visited:
        return None
    visited.add(module_base)
    exports = _read_module_exports(project_root, module_base)
    if exports is None:
        return None
    content, _named, _stars = exports
    decl = _DEFAULT_DECL_RE.search(content)
    if decl:
        return (module_base, decl.group(1))
    cjs_named = _CJS_NAMED_DEFAULT_RE.search(content)
    if cjs_named:
        return (module_base, cjs_named.group(1))
    reexport = _CJS_REEXPORT_RE.search(content)
    if reexport:
        next_base = resolve_module_base(
            f"{module_base}.ts", reexport.group(1), project_root,
        )
        if next_base and next_base != module_base:
            target = _resolve_default(next_base, project_root, depth + 1, visited)
            if target:
                return target
    if _DEFAULT_ANON_RE.search(content) or _CJS_ANON_DEFAULT_RE.search(content):
        return (module_base, "default")
    ident = _DEFAULT_IDENT_RE.search(content)
    if ident:
        name = ident.group(1)
        if name != "default" and _defines_symbol(content, name):
            return (module_base, name)
    reexport = _DEFAULT_REEXPORT_RE.search(content)
    if reexport:
        original, spec = reexport.group(1), reexport.group(2)
        next_base = resolve_module_base(f"{module_base}.ts", spec, project_root)
        if next_base:
            return _resolve_symbol(next_base, original, project_root, depth + 1, set(visited))
    default_from = _DEFAULT_FROM_RE.search(content)
    if default_from:
        next_base = resolve_module_base(
            f"{module_base}.ts", default_from.group(1), project_root,
        )
        if next_base:
            return _resolve_default(next_base, project_root, depth + 1, visited)
    return None


def resolve_import_target(
    file_path: str,
    specifier: Optional[str],
    imported_name: Optional[str],
    project_root: Optional[str],
) -> Optional[Tuple[str, str]]:
    """Resolve an imported binding to ``(module_base, symbol_name)``.

    Handles named imports, aliases, default imports and barrel re-export
    chains (``export { X } from './y'`` / ``export * from './y'``).
    Returns ``None`` when the target cannot be located so callers can
    keep the legacy bare-name behavior.
    """
    if not imported_name or not project_root:
        return None
    base = resolve_module_base(file_path, specifier, project_root)
    if not base:
        return None
    if imported_name == "default":
        return _resolve_default(base, project_root)
    exports = _read_module_exports(project_root, base)
    if exports is not None:
        content, _named, _stars = exports
        for ns_name, spec in _EXPORT_STAR_AS_RE.findall(content):
            if ns_name == imported_name:
                next_base = resolve_module_base(f"{base}.ts", spec, project_root)
                if next_base:
                    # Empty symbol marks a namespace binding: the caller
                    # qualifies ``ns.member`` as ``next_base.member``.
                    return (next_base, "")
    return _resolve_symbol(base, imported_name, project_root, 0, set())
