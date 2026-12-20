"""Minimal code-intelligence helpers for the context engine."""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional

from .base_service import BaseService
from .generic_intelligence_service import GenericIntelligenceService
from ..indexing import get_index_manager
from ..tools.filesystem import FileSystemTool

MAX_SYMBOL_LINES = 150

# File languages the fallback parser indexes as a single synthetic
# ``file:<name>`` pseudo-symbol: they have no code symbols, so symbol-name
# lookups cannot succeed and need a different hint (line range/search).
DOCUMENT_ONLY_LANGUAGES = frozenset({
    "markdown", "text", "json", "yaml", "xml", "config", "css", "html",
    "astro", "handlebars", "ejs", "pug",
})

# (lookup_path, mtime_ns, size) -> Optional[{canonical_name: (line, end_line)}]
# None means the file could not be read or parsed (distinct from a parsed
# file that legitimately contains zero symbols).
_LIVE_SYMBOL_LINES_CACHE: Dict[tuple, Optional[Dict[str, tuple]]] = {}
_LIVE_LINES_LOCK = threading.Lock()


def _normalize_symbol_input(value: Any) -> Any:
    """Normalize qualified symbol input across languages.

    Accepts ``Class.method``, ``Class::method`` (C++, Rust, PHP, C# style),
    and ``Namespace\\Class::method`` (PHP style). PHP class names are indexed
    without their namespace, so the namespace prefix is dropped.
    """
    if not isinstance(value, str):
        return value
    cleaned = value.strip()
    if "::" in cleaned:
        cleaned = cleaned.replace("::", ".")
    if "\\" in cleaned:
        cleaned = cleaned.rsplit("\\", 1)[-1]
    return cleaned.strip().strip(".")


def _normalize_owner_input(value: Any) -> Any:
    """Normalize an owner class/namespace input the same way as symbols."""
    if not isinstance(value, str):
        return value
    cleaned = value.strip()
    if "::" in cleaned:
        cleaned = cleaned.replace("::", ".")
    if "\\" in cleaned:
        cleaned = cleaned.rsplit("\\", 1)[-1]
    cleaned = cleaned.strip().strip(".")
    return cleaned or None


def find_symbol_elsewhere(
    manager: Any,
    target: str,
    symbol: str,
    owner: Optional[str] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Locate ``symbol`` in indexed files other than ``target``.

    Returns up to ``limit`` dicts with file/line/type/short_name/signature,
    ranked so owner-matching and exact-name definitions come first. Used by
    get_context, get_symbol_body and get_edit_region when the requested
    symbol is missing from the target file (typically a wrong-file guess).
    """
    exact_lookup = getattr(manager, "find_symbols_by_short_name", None)
    search_lookup = getattr(manager, "search_symbols", None)
    if not isinstance(symbol, str):
        symbol = ""
    short_name = (symbol or "").rsplit(".", 1)[-1]
    if not short_name:
        return []
    rows: List[Dict[str, Any]] = []
    if callable(exact_lookup):
        try:
            rows.extend(exact_lookup(short_name) or [])
        except Exception:
            pass
    if callable(search_lookup):
        try:
            rows.extend(search_lookup(short_name, limit=20) or [])
        except Exception:
            pass
    if not rows:
        return []
    qualified_symbol = (symbol or "").replace("::", ".").replace("\\", ".")
    normalized_target = str(target or "").replace("\\", "/")
    while normalized_target.startswith("./"):
        normalized_target = normalized_target[2:]
    if owner:
        owner_norm = owner.replace("::", ".").replace("\\", ".").strip(".")
        owner_tail = owner_norm.rsplit(".", 1)[-1]
    else:
        owner_norm = owner_tail = ""
    suggestions: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        file_path = str(row.get("file") or "").replace("\\", "/")
        if file_path == normalized_target:
            continue
        symbol_id = str(row.get("symbol_id") or "")
        qualified = symbol_id.split("::")[-1] if "::" in symbol_id else ""
        row_short = str(row.get("short_name") or qualified)
        if not (
            row_short == short_name
            or row_short.endswith("." + short_name)
            or qualified == qualified_symbol
        ):
            continue
        row_owner = qualified.rsplit(".", 1)[0] if "." in qualified else ""
        if owner_norm and row_owner:
            row_tail = row_owner.rsplit(".", 1)[-1]
            same = (
                row_owner == owner_norm
                or row_owner.endswith("." + owner_norm)
                or owner_norm.endswith("." + row_owner)
                or row_tail == owner_tail
            )
            if not same:
                continue
        key = (file_path, row.get("line"), row_short)
        if key in seen:
            continue
        seen.add(key)
        suggestions.append(
            {
                "file": file_path,
                "line": row.get("line"),
                "type": row.get("type"),
                "short_name": row_short,
                "signature": row.get("signature"),
            }
        )

    def _rank(item: Dict[str, Any]) -> tuple[int, str]:
        short = str(item.get("short_name") or "")
        row_owner = short.rsplit(".", 1)[0] if "." in short else ""
        if owner_norm and row_owner:
            return (0, short)
        if qualified_symbol != short_name and short == qualified_symbol:
            return (0, short)
        if short == short_name:
            return (1, short)
        if "." in short:
            return (2, short)
        return (3, short)

    suggestions.sort(key=_rank)
    return suggestions[:limit]


def _owner_candidates(owner: Optional[str]) -> List[str]:
    """Return owner variants from most to least specific.

    ``Outer.Inner`` tries ``Outer.Inner`` first, then ``Inner`` so nested
    classes indexed under their short class name still resolve.
    """
    if not owner:
        return []
    parts = [part for part in str(owner).split(".") if part]
    return [".".join(parts[i:]) for i in range(len(parts))] if parts else [str(owner)]


def _is_punctuation_only(value: str) -> bool:
    return bool(value) and not any(ch.isalnum() or ch in ("_", "$") for ch in value)


class CodeIntelligenceService(BaseService):
    """Small file and symbol inspection helpers used by the core tools."""

    def __init__(self, ctx):
        super().__init__(ctx)
        self._filesystem_tool = FileSystemTool()
        self._generic = GenericIntelligenceService(ctx)

    def analyze_file(self, file_path: str) -> Dict[str, Any]:
        """Return the indexed summary for a file when the deep index is available."""
        self._validate_analysis_request(file_path)
        lookup_path = self._relative_index_path(file_path)

        index_manager = get_index_manager()
        summary = index_manager.get_file_summary(lookup_path)
        if not summary:
            return {
                "status": "needs_deep_index",
                "message": "Deep index not available. Run build_deep_index first.",
                "file_path": file_path,
            }
        return summary

    def _relative_index_path(self, file_path: str) -> str:
        """Normalize an absolute in-project path to the index's relative POSIX form."""
        if not file_path:
            return file_path
        # Agents often copy paths with surrounding whitespace; strip it so
        # " app/models.py " resolves like "app/models.py".
        file_path = file_path.strip() or file_path
        if os.path.isabs(file_path):
            if not self.base_path:
                return file_path
            try:
                rel = os.path.relpath(
                    os.path.realpath(file_path), os.path.realpath(self.base_path),
                )
            except ValueError:
                return file_path
            if not rel or rel.startswith(".."):
                return file_path
            return rel.replace(os.sep, "/")
        # Relative input: normalize separators the same way the indexer did.
        normalized = file_path.replace("\\", "/")
        while "//" in normalized:
            normalized = normalized.replace("//", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        # Collapse in-project dot segments ("app/../app/models.py") so the
        # normalized path matches the index; leading ".." survives normpath
        # and is still rejected by traversal validation.
        collapsed = os.path.normpath(normalized) if normalized else normalized
        if collapsed and collapsed != ".":
            normalized = collapsed.replace(os.sep, "/")
        return normalized

    def get_symbol_body(
        self,
        file_path: str,
        symbol_name: str,
        compact: bool = False,
        owner: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return compact symbol metadata or a bounded source excerpt.

        When ``owner`` is supplied (for example the enclosing class name),
        owner-qualified matches (``Owner.symbol_name``) are preferred over
        bare matches so identically-named methods in the same file can be
        disambiguated.
        """
        if not self.base_path:
            return {
                "status": "error",
                "message": "Project path not set. Call set_project_path first.",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        if not isinstance(file_path, str):
            return {
                "status": "error",
                "message": f"file_path must be a string (got {type(file_path).__name__}).",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        if not file_path.strip():
            return {
                "status": "error",
                "message": "Invalid file path: ",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        full_path = self._resolve_full_path(file_path)
        if os.path.isdir(full_path):
            return {
                "status": "error",
                "message": (
                    f"'{file_path}' is a directory; get_symbol_body expects a file path. "
                    "Use find_files(pattern) to locate a file."
                ),
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        try:
            summary = self.analyze_file(file_path)
        except ValueError as exc:
            return {
                "status": "error",
                "message": str(exc),
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        if summary.get("status") == "error":
            return summary
        lookup_path = self._relative_index_path(file_path)
        if not isinstance(symbol_name, str):
            return {
                "status": "error",
                "message": f"symbol_name must be a string (got {type(symbol_name).__name__}).",
                "file_path": file_path,
            }
        if owner is not None and not isinstance(owner, str):
            return {
                "status": "error",
                "message": f"owner must be a string (got {type(owner).__name__}).",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        raw_symbol = symbol_name
        symbol_name = _normalize_symbol_input(symbol_name)
        if not symbol_name:
            message = "symbol_name cannot be empty."
            if isinstance(raw_symbol, str) and raw_symbol.strip():
                message = (
                    "symbol_name cannot be empty or only punctuation; "
                    "pass a symbol name."
                )
            return {
                "status": "error",
                "message": message,
                "file_path": file_path,
            }
        if _is_punctuation_only(symbol_name):
            return {
                "status": "error",
                "message": (
                    "symbol_name cannot be empty or only punctuation; "
                    "pass a symbol name."
                ),
                "file_path": file_path,
            }
        owner = _normalize_owner_input(owner)
        if owner and symbol_name.startswith(f"{owner}."):
            symbol_name = symbol_name[len(owner) + 1:]
        if summary.get("status") == "needs_deep_index":
            # No deep index yet: parse the single requested file live so the
            # most common first call does not dead-end on "build index first".
            summary = self._live_file_summary(lookup_path)
        if summary.get("parse_failed"):
            return {
                "status": "error",
                "message": (
                    f"{summary.get('message', 'Live parse failed')}. "
                    "Use get_edit_region(file_path, start_line=..., end_line=...) "
                    "or search_code() to inspect lines and fix the syntax."
                ),
                "file_path": file_path,
                "symbol_name": symbol_name,
                "parse_error": True,
            }
        if summary.get("status") == "error":
            # Binary or undecodable file: surface the real reason instead of
            # a misleading "symbol not found".
            return {
                "status": "error",
                "message": summary.get("message", "File could not be read"),
                "file_path": file_path,
                "symbol_name": symbol_name,
            }

        symbol_info, symbol_type, match_type = self._find_symbol(summary, symbol_name, owner=owner)
        found_via_live_parse = False
        if summary.get("status") == "live_parse" and symbol_info and self._deep_index_available():
            # A deep index exists but did not know this file (e.g. it was
            # created after the last build); the result came from a live parse.
            found_via_live_parse = True
        if not symbol_info and not summary.get("live_parse"):
            # The deep index may lag behind an edited file: a symbol added
            # after the last build is missing from the indexed summary.
            # Parse this single file live (cached) before reporting "not found".
            live_summary = self._live_file_summary(lookup_path)
            if live_summary.get("status") == "live_parse":
                live_info, live_type, live_match = self._find_symbol(
                    live_summary, symbol_name, owner=owner,
                )
                if live_info:
                    summary = live_summary
                    symbol_info, symbol_type, match_type = live_info, live_type, live_match
                    found_via_live_parse = True
        if not symbol_info:
            message = f"Symbol '{symbol_name}' not found in file"
            if owner:
                message = (
                    f"Symbol '{symbol_name}' not found under owner '{owner}' in file"
                )
            language = str(summary.get("language") or "").lower()
            document_only = language in DOCUMENT_ONLY_LANGUAGES
            if document_only:
                message = (
                    f"No code symbols are indexed for {language} files "
                    f"(symbol '{symbol_name}' not found); use search_code() "
                    "or get_edit_region(file_path, start_line=..., end_line=...)."
                )
            response = {
                "status": "error",
                "message": message,
                "file_path": file_path,
                "symbol_name": symbol_name,
                "available_symbols": {
                    "functions": [item.get("name") for item in summary.get("functions", [])],
                    "methods": [item.get("name") for item in summary.get("methods", [])],
                    "classes": [item.get("name") for item in summary.get("classes", [])],
                },
            }
            if document_only:
                response["language"] = language
                response["symbol_lookup_unavailable"] = True
            elsewhere = self._find_symbol_elsewhere(lookup_path, symbol_name, owner)
            if elsewhere:
                response["found_elsewhere"] = elsewhere
            return response
        # Indexed line numbers go stale as soon as the file is edited (e.g.
        # lines inserted above the symbol or the symbol deleted). Verify
        # against a live parse of the single file so the response never
        # returns an empty/wrong block for a removed symbol.
        if self._live_symbol_removed(lookup_path, str(symbol_info.get("name") or "")):
            return {
                "status": "error",
                "message": (
                    f"Symbol '{symbol_info.get('name') or symbol_name}' no longer exists in "
                    f"{lookup_path} according to a live parse; the deep index is stale. "
                    "Run refresh_index or build_deep_index, then retry."
                ),
                "file_path": lookup_path,
                "symbol_name": symbol_name,
                "index_stale": True,
            }
        line_adjustment = self._live_line_correction(lookup_path, symbol_info)

        # Surface ambiguity instead of silently picking the first match when
        # several classes define an identically named method and no owner was
        # supplied to disambiguate.
        if not owner and symbol_type != "class":
            candidates = [
                item.get("name")
                for pool_key in ("functions", "methods")
                for item in summary.get(pool_key, [])
                if item.get("name", "").endswith(f".{symbol_name}")
            ]
            if symbol_info.get("name") != symbol_name and len(candidates) > 1:
                response_meta = {
                    "ambiguous": True,
                    "ambiguous_matches": sorted(set(candidates)),
                }
            else:
                response_meta = {}
        else:
            response_meta = {}

        line = symbol_info.get("line")
        end_line = symbol_info.get("end_line")
        if line is None:
            return {
                "status": "error",
                "message": "Symbol found but line information is missing",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        corrected = line_adjustment
        if corrected and corrected.get("line") is not None:
            response_line_note = {
                "indexed_line": line,
                "indexed_end_line": end_line,
                "line_corrected_from_live_parse": True,
            }
            line = corrected["line"]
            end_line = corrected.get("end_line") or corrected["line"]
        else:
            response_line_note = {}

        effective_owner = owner
        if response_meta.get("ambiguous") and not effective_owner:
            # The lookup defaulted to the first matching owner; scope its
            # callers the same way so callers from sibling owners do not mix in.
            canonical = str(symbol_info.get("name") or "")
            if "." in canonical:
                effective_owner = canonical.rsplit(".", 1)[0]
        response: Dict[str, Any] = {
            "status": "success",
            "compact": compact,
            "symbol_name": symbol_name,
            "canonical_name": symbol_info.get("name", symbol_name),
            "match_type": match_type,
            "type": symbol_type,
            "file_path": lookup_path,
            "line": line,
            "end_line": end_line,
            "signature": symbol_info.get("signature"),
            "docstring": symbol_info.get("docstring"),
            "called_by": symbol_info.get("called_by", []),
            "cross_file_callers": self._find_cross_file_callers(
                lookup_path, symbol_name, owner=effective_owner,
            ),
        }
        response.update(response_line_note)
        if found_via_live_parse:
            # The deep index was missing this symbol (e.g. added after the
            # last build); the live parse found and located it.
            response["found_via_live_parse"] = True
            response["index_stale"] = True
        if response_meta:
            response.update(response_meta)
            response["ambiguity_hint"] = (
                f"Multiple symbols end with '{symbol_name}'; pass owner='<ClassName>' "
                "to select the intended one."
            )

        if compact:
            return response

        full_path = self._resolve_full_path(file_path)
        try:
            content = self._filesystem_tool.read_file_content(full_path)
        except (FileNotFoundError, OSError) as exc:
            return {
                "status": "error",
                "message": f"File could not be read: {exc}",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        except ValueError as exc:
            return {
                "status": "error",
                "message": str(exc),
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        except OSError as exc:
            return {
                "status": "error",
                "message": f"File could not be read: {exc}",
                "file_path": file_path,
                "symbol_name": symbol_name,
            }

        # Split on "\n" only (strip a trailing "\r"): matches the indexer's
        # tree-sitter/ast line semantics. `splitlines()` also breaks on \v,
        # \f, \u2028, \u2029, shifting line numbers on files containing them.
        lines = [ln[:-1] if ln.endswith("\r") else ln for ln in content.split("\n")]
        start_idx = line - 1
        if start_idx < 0 or start_idx >= len(lines):
            return {
                "status": "error",
                "message": (
                    f"Indexed line {line} is beyond the file's current length "
                    f"({len(lines)} lines); the index may be stale. "
                    "Run refresh_index or build_deep_index."
                ),
                "file_path": file_path,
                "symbol_name": symbol_name,
            }
        if end_line is None or end_line < line:
            from .file_edit_service import FileEditService as _FileEditService

            end_line = _FileEditService._estimate_block_end(lines, line)
            response["end_line"] = end_line
        end_idx = min(len(lines), end_line)
        code_lines = lines[start_idx:end_idx]
        truncated = len(code_lines) > MAX_SYMBOL_LINES
        if truncated:
            code_lines = code_lines[:MAX_SYMBOL_LINES]

        code = "\n".join(code_lines) + ("\n" if code_lines else "")
        response["truncated"] = truncated
        response["code"] = code
        if truncated:
            response["returned_lines"] = len(code_lines)
            response["truncation_note"] = (
                f"Showing the first {len(code_lines)} lines; use get_edit_region "
                "for a tighter excerpt or the remaining range."
            )
        return response

    def _live_line_correction(
        self,
        lookup_path: str,
        symbol_info: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Return live-parse line info when the indexed line has shifted.

        After a file is edited without re-indexing, the indexed ``line`` can
        point at the wrong code block. Parsing the single file on demand
        keeps ``get_symbol_body`` / ``get_edit_region`` accurate. The parse
        result is cached per (path, mtime, size) so repeated lookups on an
        unchanged file do not re-parse it.
        Returns None when the indexed line still matches (or the live parse
        cannot confirm the symbol).
        """
        indexed_line = symbol_info.get("line")
        canonical = str(symbol_info.get("name") or "")
        if indexed_line is None or not canonical:
            return None
        full_path = self._resolve_full_path(lookup_path)
        live_map = self._cached_live_symbol_lines(lookup_path, full_path)
        if not live_map:
            return None
        live = live_map.get(canonical)
        if not live:
            return None
        live_line, live_end = live
        if live_line is None:
            return None
        if live_line == indexed_line and (live_end is None or live_end == symbol_info.get("end_line")):
            return None
        return {"line": live_line, "end_line": live_end}

    def _live_symbol_names(self, lookup_path: str) -> Optional[set]:
        """Return canonical symbol names from a live parse, or None if unavailable."""
        full_path = self._resolve_full_path(lookup_path)
        live_map = self._cached_live_symbol_lines(lookup_path, full_path)
        if live_map is None:
            return None
        return set(live_map.keys())

    def _live_symbol_removed(self, lookup_path: str, canonical_name: str) -> bool:
        """True when a live parse succeeded and the indexed symbol is gone.

        When a file is edited to delete a symbol but the deep index has not
        been rebuilt, the index still lists the old line range. Returning an
        empty/wrong code block as if the symbol existed is worse than an
        explicit stale-index error.
        """
        if not lookup_path or not canonical_name:
            return False
        live_names = self._live_symbol_names(lookup_path)
        if live_names is None:
            # Parse failed or file unreadable: do not claim removal.
            return False
        return canonical_name not in live_names

    def _cached_live_symbol_lines(
        self, lookup_path: str, full_path: str,
    ) -> Optional[Dict[str, tuple]]:
        """Parse the file once per (mtime, size) and map canonical name -> (line, end_line).

        Returns None when the file could not be stat'ed, read, or parsed.
        An empty dict means the file parsed successfully but declares no
        symbols (so an indexed symbol really was deleted).
        """
        try:
            stat = os.stat(full_path)
        except OSError:
            return None
        key = (lookup_path, stat.st_mtime_ns, stat.st_size)
        with _LIVE_LINES_LOCK:
            cached = _LIVE_SYMBOL_LINES_CACHE.get(key)
        if cached is not None or key in _LIVE_SYMBOL_LINES_CACHE:
            return cached
        try:
            content = self._filesystem_tool.read_file_content(full_path)
        except Exception:
            return None
        live_map: Dict[str, tuple] = {}
        try:
            from ..indexing.strategies.strategy_factory import StrategyFactory

            ext = os.path.splitext(lookup_path)[1].lower()
            strategy = StrategyFactory().get_strategy(ext, file_path=lookup_path)
            symbols, _file_info = strategy.parse_file(lookup_path, content)
            for symbol_id, info in symbols.items():
                name = symbol_id.split("::", 1)[-1]
                line = getattr(info, "line", None)
                end_line = getattr(info, "end_line", None)
                if name and line is not None:
                    live_map[name] = (line, end_line)
        except Exception:
            return None
        with _LIVE_LINES_LOCK:
            # Bound the cache so long-running sessions do not accumulate entries.
            if len(_LIVE_SYMBOL_LINES_CACHE) >= 128:
                _LIVE_SYMBOL_LINES_CACHE.clear()
            _LIVE_SYMBOL_LINES_CACHE[key] = live_map
        return live_map

    def _live_file_summary(self, file_path: str) -> Dict[str, Any]:
        """Parse one file on demand when no deep index exists yet."""
        self._validate_analysis_request(file_path)
        full_path = self._resolve_full_path(file_path)
        try:
            content = self._filesystem_tool.read_file_content(full_path)
        except (FileNotFoundError, ValueError, OSError) as exc:
            return {"status": "error", "message": str(exc), "file_path": file_path}

        try:
            import os as _os

            from ..indexing.strategies.strategy_factory import StrategyFactory

            ext = _os.path.splitext(file_path)[1].lower()
            strategy = StrategyFactory().get_strategy(ext, file_path=file_path)
            symbols, _file_info = strategy.parse_file(file_path, content)
            language = getattr(_file_info, "language", None) or strategy.get_language_name()
        except Exception as exc:
            return {
                "status": "needs_deep_index",
                "parse_failed": True,
                "message": (
                    "Live parse failed (syntax error or unsupported construct): "
                    f"{exc}"
                ),
                "file_path": file_path,
            }

        functions, methods, classes = [], [], []
        for symbol_id, info in symbols.items():
            name = symbol_id.split("::", 1)[-1]
            item = {
                "name": name,
                "type": info.type,
                "line": info.line,
                "end_line": info.end_line,
                "signature": info.signature,
                "docstring": info.docstring,
                "called_by": list(info.called_by or []),
            }
            if info.type == "class":
                classes.append(item)
            elif info.type == "function":
                functions.append(item)
            else:
                methods.append(item)
        return {
            "status": "live_parse",
            "file_path": file_path,
            "live_parse": True,
            "language": language,
            "line_count": len(content.split("\n")),
            "functions": functions,
            "methods": methods,
            "classes": classes,
            "imports": [],
            "exports": [],
        }

    def _deep_index_available(self) -> bool:
        """Return True when a loaded deep index can serve symbol queries."""
        manager = get_index_manager()
        if manager is None:
            return False
        try:
            stats_fn = getattr(manager, "get_index_stats", None)
            if callable(stats_fn):
                stats = stats_fn() or {}
                if stats.get("status") == "loaded":
                    return True
                if stats.get("status") == "not_loaded":
                    return False
            is_loaded = getattr(manager, "_is_loaded", None)
            return bool(is_loaded) if is_loaded is not None else False
        except Exception:
            return False

    def _validate_analysis_request(self, file_path: str) -> None:
        if not file_path:
            raise ValueError(f"Invalid file path: {file_path}")
        if os.path.isabs(file_path):
            # An absolute path can only be analyzed when it resolves inside
            # the active project root; otherwise it is a file-disclosure hole.
            if not self.base_path:
                raise ValueError(
                    f"Absolute file paths like '{file_path}' are not allowed. "
                    "Call set_project_path first and use paths relative to the project root."
                )
            self._require_valid_file_path(file_path)
            return
        normalized = self._relative_index_path(file_path)
        if self.base_path:
            self._require_valid_file_path(normalized)
            full_path = os.path.join(self.base_path, normalized)
            if not os.path.exists(full_path):
                raise ValueError(f"File does not exist: {file_path}")

    def _find_symbol(
        self,
        summary: Dict[str, Any],
        symbol_name: str,
        owner: Optional[str] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        if owner and symbol_name.startswith(f"{owner}."):
            # Qualified input (``User.save``) together with owner=User.
            symbol_name = symbol_name[len(owner) + 1:]
        owner_qualified_names = [
            f"{candidate}.{symbol_name}" for candidate in _owner_candidates(owner)
        ]

        exact: Optional[tuple[Dict[str, Any], str]] = None
        owner_match: Optional[tuple[Dict[str, Any], str]] = None
        suffix: Optional[tuple[Dict[str, Any], str]] = None

        for pool_key, kind in (("functions", "function"), ("methods", "method"), ("classes", "class")):
            for item in summary.get(pool_key, []):
                name = item.get("name", "")
                if not name:
                    continue
                if name == symbol_name and exact is None:
                    exact = (item, kind)
                    continue
                if owner_qualified_names and any(
                    name == q or name.endswith(f".{q}") for q in owner_qualified_names
                ) and owner_match is None:
                    owner_match = (item, kind)
                    continue
                if kind != "class" and name.endswith(f".{symbol_name}") and suffix is None:
                    suffix = (item, kind)

        # When owner is supplied, only an owner-qualified match is valid:
        # falling back to a bare/suffix match would silently resolve a
        # different class's method (e.g. owner='Nope' returning User.save).
        if owner_match:
            item, kind = owner_match
            return item, kind, "owner_qualified"
        if owner:
            return None, None, None
        if exact:
            item, kind = exact
            return item, kind, "exact"
        if suffix:
            item, kind = suffix
            return item, kind, "qualified_suffix"
        return None, None, None

    def _find_symbol_elsewhere(
        self,
        file_path: str,
        symbol_name: str,
        owner: Optional[str] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        manager = get_index_manager()
        return find_symbol_elsewhere(manager, file_path, symbol_name, owner, limit)

    def _find_cross_file_callers(
        self,
        file_path: str,
        symbol_name: str,
        owner: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        refs = self._generic.find_references(
            symbol_name,
            definition_file=file_path,
            owner=owner,
        )
        if refs.get("status") != "success":
            return []

        callers: List[Dict[str, Any]] = []
        for ref in refs.get("references", []):
            caller_file = ref.get("file")
            if not caller_file or caller_file == file_path:
                continue

            usages = ref.get("usages") or []
            usage_types: List[str] = []
            seen_types: set = set()
            for usage in usages:
                u_type = usage.get("type")
                if u_type and u_type not in seen_types:
                    usage_types.append(u_type)
                    seen_types.add(u_type)

            first_usage = usages[0] if usages else {}

            callers.append(
                {
                    "file": caller_file,
                    "category": ref.get("category", "other"),
                    "count": ref.get("count", len(usages) or 1),
                    "usage_types": usage_types,
                    "line": first_usage.get("line"),
                    "text": first_usage.get("snippet"),
                    "in_symbol": first_usage.get("in_symbol"),
                }
            )
            if len(callers) >= 10:
                break
        return callers

    def _resolve_full_path(self, file_path: str) -> str:
        if isinstance(file_path, str):
            relative = self._relative_index_path(file_path)
            if os.path.isabs(relative):
                return relative
            if self.base_path:
                return os.path.join(self.base_path, relative)
            return relative
        return file_path
