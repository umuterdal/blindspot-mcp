"""Unified context engine for AI coding agents.

This service exposes a small, stable contract for understanding a project,
file, symbol, and change impact without forcing the agent to choose among
dozens of specialized tools.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .base_service import BaseService
from .code_intelligence_service import CodeIntelligenceService
from .generic_intelligence_service import GenericIntelligenceService
from ..adapters.project_structure import get_project_structure
from ..utils.validation import ValidationHelper


# Constructor / lifecycle hooks that exist on nearly every class and
# therefore carry no informational value when used as a grouping key
# for file-level ripple reasons. Filtering them prevents every class
# in the project from being falsely flagged as "related" because they
# all happen to define ``__construct`` / ``__init__``.
#
# FP guard: these names do remain in the symbol index and in direct
# call edges. We only suppress them from the ``file_impact`` fan-out
# pathway that groups files by shared symbol name.
# FN guard: if the user is actually editing a ctor itself, the target
# symbol resolver still finds it; callers continue to surface normally.
_GENERIC_HOOK_NAMES = frozenset({
    "__construct",
    "__destruct",
    "__init__",
    "__new__",
    "__call__",
    "__call",
    "constructor",
    # Synthetic per-file caller emitted by the PHP strategy for
    # top-level scripts. Carries no symbol semantics on its own, so it
    # must not surface as a "related file reason" even though it is a
    # real edge in the refs table.
    "__file_scope__",
})

_QUERY_AUXILIARY_TOKENS = {
    "test": frozenset({"test", "tests", "spec", "specs"}),
    "fixture": frozenset({"fixture", "fixtures", "eval", "evals"}),
    "example": frozenset({"example", "examples", "sample", "samples"}),
    "docs": frozenset({"doc", "docs", "documentation"}),
    "generated": frozenset({"generated", "build", "dist", "cache", "output"}),
}

_QUERY_PATH_ROLE_PRIORITY = {
    "source": 5,
    "test": 4,
    "docs": 3,
    "example": 2,
    "fixture": 1,
    "generated": 0,
}

_LANGUAGE_HINT_TOKENS = frozenset({
    "php", "python", "javascript", "typescript", "java", "kotlin",
    "dart", "flutter", "go", "golang", "zig", "csharp", "node",
    "nodejs", "reactnative", "ruby", "rust", "swift", "shell", "bash",
    "lua", "scala", "haskell", "cpp",
})

# Query language word -> file suffix it should boost. Tokens absent here
# (node, nodejs, reactnative, flutter) match by path name as before.
_LANGUAGE_TOKEN_SUFFIXES = {
    "php": "php",
    "python": "py",
    "javascript": "js",
    "typescript": "ts",
    "java": "java",
    "kotlin": "kt",
    "dart": "dart",
    "flutter": "dart",
    "go": "go",
    "golang": "go",
    "zig": "zig",
    "csharp": "cs",
    "ruby": "rb",
    "rust": "rs",
    "swift": "swift",
    "shell": "sh",
    "bash": "sh",
    "lua": "lua",
    "scala": "scala",
    "haskell": "hs",
    "cpp": "cpp",
}

_FRAMEWORK_QUERY_HINT_TOKENS = frozenset({
    "route", "routes", "router", "web", "api", "controller", "controllers",
    "middleware", "navigation", "screen", "page", "pages", "homepage",
    "home", "index", "bootstrap", "config", "entrypoint", "method",
})


def _is_generic_hook(symbol_name: Optional[str]) -> bool:
    if not symbol_name:
        return False
    short = symbol_name.rsplit(".", 1)[-1]
    return short in _GENERIC_HOOK_NAMES


def _tokenize_text(text: Optional[str]) -> List[str]:
    return [token.lower() for token in re.findall(r"\w+", text or "", flags=re.UNICODE)]


def _compact_token(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _classify_path_role(file_path: Optional[str]) -> str:
    normalized = (file_path or "").replace("\\", "/").lower()
    if not normalized:
        return "source"
    stripped = normalized.lstrip("./")
    segments = [segment for segment in stripped.split("/") if segment]
    if stripped.startswith(".blindspot/output/"):
        return "generated"
    if (
        stripped.startswith("tests/")
        or stripped.startswith("test/")
        or stripped.endswith("_test.go")
        or stripped.startswith("testdata/")
        or "/testdata/" in f"/{stripped}"
        or stripped.startswith("__tests__/")
        or "/tests/" in f"/{stripped}"
        or "/test/" in f"/{stripped}"
        or "/__tests__/" in f"/{stripped}"
        or stripped.startswith("src/test/")
        or stripped.startswith("src/androidtest/")
    ):
        return "test"
    if stripped.startswith("evals/fixtures/") or stripped.startswith("fixtures/"):
        return "fixture"
    if (
        stripped.startswith("examples/")
        or stripped.startswith("example/")
        or stripped.startswith("samples/")
        or stripped.startswith("sample/")
    ):
        return "example"
    if stripped.startswith("docs/") or stripped.startswith("doc/"):
        return "docs"
    return "source"


class ContextEngineService(BaseService):
    """Small, language-agnostic context surface for AI coding agents."""

    VALID_INTENTS = {"project", "file", "symbol", "before_edit", "impact"}
    VALID_CHANGE_TYPES = {"modify", "rename", "delete", "signature_change", "contract_change"}

    def __init__(self, ctx):
        super().__init__(ctx)
        self._generic = GenericIntelligenceService(ctx)
        self._code = CodeIntelligenceService(ctx)

    def get_context(
        self,
        target: Optional[str] = None,
        intent: str = "before_edit",
        symbol: Optional[str] = None,
        include_source: bool = True,
        max_related: int = 10,
        change_type: str = "modify",
        owner: Optional[str] = None,
        query: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return normalized project/code context for the requested intent.

        When ``query`` is supplied and ``target`` is not, the engine runs a
        BM25 search over indexed symbols and resolves target/symbol/owner
        from the top-ranked match. The resolution details are echoed back
        under ``query_resolution`` so callers can verify the inference.
        """
        if target is not None and not isinstance(target, str):
            return {
                "status": "error",
                "message": f"target must be a string file path (got {type(target).__name__}).",
            }
        if symbol is not None and not isinstance(symbol, str):
            return {
                "status": "error",
                "message": f"symbol must be a string (got {type(symbol).__name__}).",
            }
        if owner is not None and not isinstance(owner, str):
            return {
                "status": "error",
                "message": f"owner must be a string (got {type(owner).__name__}).",
            }
        if query is not None and not isinstance(query, str):
            return {
                "status": "error",
                "message": f"query must be a string (got {type(query).__name__}).",
            }
        # Trim accidental whitespace and stray leading/trailing dots on
        # symbol/owner (agents often copy "User.save." or " save " from prose).
        if isinstance(symbol, str):
            symbol = symbol.strip().strip(".")
            symbol = symbol or None
        if isinstance(owner, str):
            owner = owner.strip().strip(".")
            owner = owner or None
        if symbol or owner:
            # Normalize cross-language qualified forms once so symbol_context,
            # callers, ripple and impact all agree: "Class::method" (C++/Rust/
            # PHP), "Namespace\\Class::method" and "Namespace\\Class" owner
            # collapse to the indexed "Class.method" / "Class" form.
            from .code_intelligence_service import (
                _normalize_owner_input,
                _normalize_symbol_input,
            )

            if isinstance(symbol, str):
                normalized_symbol = _normalize_symbol_input(symbol)
                symbol = normalized_symbol or None
            if isinstance(owner, str):
                owner = _normalize_owner_input(owner)
        if isinstance(target, str):
            # Agents frequently paste paths with surrounding whitespace.
            target = target.strip()
        resolved_from_query: Optional[Dict[str, Any]] = None
        if query and not target:
            resolved_from_query = self._resolve_query_to_target(query)
            if resolved_from_query:
                target = resolved_from_query.get("target") or target
                # Explicit arguments win over query inference: passing
                # query="User save" together with symbol="Order.save" must
                # keep Order.save. An inferred owner belongs to the inferred
                # symbol, so drop it when the caller supplies their own
                # symbol (a qualified symbol carries its own owner).
                explicit_symbol = bool(symbol)
                explicit_owner = bool(owner)
                if not symbol:
                    symbol = resolved_from_query.get("symbol") or symbol
                if not owner and not explicit_symbol:
                    owner = resolved_from_query.get("owner") or owner
                if symbol and resolved_from_query.get("symbol") != symbol:
                    resolved_from_query["overridden_symbol"] = resolved_from_query.get("symbol")
                    resolved_from_query["symbol"] = symbol
                    self._mark_query_override(resolved_from_query, "symbol", symbol)
                if explicit_symbol and not explicit_owner and resolved_from_query.get("owner"):
                    resolved_from_query["overridden_owner"] = resolved_from_query.get("owner")
                    resolved_from_query["owner"] = None
                    self._mark_query_override(resolved_from_query, "owner", None)
                elif owner and resolved_from_query.get("owner") != owner:
                    resolved_from_query["overridden_owner"] = resolved_from_query.get("owner")
                    resolved_from_query["owner"] = owner
                    self._mark_query_override(resolved_from_query, "owner", owner)
        elif query and target and not symbol:
            # Both target and query given but no symbol: use the query to
            # infer a symbol only when its top match lives in the same file,
            # so the query is not silently discarded.
            inferred = self._resolve_query_to_target(query)
            if inferred:
                inferred_target = str(inferred.get("target") or "").replace("\\", "/")
                given_target = str(target).replace("\\", "/")
                while given_target.startswith("./"):
                    given_target = given_target[2:]
                if inferred_target == given_target and inferred.get("symbol"):
                    resolved_from_query = dict(inferred)
                    resolved_from_query["target"] = target
                    resolved_from_query["scope"] = "within_target"
                    symbol = inferred.get("symbol") or symbol
                    if not owner:
                        owner = inferred.get("owner") or owner
                    elif inferred.get("owner") and inferred.get("owner") != owner:
                        resolved_from_query["overridden_owner"] = inferred.get("owner")
                        resolved_from_query["owner"] = owner
                        self._mark_query_override(resolved_from_query, "owner", owner)

        if intent is not None and not isinstance(intent, str):
            return {
                "status": "error",
                "message": f"intent must be a string (got {type(intent).__name__}).",
            }
        if change_type is not None and not isinstance(change_type, str):
            return {
                "status": "error",
                "message": f"change_type must be a string (got {type(change_type).__name__}).",
            }
        normalized_intent = (intent or "before_edit").strip().lower()
        if normalized_intent not in self.VALID_INTENTS:
            return {
                "status": "error",
                "message": f"Unsupported intent '{intent}'. Valid intents: {sorted(self.VALID_INTENTS)}",
            }
        normalized_change_type = (change_type or "modify").strip().lower()
        if normalized_change_type not in self.VALID_CHANGE_TYPES:
            return {
                "status": "error",
                "message": (
                    f"Unsupported change_type '{change_type}'. "
                    f"Valid change types: {sorted(self.VALID_CHANGE_TYPES)}"
                ),
            }
        if isinstance(max_related, bool) or not isinstance(max_related, int) or max_related < 1:
            return {
                "status": "error",
                "message": (
                    f"max_related must be a positive integer (got {max_related!r}); "
                    "use 1-50 to bound callers/related files."
                ),
            }
        if max_related > 50:
            max_related = 50

        structure = self._get_structure()
        if not structure:
            return {"status": "error", "message": "Project path not set"}

        response: Dict[str, Any] = {
            "status": "success",
            "intent": normalized_intent,
            "change_type": normalized_change_type,
            "project": {
                "root_name": os.path.basename(structure.project_path.rstrip(os.sep)),
                "language": structure.language or "unknown",
                "framework": structure.framework or "none",
                "scan_dirs": structure.scan_dirs,
            },
            "target": {
                "file_path": target,
                "symbol": symbol,
                "owner": owner,
                "canonical_symbol": None,
                "category": structure.categorize_file(target) if target else None,
            },
            "overview": "",
            "file_context": {},
            "symbol_context": {},
            "relationship_context": {},
            "impact_context": {},
            "direct_callers": [],
            "indirect_dependents": [],
            "blast_radius": {},
            "risk_reasons": [],
            "safe_edit_hints": [],
            "related_files": [],
            "related_file_reasons": [],
            "relationship_buckets": {"certain": [], "probable": [], "inferred": []},
            "missing_context": [],
            "confidence": "high",
            "confidence_details": {},
            "edit_plan": {},
            "suggested_next_steps": [],
        }

        if resolved_from_query:
            response["query_resolution"] = resolved_from_query

        if normalized_intent == "project":
            snapshot = self._generic.get_project_snapshot()
            response["project_snapshot"] = self._compact_project_snapshot(snapshot)
            response["overview"] = self._build_project_overview(snapshot, structure)
            freshness = self._get_index_freshness()
            if freshness.get("status") == "stale":
                response["index_freshness"] = freshness
                response["missing_context"].append("stale_index")
            metrics = (response["project_snapshot"] or {}).get("metrics", {})
            if not metrics.get("total_files"):
                response["missing_context"].append("no_indexed_files")
            elif not self._deep_index_available():
                # The snapshot's class/hotspot/import data comes from the deep
                # index; without it the project view is only file counts.
                response["missing_context"].append("deep_index")
            if "deep_index" in response["missing_context"]:
                response["suggested_next_steps"] = [
                    "Call build_deep_index() to unlock class, hotspot, and import-graph data in the snapshot.",
                    "Use get_context(target='path/to/file', intent='before_edit') before modifying important code.",
                ]
            else:
                response["suggested_next_steps"] = [
                    "Use get_context(target='path/to/file', intent='before_edit') before modifying important code.",
                    "Use search_code() only when the returned related_files are not enough.",
                ]
            response["confidence_details"] = self._build_confidence_details(response)
            response["confidence"] = response["confidence_details"]["level"]
            if "no_indexed_files" in response["missing_context"]:
                response["suggested_next_steps"].insert(
                    0, "Set a project path with indexed source files (set_project_path / refresh_index)."
                )
            if "stale_index" in response["missing_context"]:
                response["suggested_next_steps"].insert(
                    0, "Call refresh_index or build_deep_index to refresh the outdated index."
                )
            return response

        if not target:
            if query:
                candidates = self._list_query_candidates(query)
                if candidates:
                    top_names = [
                        item.get("short_name") or item.get("symbol_id")
                        for item in candidates[:3]
                    ]
                    message = (
                        "Query matched several candidates without a clear winner "
                        f"({', '.join(str(n) for n in top_names)}). "
                        "Pass target=<file> (and symbol=/owner=) explicitly, "
                        "or make the query more specific."
                    )
                else:
                    message = (
                        "No indexed symbol matched the query strongly enough to "
                        "resolve a target. Run build_deep_index() or refine the query."
                    )
                return {
                    "status": "needs_target",
                    "message": message,
                    "query": query,
                    "query_candidates": candidates,
                }
            return {
                "status": "error",
                "message": "target is required for intents: file, symbol, before_edit, impact",
            }

        # Validate target before touching the filesystem: a traversal path
        # (`../../etc/passwd`) currently raises a bare ValueError from the
        # code-intelligence layer instead of returning a structured error.
        path_error = ValidationHelper.validate_file_path(target, structure.project_path)
        if path_error:
            return {"status": "error", "message": path_error, "target": {"file_path": target}}

        full_path = os.path.join(structure.project_path, target)
        if os.path.isabs(target):
            # Agents frequently pass absolute paths inside the repo. The
            # index stores relative POSIX paths, so normalize before any
            # lookup (the validation above already enforced containment).
            try:
                rel = os.path.relpath(os.path.realpath(target), os.path.realpath(structure.project_path))
                if rel and not rel.startswith(".."):
                    target = rel.replace(os.sep, "/")
                    full_path = os.path.join(structure.project_path, target)
                    response["target"]["file_path"] = target
            except ValueError:
                pass
        else:
            # Normalize backslash separators, duplicate slashes and leading
            # "./" so "app\\models.py" / "app//models.py" hit indexed paths.
            normalized_target = target.replace("\\", "/")
            while "//" in normalized_target:
                normalized_target = normalized_target.replace("//", "/")
            while normalized_target.startswith("./"):
                normalized_target = normalized_target[2:]
            # Collapse in-project dot segments ("app/../app/models.py") so the
            # indexed lookup sees the canonical path. The traversal check above
            # already rejected any path that escapes the project root.
            collapsed_target = os.path.normpath(normalized_target) if normalized_target else normalized_target
            if collapsed_target and collapsed_target != ".":
                normalized_target = collapsed_target.replace(os.sep, "/")
            if normalized_target and normalized_target != target:
                target = normalized_target
                full_path = os.path.join(structure.project_path, target)
                response["target"]["file_path"] = target
        if os.path.isdir(full_path):
            return {
                "status": "error",
                "message": (
                    f"'{target}' is a directory; get_context expects a file path. "
                    "Use find_files(pattern) to locate a file, then pass it as target."
                ),
                "target": {"file_path": target},
            }
        if not os.path.isfile(full_path):
            return {"status": "error", "message": f"File not found: {target}"}

        base_context = self._generic.get_context_for_edit(
            target, symbol if symbol else None, owner=owner,
        )
        if base_context.get("status") != "success":
            return base_context

        file_summary = self._code.analyze_file(target)
        if file_summary.get("status") == "needs_deep_index":
            live_summary = self._code._live_file_summary(target)
            if live_summary.get("status") == "error":
                # Binary/undecodable files cannot be parsed; report the real
                # reason instead of an empty success envelope.
                return {
                    "status": "error",
                    "message": live_summary.get("message", "File could not be read"),
                    "target": {"file_path": target},
                }
            if live_summary.get("status") == "live_parse":
                if self._deep_index_available():
                    # The deep index exists but does not know this file (e.g. it
                    # was created after the last build). File-level context is
                    # still useful: derive it from a live parse of the file.
                    file_summary = live_summary
            elif live_summary.get("parse_failed") or self._deep_index_available():
                # The file's live parse failed (syntax error or unsupported
                # construct). Tell the agent instead of silently returning an
                # empty file.
                response["missing_context"].append("parse_error")
            else:
                response["missing_context"].append("deep_index")

        response["file_context"] = self._build_file_context(target, structure, base_context, file_summary)

        if normalized_intent == "symbol" and not symbol:
            # Explicit symbol intent without a symbol would otherwise return a
            # bland file-only response with no hint why callers are empty.
            response["missing_context"].append("symbol")
        if symbol:
            response["symbol_context"] = self._build_symbol_context(
                target=target,
                symbol=symbol,
                include_source=include_source,
                max_related=max_related,
                owner=owner,
            )
            if not response["symbol_context"].get("found", False):
                response["missing_context"].append(f"symbol:{symbol}")
            elif response["symbol_context"].get("ambiguous"):
                # Tell the agent (and confidence scoring) that the symbol
                # name resolved to several classes and owner= is needed.
                response["missing_context"].append(f"ambiguous_symbol:{symbol}")

            if not response["symbol_context"].get("index_stale"):
                # When a live parse confirmed the symbol was deleted, the
                # index's caller edges belong to the removed symbol; do not
                # surface them as active impact data.
                symbol_change = self._generic.get_symbol_change_context(
                    target,
                    symbol,
                    change_type=normalized_change_type,
                    max_related=max_related,
                    owner=owner,
                )
                if symbol_change.get("status") == "success":
                    if response["symbol_context"].get("found"):
                        response["target"]["canonical_symbol"] = symbol_change.get(
                            "canonical_symbol",
                            response["symbol_context"].get("canonical_name"),
                        )
                    response["direct_callers"] = symbol_change.get("direct_callers", [])
                    response["indirect_dependents"] = symbol_change.get("indirect_dependents", [])
                    response["blast_radius"] = symbol_change.get("blast_radius", {})
                    response["risk_reasons"] = symbol_change.get("risk_reasons", [])
                    response["safe_edit_hints"] = symbol_change.get("safe_edit_hints", [])
            elif response["symbol_context"].get("found_via_live_parse"):
                # Symbol exists on disk but was never indexed (e.g. added
                # since the last build); the index has no caller data for it.
                response["risk_reasons"] = [
                    f"Symbol '{symbol}' was found by live parse but is missing from the deep index; "
                    "call build_deep_index() to compute callers and impact."
                ]

        symbol_context = response.get("symbol_context") or {}
        symbol_removed = bool(symbol_context.get("index_stale")) and not symbol_context.get("found")
        symbol_live_only = bool(symbol_context.get("found_via_live_parse"))
        effective_owner = owner
        if not effective_owner and symbol and not symbol_removed:
            canonical = symbol_context.get("canonical_name") or ""
            if "." in canonical:
                effective_owner = canonical.rsplit(".", 1)[0]
        response["relationship_context"] = self._build_relationship_context(
            base_context=base_context,
            symbol=None if (symbol_removed or symbol_live_only) else symbol,
            max_related=max_related,
            direct_callers=response["direct_callers"],
            indirect_dependents=response["indirect_dependents"],
            definition_file=target,
            owner=effective_owner,
        )
        if symbol_removed:
            # Impact data was computed from the stale index for a symbol that
            # a live parse no longer finds; do not surface it as current.
            response["impact_context"] = {}
        elif symbol_live_only:
            # Symbol exists on disk but the index has no impact data for it.
            response["impact_context"] = {}
        else:
            response["impact_context"] = self._build_impact_context(
                base_context=base_context,
                intent=normalized_intent,
                symbol=symbol,
                owner=effective_owner,
            )
        response["related_file_reasons"] = self._build_related_file_reasons(
            target=target,
            symbol_context=response["symbol_context"],
            relationship_context=response["relationship_context"],
            impact_context=response["impact_context"],
            direct_callers=response["direct_callers"],
            indirect_dependents=response["indirect_dependents"],
            max_related=max_related,
        )
        response["related_files"] = self._collect_related_files(
            relationship_context=response["relationship_context"],
            impact_context=response["impact_context"],
            direct_callers=response["direct_callers"],
            indirect_dependents=response["indirect_dependents"],
            max_related=max_related,
            target=target,
            related_file_reasons=response["related_file_reasons"],
        )
        response["relationship_buckets"] = self._build_relationship_buckets(
            response["related_file_reasons"]
        )
        self._append_cochange_risk(response, target)
        # Freshness must be known before confidence is scored so stale_index
        # is reflected in missing_context and the score itself.
        freshness = self._get_index_freshness(focus_files=[target] if target else None)
        if freshness.get("status") == "stale":
            response["index_freshness"] = freshness
            response["missing_context"].append("stale_index")
        response["confidence_details"] = self._build_confidence_details(response)
        if freshness.get("status") == "stale":
            response["confidence_details"].setdefault("inferred_assumptions", []).append(
                f"{freshness.get('changed_files')} indexed files changed after the deep index was built; "
                "callers and blast radius may be outdated."
            )
        response["confidence"] = response["confidence_details"]["level"]
        response["edit_plan"] = self._build_edit_plan(response)
        response["overview"] = self._build_target_overview(response)
        symbol_found = bool((response.get("symbol_context") or {}).get("found"))
        response["suggested_next_steps"] = self._build_next_steps(
            intent=normalized_intent,
            has_symbol=symbol_found,
            missing_context=response["missing_context"],
            change_type=normalized_change_type,
            symbol_context=response.get("symbol_context") or {},
        )
        return response

    def _deep_index_available(self) -> bool:
        """Return True when a loaded deep index can serve symbol queries."""
        manager = self.index_manager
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

    def _get_index_freshness(self, focus_files: Optional[List[str]] = None) -> Dict[str, Any]:
        """Return freshness metadata for the deep index, or an empty dict."""
        manager = self.index_manager
        freshness_fn = getattr(manager, "get_index_freshness", None)
        if not callable(freshness_fn):
            return {}
        try:
            try:
                freshness = freshness_fn(focus_files=focus_files)
            except TypeError:
                freshness = freshness_fn()
        except Exception:
            return {}
        return freshness if isinstance(freshness, dict) else {}

    def _get_structure(self):
        base = self.base_path
        if not base or not os.path.isdir(base):
            return None
        # Cache per (path, mtime) so one get_context does not re-run
        # get_project_structure (config read + workspace globs) 7+ times.
        try:
            mtime = os.path.getmtime(os.path.join(base, ".blindspot.yaml"))
        except OSError:
            mtime = None
        key = (base, mtime)
        cached = getattr(self, "_structure_cache_entry", None)
        if cached and cached[0] == key:
            return cached[1]
        structure = get_project_structure(base)
        self._structure_cache_entry = (key, structure)
        return structure

    def _compact_project_snapshot(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        if snapshot.get("status") != "success":
            return snapshot

        return {
            "metrics": snapshot.get("metrics", {}),
            "hotspots": snapshot.get("hotspots", [])[:10],
            "top_classes": snapshot.get("classes", [])[:20],
            "import_graph": snapshot.get("import_graph", {}),
        }

    def _build_project_overview(self, snapshot: Dict[str, Any], structure) -> str:
        metrics = snapshot.get("metrics", {})
        total_files = metrics.get("total_files", 0)
        by_category = metrics.get("by_category", {})
        category_summary = ", ".join(
            f"{name}:{count}" for name, count in sorted(by_category.items())[:4]
        )
        if not category_summary:
            category_summary = "no categorized directories detected"
        return (
            f"{structure.language or 'unknown'} / {structure.framework or 'none'} project with "
            f"{total_files} indexed source files. Primary categories: {category_summary}."
        )

    def _build_file_context(
        self,
        target: str,
        structure,
        base_context: Dict[str, Any],
        file_summary: Dict[str, Any],
    ) -> Dict[str, Any]:
        summary = base_context.get("file_summary", {})
        if not summary and isinstance(file_summary, dict) and file_summary.get("status") == "live_parse":
            # A file added after the last deep index build: the base context
            # has no indexed summary, so derive the lists from the live parse
            # instead of returning an empty file_context.
            summary = {
                "classes": [item.get("name") for item in file_summary.get("classes", []) if item.get("name")],
                "functions": [item.get("name") for item in file_summary.get("functions", []) if item.get("name")],
                "methods": [item.get("name") for item in file_summary.get("methods", []) if item.get("name")],
                "imports": file_summary.get("imports", [])[:20],
                "line_count": file_summary.get("line_count"),
            }
        line_count = summary.get("line_count")
        if not line_count and isinstance(file_summary, dict):
            line_count = file_summary.get("line_count")

        return {
            "file_path": target,
            "category": base_context.get("category") or structure.categorize_file(target) or "other",
            "language": summary.get("language") or (file_summary.get("language") if isinstance(file_summary, dict) else None),
            "line_count": line_count,
            "classes": summary.get("classes", [])[:20],
            "functions": summary.get("functions", [])[:20],
            "methods": summary.get("methods", [])[:20],
            "imports": summary.get("imports", [])[:20],
        }

    def _find_symbol_elsewhere(
        self,
        target: str,
        symbol: str,
        owner: Optional[str] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """Locate the requested symbol in other indexed files."""
        from .code_intelligence_service import find_symbol_elsewhere

        return find_symbol_elsewhere(self.index_manager, target, symbol, owner, limit)

    def _build_symbol_context(
        self,
        target: str,
        symbol: str,
        include_source: bool,
        max_related: int,
        owner: Optional[str] = None,
    ) -> Dict[str, Any]:
        body = self._code.get_symbol_body(
            target,
            symbol,
            compact=not include_source,
            owner=owner,
        )
        found = body.get("status") == "success"
        result: Dict[str, Any] = {
            "found": found,
            "symbol": symbol,
        }

        if not found:
            result["message"] = body.get("message", f"Symbol '{symbol}' not found")
            if body.get("index_stale"):
                # The symbol was deleted from the file but the deep index has
                # not been rebuilt yet; tell callers the index is stale.
                result["index_stale"] = True
            if body.get("parse_error"):
                # The file itself could not be parsed; distinguish this from
                # a genuine "symbol not found" in a valid file.
                result["parse_error"] = True
            if body.get("symbol_lookup_unavailable"):
                # Document/config file: no code symbols exist, so a line-range
                # read or text search is the right next move.
                result["symbol_lookup_unavailable"] = True
                if body.get("language"):
                    result["language"] = body["language"]
            elsewhere = self._find_symbol_elsewhere(target, symbol, owner)
            if elsewhere:
                result["found_elsewhere"] = elsewhere
            return result

        result.update(
            {
                "type": body.get("type"),
                "line": body.get("line"),
                "end_line": body.get("end_line"),
                "signature": body.get("signature"),
                "canonical_name": body.get("canonical_name", symbol),
                "match_type": body.get("match_type", "unknown"),
                "lookup_candidates": self._build_lookup_candidates(symbol, body.get("canonical_name")),
            }
        )
        if body.get("line_corrected_from_live_parse"):
            # The deep index line was stale; the live parse moved the symbol.
            # Surface it so the agent knows the index needs a refresh.
            result["line_corrected_from_live_parse"] = True
            if body.get("indexed_line") is not None:
                result["indexed_line"] = body["indexed_line"]
        if body.get("found_via_live_parse"):
            # The symbol did not exist in the deep index (e.g. added after
            # the last build) but a live parse found it.
            result["found_via_live_parse"] = True
            result["index_stale"] = True

        cross_file_callers = body.get("cross_file_callers", [])[:max_related]
        if cross_file_callers:
            result["callers"] = cross_file_callers
        called_by = body.get("called_by") or []
        if isinstance(called_by, list) and called_by:
            # Same-file callers (e.g. Pricing.total -> Pricing.rate). They are
            # excluded from cross-file direct_callers, so surface them here or
            # an editor updating the signature would miss them.
            result["called_by"] = called_by[:max_related]
            normalized_target = str(target or "").replace("\\", "/")
            while normalized_target.startswith("./"):
                normalized_target = normalized_target[2:]
            prefix = f"{normalized_target}::"
            same_file_callers = sorted({
                str(entry)[len(prefix):]
                for entry in called_by
                if isinstance(entry, str) and entry.replace("\\", "/").startswith(prefix)
            })
            if same_file_callers:
                result["same_file_callers"] = same_file_callers[:max_related]
                result["same_file_callers_total"] = len(same_file_callers)
        if body.get("ambiguous"):
            # Surface ambiguity in get_context too, so agents pass owner=
            # instead of silently reading the first class's callers.
            result["ambiguous"] = True
            result["ambiguous_matches"] = body.get("ambiguous_matches", [])
            if body.get("ambiguity_hint"):
                result["ambiguity_hint"] = body["ambiguity_hint"]
        if include_source and body.get("code"):
            result["source_excerpt"] = body.get("code")
            if body.get("truncated"):
                # The excerpt is clipped; say so instead of letting the agent
                # treat it as the whole symbol body.
                result["source_excerpt_truncated"] = True
                if body.get("returned_lines") is not None:
                    result["source_excerpt_lines"] = body.get("returned_lines")
                if body.get("truncation_note"):
                    result["truncation_note"] = body["truncation_note"]
        return result

    def _build_relationship_context(
        self,
        base_context: Dict[str, Any],
        symbol: Optional[str],
        max_related: int,
        direct_callers: Optional[List[Dict[str, Any]]] = None,
        indirect_dependents: Optional[List[Dict[str, Any]]] = None,
        definition_file: Optional[str] = None,
        owner: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build relationship_context without duplicating top-level fields.

        ``direct_callers`` and ``indirect_dependents`` live on the root
        response; they are intentionally *not* echoed here. A compact
        ``references`` summary is included only when the symbol produced
        cross-file callers and only if it adds files beyond those already
        in ``direct_callers``.
        """
        relationships: Dict[str, Any] = {}

        class_hierarchy = base_context.get("class_hierarchy")
        if class_hierarchy:
            relationships["class_hierarchy"] = class_hierarchy

        if symbol:
            caller_files = {
                item.get("file") for item in (direct_callers or [])
                if item.get("file")
            }
            refs = self._generic.find_references(
                symbol,
                definition_file=definition_file,
                context_filter=owner,
                owner=owner,
            )
            extra_files = [
                {
                    "file": ref.get("file"),
                    "category": ref.get("category"),
                    "count": ref.get("count"),
                }
                for ref in refs.get("references", [])[:max_related]
                if ref.get("file") and ref.get("file") not in caller_files
            ]
            if extra_files:
                relationships["references"] = {
                    "total": refs.get("total", 0),
                    "files": extra_files,
                }

        return relationships

    @staticmethod
    def _impact_entry_matches_symbol(
        entry_symbol: Optional[str],
        symbol: Optional[str],
        owner: Optional[str],
    ) -> bool:
        """Return True when a file-impact entry belongs to the queried symbol.

        ``top_symbols`` comes from file-level impact analysis and lists every
        symbol defined in the file. When the request targets one symbol (or a
        class), entries for sibling classes/functions must not leak into
        ``impact_context``/``related_files``.
        """
        if not entry_symbol or not symbol:
            return True
        parts = [part for part in str(entry_symbol).split(".") if part]
        if not parts:
            return True
        target_parts = [part for part in str(symbol).split(".") if part]
        if not target_parts:
            return True
        if owner:
            owner_parts = [part for part in str(owner).split(".") if part]
            full = owner_parts + target_parts
            return parts[-len(full):] == full
        # No owner: match a trailing run that equals the symbol name (method
        # or function), or a class segment at the head of the entry (e.g.
        # ``User.__init__`` for ``User``) without matching a different class
        # with a shared prefix (``UserService``).
        if len(target_parts) > 1:
            return parts == target_parts or parts[-len(target_parts):] == target_parts
        return target_parts[0] in parts

    def _build_impact_context(
        self,
        base_context: Dict[str, Any],
        intent: str,
        symbol: Optional[str],
        owner: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build impact_context without duplicating top-level fields.

        Top-level ``blast_radius``, ``risk_reasons`` and ``safe_edit_hints``
        remain the canonical source; they are not echoed back here.
        """
        impact: Dict[str, Any] = {}
        impact_summary = base_context.get("impact_summary")
        if impact_summary:
            if symbol and isinstance(impact_summary, dict):
                scoped = dict(impact_summary)
                scoped["top_symbols"] = [
                    item for item in impact_summary.get("top_symbols", []) or []
                    if self._impact_entry_matches_symbol(
                        item.get("symbol"), symbol, owner,
                    )
                ]
                impact_summary = scoped
            impact["file_impact"] = impact_summary

        ripple = base_context.get("ripple_effect")
        if symbol and ripple and intent in {"file", "before_edit", "impact", "symbol"}:
            impact["symbol_impact"] = ripple

        return impact

    def _build_related_file_reasons(
        self,
        target: str,
        symbol_context: Dict[str, Any],
        relationship_context: Dict[str, Any],
        impact_context: Dict[str, Any],
        max_related: int,
        direct_callers: Optional[List[Dict[str, Any]]] = None,
        indirect_dependents: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        reasons: Dict[str, Dict[str, Any]] = {
            target: {
                "file": target,
                "role": "definition",
                "certainty": "certain",
                "evidence_type": "definition",
                "evidence_strength": "strong",
                "reason": (
                    f"Defines symbol '{symbol_context.get('canonical_name') or symbol_context.get('symbol')}'."
                    if symbol_context.get("found")
                    else "Primary file under edit."
                ),
                "priority": 100,
            }
        }

        for item in direct_callers or []:
            file_path = item.get("file")
            if not file_path:
                continue
            strongest = item.get("strongest_usage", "reference")
            evidence_source = str(item.get("evidence_source") or "scan").lower()
            category = str(item.get("category") or "other").lower()
            framework_role = self._framework_role_for_file(file_path, category)
            # Split file-scope (synthetic PHP ``__file_scope__``) callers
            # into a distinct role. They carry a real cross-file edge
            # but represent procedural entry-point wiring rather than an
            # in-method invocation, so the agent should weigh them lower
            # than a normal method_call direct_caller when sequencing an
            # edit.
            if framework_role and strongest in {"module_script", "method_call", "reference"}:
                reasons[file_path] = {
                    "file": file_path,
                    "role": framework_role,
                    "certainty": "probable",
                    "evidence_type": "framework_wiring",
                    "evidence_strength": "medium",
                    "reason": (
                        "Framework bootstrap/router wiring references the target "
                        f"via {strongest} evidence."
                    ),
                    "priority": 82,
                }
            elif strongest == "module_script":
                reasons[file_path] = {
                    "file": file_path,
                    "role": "file_scope_caller",
                    "certainty": "certain",
                    "evidence_type": "cross_file_reference",
                    "evidence_strength": "strong",
                    "reason": (
                        "References target from a top-level/module script "
                        "(procedural entry-point, not inside a function)."
                    ),
                    "priority": 80,
                }
            else:
                is_strong_direct = (
                    evidence_source == "index"
                    or strongest in {
                        "extends_or_implements", "import", "instantiation",
                        "static_call", "type_hint",
                    }
                )
                if category == "migrations" and strongest in {"method_call", "reference"}:
                    is_strong_direct = False
                certainty = "certain" if is_strong_direct else "probable"
                evidence_strength = "strong" if is_strong_direct else "medium"
                priority = 90 if is_strong_direct else 78
                reason = f"Calls or references the target symbol directly via {strongest}."
                if not is_strong_direct:
                    reason = (
                        f"Likely reaches the target via {strongest}, but the evidence is "
                        f"{'scan-only' if evidence_source != 'index' else 'weakly-typed'}."
                    )
                if category == "migrations" and strongest in {"method_call", "reference"}:
                    reason = (
                        f"Mentions the target via a generic {strongest} in migration/schema code; "
                        "treat as supporting evidence, not a guaranteed caller."
                    )
                reasons[file_path] = {
                    "file": file_path,
                    "role": "direct_caller",
                    "certainty": certainty,
                    "evidence_type": "cross_file_reference",
                    "evidence_strength": evidence_strength,
                    "reason": reason,
                    "priority": priority,
                }

        for item in indirect_dependents or []:
            file_path = item.get("file")
            if not file_path:
                continue
            via = ", ".join(item.get("via", [])[:2]) or "an intermediate caller"
            category = str(item.get("category") or "")
            framework_role = self._framework_role_for_file(file_path, category)
            reasons[file_path] = {
                "file": file_path,
                "role": framework_role or "indirect_dependent",
                "certainty": "probable",
                "evidence_type": "framework_wiring" if framework_role else "dependency_expansion",
                "evidence_strength": "medium",
                "reason": (
                    f"Framework wiring reaches the target through {via}."
                    if framework_role else
                    f"Depends on a direct caller through {via}."
                ),
                "priority": 75 if framework_role else 70,
            }

        for file_path in impact_context.get("symbol_impact", {}).get("top_files", []) or []:
            if file_path and file_path not in reasons:
                reasons[file_path] = {
                    "file": file_path,
                    "role": "ripple",
                    "certainty": "probable",
                    "evidence_type": "ripple_model",
                    "evidence_strength": "medium",
                    "reason": "Appears in the ripple-effect summary for this symbol.",
                    "priority": 60,
                }

        for item in impact_context.get("file_impact", {}).get("top_symbols", []) or []:
            symbol_name = item.get("symbol")
            # Skip generic lifecycle hooks: every class declares
            # ``__construct`` / ``__init__``, so grouping files by that
            # shared symbol name produces only noise.
            if _is_generic_hook(symbol_name):
                continue
            for file_path in item.get("files", []) or []:
                if file_path and file_path not in reasons:
                    category = self._get_structure().categorize_file(file_path) or "other"
                    framework_role = self._framework_role_for_file(file_path, category)
                    reasons[file_path] = {
                        "file": file_path,
                        "role": framework_role or "file_impact",
                        "certainty": "probable",
                        "evidence_type": "framework_wiring" if framework_role else "file_impact",
                        "evidence_strength": "medium",
                        "reason": (
                            f"Framework wiring references file-level symbol '{symbol_name}'."
                            if framework_role else
                            f"References file-level symbol '{symbol_name}'."
                        ),
                        "priority": 55 if framework_role else 50,
                    }

        for item in self._framework_related_files(
            target=target,
            symbol_context=symbol_context,
            direct_callers=direct_callers or [],
            max_related=max_related,
        ):
            file_path = item.get("file")
            if not file_path or file_path in reasons:
                continue
            reasons[file_path] = item

        # Co-change signal: files that historically move together with the
        # target. Lower priority than direct/indirect call graph but strong
        # enough to surface tests & siblings the static graph cannot see.
        for peer in self._cochange_peers(target, limit=max_related):
            file_path = peer.get("peer") or peer.get("file")
            if not file_path or file_path in reasons:
                continue
            count = peer.get("count", 0)
            reasons[file_path] = {
                "file": file_path,
                "role": "co_change",
                "certainty": "inferred",
                "evidence_type": "history",
                "evidence_strength": "light",
                "reason": (
                    f"Changed together with the target in {count} recent commits "
                    f"(last {peer.get('last_seen', 'unknown')})."
                ),
                    "priority": 40,
                }

        self._upgrade_framework_related_reasons(
            reasons=reasons,
            target=target,
            symbol_context=symbol_context,
            direct_callers=direct_callers or [],
        )

        # Semantic fallback: when the structural + co-change signal is thin
        # (very few related files found) blend in BM25 top hits so the agent
        # is not left blind. Only kicks in when the structural lane is weak
        # to avoid polluting strong results with tangential matches.
        structural_count = sum(
            1 for r in reasons.values()
            if r.get("role") in {"direct_caller", "indirect_dependent", "ripple", "file_impact"}
        )
        if structural_count < 3 and symbol_context.get("found"):
            for hit in self._semantic_peers(target, symbol_context, limit=max_related):
                file_path = hit.get("file")
                if not file_path or file_path in reasons:
                    continue
                reasons[file_path] = {
                    "file": file_path,
                    "role": "semantic_related",
                    "certainty": "inferred",
                    "evidence_type": "semantic_search",
                    "evidence_strength": "light",
                    "reason": (
                        f"Semantically related to the target "
                        f"(match '{hit.get('short_name')}', score {hit.get('score')})."
                    ),
                    "priority": 30,
                }

        ranked = sorted(
            reasons.values(),
            key=lambda item: (int(item.get("priority", 0)), item.get("file", "")),
            reverse=True,
        )
        return ranked[:max_related]

    def _upgrade_framework_related_reasons(
        self,
        reasons: Dict[str, Dict[str, Any]],
        target: str,
        symbol_context: Dict[str, Any],
        direct_callers: List[Dict[str, Any]],
    ) -> None:
        structure = self._get_structure()
        if not structure:
            return
        framework = str(structure.framework or "none").lower()
        if framework not in {"laravel", "symfony", "nestjs", "express", "node", "spring", "flutter", "reactnative"}:
            return
        hints = self._framework_hint_tokens(target, symbol_context, direct_callers)
        if not hints:
            return

        for file_path, item in list(reasons.items()):
            if file_path == target:
                continue
            framework_role = self._framework_role_for_file(
                file_path,
                structure.categorize_file(file_path) or "other",
            )
            if not framework_role:
                continue
            matched = self._framework_file_matches_hints(file_path, hints, structure)
            if not matched:
                continue
            reason_text = str(item.get("reason") or "")
            if not reason_text or "Framework" not in reason_text:
                reason_text = (
                    f"Framework wiring references target-related tokens "
                    f"({', '.join(matched[:3])})."
                )
            item.update(
                {
                    "role": framework_role,
                    "certainty": "probable",
                    "evidence_type": "framework_wiring",
                    "evidence_strength": "medium",
                    "reason": reason_text,
                    "priority": max(int(item.get("priority", 0)), 76),
                }
            )

    def _framework_related_files(
        self,
        target: str,
        symbol_context: Dict[str, Any],
        direct_callers: List[Dict[str, Any]],
        max_related: int,
    ) -> List[Dict[str, Any]]:
        structure = self._get_structure()
        if not structure:
            return []
        framework = str(structure.framework or "none").lower()
        if framework not in {"laravel", "symfony", "nestjs", "express", "node", "spring", "flutter", "reactnative"}:
            return []

        hints = self._framework_hint_tokens(target, symbol_context, direct_callers)
        if not hints:
            return []

        candidate_paths = self._framework_candidate_paths(structure)
        if not candidate_paths:
            return []

        matches: List[Dict[str, Any]] = []
        for rel_path in candidate_paths:
            if rel_path == target:
                continue
            matched = self._framework_file_matches_hints(rel_path, hints, structure)
            if not matched:
                continue
            role = "framework_entrypoint"
            reason = (
                f"Framework wiring references target-related tokens ({', '.join(matched[:3])})."
            )
            matches.append(
                {
                    "file": rel_path,
                    "role": role,
                    "certainty": "probable",
                    "evidence_type": "framework_wiring",
                    "evidence_strength": "medium",
                    "reason": reason,
                    "priority": 55,
                }
            )
            if len(matches) >= max_related:
                break
        return matches

    def _framework_file_matches_hints(
        self,
        rel_path: str,
        hints: List[str],
        structure,
    ) -> List[str]:
        full_path = os.path.join(structure.project_path, rel_path)
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read(12000)
        except Exception:
            return []
        lowered = content.lower()
        # Word-boundary match (not raw substring): the hint `home` must not
        # match `homepage`/`HomeController`, and `route` must not match
        # `router`-unrelated prose.
        matched: List[str] = []
        for token in hints:
            if not token:
                continue
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", lowered):
                matched.append(token)
        return matched

    def _framework_role_for_file(self, file_path: str, category: str) -> Optional[str]:
        normalized = file_path.replace("\\", "/").lower()
        category = (category or "").lower()
        if category in {"routes", "router", "navigation", "middleware", "bootstrap", "config"}:
            return "framework_entrypoint"
        if normalized.startswith(("bootstrap/", "config/")):
            return "framework_entrypoint"
        if any(token in normalized for token in ("/routes/", "/router/", "/navigation/", "/middleware/", "/bootstrap/", "/config/")):
            return "framework_entrypoint"
        return None

    def _framework_candidate_paths(self, structure) -> List[str]:
        candidate_dirs = []
        for category in ("routes", "navigation", "router", "middleware", "controllers"):
            rel_dir = structure.get_rel_dir(category)
            if rel_dir:
                candidate_dirs.append(rel_dir)
        for extra_dir in ("bootstrap", "config"):
            abs_dir = os.path.join(structure.project_path, extra_dir)
            if os.path.isdir(abs_dir):
                candidate_dirs.append(extra_dir)

        seen: set[str] = set()
        candidates: List[str] = []
        for rel_path, _abs in structure.walk_source_files():
            normalized = rel_path.replace("\\", "/")
            if normalized in seen:
                continue
            if any(normalized.startswith(dir_path.replace("\\", "/") + "/") or normalized == dir_path.replace("\\", "/")
                   for dir_path in candidate_dirs):
                seen.add(normalized)
                candidates.append(normalized)
        candidates.sort()
        return candidates[:30]

    def _framework_hint_tokens(
        self,
        target: str,
        symbol_context: Dict[str, Any],
        direct_callers: List[Dict[str, Any]],
    ) -> List[str]:
        hints: List[str] = []
        base = os.path.basename(target)
        stem = base.split(".", 1)[0]
        canonical = str(symbol_context.get("canonical_name") or symbol_context.get("symbol") or "")
        for token in (
            stem,
            stem.replace("Controller", ""),
            stem.replace("Service", ""),
            canonical.split(".", 1)[0] if canonical else "",
            canonical.split(".")[-1] if canonical else "",
        ):
            lowered = str(token).strip().lower()
            if len(lowered) >= 4 and lowered not in hints:
                hints.append(lowered)
        for caller in direct_callers[:2]:
            caller_base = os.path.basename(str(caller.get("file") or "")).split(".", 1)[0].lower()
            if len(caller_base) >= 4 and caller_base not in hints:
                hints.append(caller_base)
        return hints[:6]

    def _build_relationship_buckets(self, related_file_reasons: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        buckets: Dict[str, List[str]] = {"certain": [], "probable": [], "inferred": []}
        for item in related_file_reasons:
            certainty = str(item.get("certainty") or "inferred").lower()
            if certainty not in buckets:
                certainty = "inferred"
            file_path = item.get("file")
            if file_path and file_path not in buckets[certainty]:
                buckets[certainty].append(file_path)
        return buckets

    # Minimum reranked BM25 score for a semantic fallback hit. Below this the
    # match is usually a shared generic token rather than a real relationship.
    _SEMANTIC_MIN_ADJUSTED_SCORE = 2.0

    def _semantic_peers(
        self,
        target: str,
        symbol_context: Dict[str, Any],
        limit: int,
    ) -> List[Dict[str, Any]]:
        """BM25 (+ optional embeddings) top hits for the target's concept.

        Query is derived from the canonical symbol name and any docstring
        fragment. Hits inside the target file itself are filtered out.

        Risk notes:
            False positives: shared keywords (e.g. "save", "parse") pull
                unrelated modules. Mitigated by limiting invocation to the
                "structural lane is thin" case and by keeping role label
                distinct so agents can discount accordingly.
            False negatives: requires the search index to be built; if
                empty, returns [].
        """
        mgr = self.index_manager
        search = getattr(mgr, "search_symbols", None)
        if not callable(search):
            return []
        parts: List[str] = []
        canonical = symbol_context.get("canonical_name") or symbol_context.get("symbol")
        if canonical:
            parts.append(str(canonical))
        docstring = symbol_context.get("docstring")
        if docstring:
            parts.append(str(docstring)[:160])
        if not parts:
            # Fall back to the basename — still better than nothing.
            parts.append(target.rsplit("/", 1)[-1])
        query = " ".join(parts)
        try:
            ranked = search(query, limit=limit * 2) or []
        except Exception:
            return []
        ranked = self._rerank_query_hits(query, ranked)
        target_role = _classify_path_role(target)
        out: List[Dict[str, Any]] = []
        for hit in ranked:
            file_path = hit.get("file")
            if not file_path or file_path == target:
                continue
            hit_role = hit.get("path_role") or _classify_path_role(file_path)
            if target_role == "source" and hit_role != "source":
                continue
            if _is_generic_hook(hit.get("short_name")):
                continue
            # Weak BM25 hits share generic tokens (e.g. a service suffix) and
            # are noise once the structural lane already has answers.
            if float(hit.get("adjusted_score") or hit.get("score") or 0.0) < self._SEMANTIC_MIN_ADJUSTED_SCORE:
                continue
            out.append(hit)
            if len(out) >= limit:
                break
        return out

    def _cochange_peers(self, target: str, limit: int) -> List[Dict[str, Any]]:
        mgr = self.index_manager
        finder = getattr(mgr, "find_cochanged_files", None)
        if not callable(finder):
            return []
        try:
            return finder(target, limit=limit) or []
        except Exception:
            return []

    # Thresholds for the co-change risk signal. Tuned to fire only when
    # the historical ripple is meaningful; see FP/FN note below.
    _COCHANGE_STRONG_PEERS = 5
    _COCHANGE_STRONG_COUNT = 4

    def _append_cochange_risk(
        self,
        response: Dict[str, Any],
        target: str,
    ) -> None:
        """Augment ``risk_reasons`` with a co-change signal.

        Fires when the target has several recent-history peers. Signals to
        agents that the change is likely to ripple into files the static
        call graph cannot see (templates, fixtures, docs, config).

        Risk notes:
            False positive: repos with sweeping formatter / rename commits
                inflate peer counts. Mitigated by MAX_FILES_PER_COMMIT=30
                upstream and by the two-threshold gate (peer count AND
                per-pair count).
            False negative: new repos without history yield no signal.
                We stay silent in that case rather than guessing.
        """
        peers = self._cochange_peers(target, limit=self._COCHANGE_STRONG_PEERS + 2)
        strong = [p for p in peers if int(p.get("count", 0)) >= 2]
        if len(strong) < self._COCHANGE_STRONG_PEERS:
            # Not enough peers to justify a risk entry; also stay silent
            # if there is only one very strong peer (ordinary sibling edit).
            if not strong or max(int(p.get("count", 0)) for p in strong) < self._COCHANGE_STRONG_COUNT:
                return
        top_peers = [p.get("peer") for p in strong[:3] if p.get("peer")]
        existing = list(response.get("risk_reasons") or [])
        reason = (
            f"Target historically co-changes with {len(strong)} file(s) "
            f"in the recent commit window; plan coordinated edits"
        )
        if top_peers:
            reason += f" (top peers: {', '.join(top_peers)})"
        reason += "."
        if reason not in existing:
            existing.append(reason)
        response["risk_reasons"] = existing[:8]

    def _resolve_query_to_target(self, query: str) -> Optional[Dict[str, Any]]:
        """Use BM25 to infer a target file + optional symbol from free text.

        Risk notes:
            False positive: a query whose tokens accidentally dominate an
                unrelated high-score symbol can produce a confidently-
                wrong target. Mitigated by echoing ``alternatives`` so the
                agent can cross-check, and by keeping ``score`` in the
                response so callers can threshold.
            False negative: queries that describe a capability without
                overlapping tokens with any indexed symbol return None.
                Callers fall through to the ``needs_target`` branch with
                a candidate list instead of silently guessing.
        """
        mgr = self.index_manager
        search = getattr(mgr, "search_symbols", None)
        if not callable(search):
            return None
        try:
            ranked = search(query, limit=24) or []
        except Exception:
            return None
        if not ranked:
            return None
        ranked = self._rerank_query_hits(query, ranked)
        query_tokens = set(_tokenize_text(query))
        wants_auxiliary = any(
            query_tokens.intersection(tokens)
            for tokens in _QUERY_AUXILIARY_TOKENS.values()
        )
        top = ranked[0]
        if not wants_auxiliary and (top.get("path_role") or _classify_path_role(top.get("file"))) != "source":
            best_source = next(
                (item for item in ranked if (item.get("path_role") or _classify_path_role(item.get("file"))) == "source"),
                None,
            )
            if best_source is not None:
                top = best_source
                ranked = [top] + [item for item in ranked if item is not top]
        second = ranked[1] if len(ranked) > 1 else None
        score = float(top.get("adjusted_score") or top.get("score") or 0.0)
        second_score = float(second.get("adjusted_score") or second.get("score") or 0.0) if second else 0.0
        score_gap = round(score - second_score, 4)
        score_ratio = round(score / max(second_score, 0.0001), 4) if second_score else None
        top_role = top.get("path_role") or _classify_path_role(top.get("file"))

        # Abstain when the best hit is still weak or the top lane is an
        # auxiliary path whose margin over the next candidate is too thin.
        if score < 0.5:
            return None
        if top_role != "source" and score_gap < 1.0 and (score_ratio is None or score_ratio < 1.35):
            return None
        top_framework_score = float(top.get("framework_match_score") or 0.0)
        if second and score_gap < 0.35 and (score_ratio is None or score_ratio < 1.12):
            if top_framework_score < 1.15:
                return None
        elif second and score_gap < 0.2 and top_framework_score < 1.25:
            return None

        short = top.get("short_name") or ""
        inferred_symbol: Optional[str] = None
        inferred_owner: Optional[str] = None
        if "." in short:
            owner_part, _, method = short.rpartition(".")
            inferred_symbol = method
            inferred_owner = owner_part
        else:
            inferred_symbol = short or None
        return {
            "query": query,
            "target": top.get("file"),
            "symbol": inferred_symbol,
            "owner": inferred_owner,
            "score": top.get("score"),
            "adjusted_score": round(score, 4),
            "score_gap": score_gap,
            "score_ratio": score_ratio,
            "path_role": top_role,
            "selection_reason": self._describe_query_selection(top, second),
            "selection_confidence": "strong" if score_gap >= 1.0 else "moderate",
            "match_symbol_id": top.get("symbol_id"),
            "alternatives": [
                {
                    "symbol_id": r.get("symbol_id"),
                    "file": r.get("file"),
                    "short_name": r.get("short_name"),
                    "symbol": (r.get("short_name") or "").rpartition(".")[2] if "." in (r.get("short_name") or "") else (r.get("short_name") or None),
                    "owner": (r.get("short_name") or "").rpartition(".")[0] if "." in (r.get("short_name") or "") else None,
                    "score": r.get("score"),
                    "adjusted_score": r.get("adjusted_score"),
                    "path_role": r.get("path_role"),
                    "rejected_reason": self._describe_candidate_rejection(top, r),
                }
                for r in ranked[1:6]
            ],
        }

    def _list_query_candidates(self, query: str, limit: int = 8) -> List[Dict[str, Any]]:
        mgr = self.index_manager
        search = getattr(mgr, "search_symbols", None)
        if not callable(search):
            return []
        try:
            ranked = search(query, limit=limit) or []
        except Exception:
            return []
        ranked = self._rerank_query_hits(query, ranked)
        candidates = []
        for r in ranked:
            short = str(r.get("short_name") or "")
            if "." in short:
                owner_part, _, symbol_part = short.rpartition(".")
            else:
                owner_part, symbol_part = None, short or None
            candidates.append(
                {
                    "symbol_id": r.get("symbol_id"),
                    "file": r.get("file"),
                    "short_name": r.get("short_name"),
                    "symbol": symbol_part or None,
                    "owner": owner_part or None,
                    "score": r.get("score"),
                    "adjusted_score": r.get("adjusted_score"),
                    "path_role": r.get("path_role"),
                }
            )
        return candidates

    def _mark_query_override(
        self,
        resolved_from_query: Dict[str, Any],
        field: str,
        value: Optional[str],
    ) -> None:
        """Keep selection metadata truthful after an explicit argument wins.

        The inference fields (match_symbol_id, selection_reason,
        selection_confidence) describe a candidate that the caller replaced,
        so they must not keep pointing at the inferred symbol.
        """
        inferred_symbol_id = resolved_from_query.get("match_symbol_id")
        if field == "symbol":
            if inferred_symbol_id:
                resolved_from_query["inferred_match_symbol_id"] = inferred_symbol_id
            resolved_from_query["match_symbol_id"] = None
            resolved_from_query["inferred_selection_reason"] = resolved_from_query.get("selection_reason")
            resolved_from_query["selection_reason"] = (
                f"Explicit symbol '{value}' overrode the inferred candidate."
                if value
                else "Explicit symbol argument overrode the inferred candidate."
            )
            resolved_from_query["selection_confidence"] = "explicit"
        elif field == "owner":
            if inferred_symbol_id:
                resolved_from_query["inferred_match_symbol_id"] = inferred_symbol_id
            resolved_from_query["match_symbol_id"] = None
            resolved_from_query["inferred_selection_reason"] = resolved_from_query.get("selection_reason")
            owner_note = (
                "Explicit symbol argument dropped the inferred owner"
                if value is None
                else "Explicit owner overrode the inferred owner"
            )
            resolved_from_query["selection_reason"] = owner_note
            resolved_from_query["selection_confidence"] = "explicit"

    def _describe_query_selection(
        self,
        top: Dict[str, Any],
        second: Optional[Dict[str, Any]],
    ) -> str:
        parts = [
            f"Selected {top.get('short_name')} in {top.get('file')}",
            f"as a {top.get('path_role', 'source')} candidate",
        ]
        if second:
            gap = round(
                float(top.get("adjusted_score") or 0.0) - float(second.get("adjusted_score") or 0.0),
                4,
            )
            parts.append(f"with a score margin of {gap} over {second.get('short_name')}")
        return "; ".join(parts) + "."

    def _describe_candidate_rejection(
        self,
        top: Dict[str, Any],
        candidate: Dict[str, Any],
    ) -> str:
        top_role = str(top.get("path_role") or "source")
        candidate_role = str(candidate.get("path_role") or "source")
        if top_role == "source" and candidate_role != "source":
            return "Lower-ranked because it is a non-source support path."
        top_score = float(top.get("adjusted_score") or 0.0)
        candidate_score = float(candidate.get("adjusted_score") or 0.0)
        if candidate_score < top_score:
            return f"Lower-ranked due to weaker adjusted score ({round(candidate_score, 4)} < {round(top_score, 4)})."
        return "Lower-ranked after tie-break rules."

    def _rerank_query_hits(self, query: str, hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not hits:
            return []
        structure = self._get_structure()
        query_tokens = set(_tokenize_text(query))
        query_language_tokens = {token for token in query_tokens if token in _LANGUAGE_HINT_TOKENS}
        query_framework_tokens = {token for token in query_tokens if token in _FRAMEWORK_QUERY_HINT_TOKENS}
        wants_auxiliary = {
            role for role, tokens in _QUERY_AUXILIARY_TOKENS.items()
            if query_tokens.intersection(tokens)
        }
        ranked: List[Dict[str, Any]] = []
        for hit in hits:
            row = dict(hit)
            path_role = _classify_path_role(row.get("file"))
            short_name = str(row.get("short_name") or "")
            file_path = str(row.get("file") or "")
            category = (
                (structure.categorize_file(file_path) if structure else None)
                or ""
            ).lower()
            short_tokens = set(_tokenize_text(short_name))
            basename_tokens = set(_tokenize_text(os.path.basename(file_path)))
            compact_short = _compact_token(short_name)
            compact_path = _compact_token(file_path)
            compact_query_tokens = {_compact_token(token) for token in query_tokens if token}
            base_score = float(row.get("score") or 0.0)
            adjusted = base_score
            framework_match_score = 1.0

            if path_role == "source":
                adjusted *= 1.12
            elif path_role in wants_auxiliary:
                adjusted *= 1.02
            else:
                adjusted *= {
                    "test": 0.72,
                    "docs": 0.45,
                    "example": 0.35,
                    "fixture": 0.18,
                    "generated": 0.08,
                }.get(path_role, 1.0)

            if short_tokens.intersection(query_tokens):
                adjusted *= 1.1
            elif basename_tokens.intersection(query_tokens):
                adjusted *= 1.03
            if any(token and (token in compact_short or token in compact_path) for token in compact_query_tokens):
                adjusted *= 1.08
            if query_language_tokens:
                language_match = any(
                    token in compact_short or token in compact_path
                    for token in query_language_tokens
                )
                if not language_match:
                    # Match by the file's actual suffix so "ruby rate" lifts
                    # pricing.rb even when the token is not in the path.
                    file_ext = os.path.splitext(file_path)[1].lower().lstrip(".")
                    language_match = any(
                        _LANGUAGE_TOKEN_SUFFIXES.get(token) == file_ext
                        for token in query_language_tokens
                    )
                adjusted *= 1.35 if language_match else 0.88

            if query_framework_tokens:
                if category in {"controllers", "routes", "router", "navigation", "middleware"}:
                    framework_match_score *= 1.14
                if "controller" in query_framework_tokens or "controllers" in query_framework_tokens:
                    if category == "controllers" or "controller" in compact_path:
                        framework_match_score *= 1.16
                if {"route", "routes", "router", "web", "api"}.intersection(query_framework_tokens):
                    if category in {"routes", "router"} or any(token in compact_path for token in ("route", "routes", "router", "web")):
                        framework_match_score *= 1.08
                if {"middleware", "navigation", "bootstrap", "config"}.intersection(query_framework_tokens):
                    if any(token in compact_path for token in ("middleware", "navigation", "bootstrap", "config")):
                        framework_match_score *= 1.08
                if "method" in query_framework_tokens and "." in short_name:
                    framework_match_score *= 1.06
                if "index" in query_framework_tokens and (
                    short_name.lower().endswith(".index") or short_name.lower() == "index"
                ):
                    framework_match_score *= 1.18
                if {"home", "homepage"}.intersection(query_framework_tokens) and (
                    "home" in compact_short or "home" in compact_path
                ):
                    framework_match_score *= 1.14
                if {"page", "pages"}.intersection(query_framework_tokens) and (
                    "page" in compact_short or "page" in compact_path
                ):
                    framework_match_score *= 1.1
                adjusted *= framework_match_score

            row["path_role"] = path_role
            row["framework_match_score"] = round(framework_match_score, 4)
            row["adjusted_score"] = round(adjusted, 4)
            ranked.append(row)

        ranked.sort(
            key=lambda item: (
                float(item.get("adjusted_score") or 0.0),
                _QUERY_PATH_ROLE_PRIORITY.get(str(item.get("path_role") or "source"), 0),
                str(item.get("short_name") or ""),
            ),
            reverse=True,
        )
        return ranked

    def _collect_related_files(
        self,
        relationship_context: Dict[str, Any],
        impact_context: Dict[str, Any],
        max_related: int,
        direct_callers: Optional[List[Dict[str, Any]]] = None,
        indirect_dependents: Optional[List[Dict[str, Any]]] = None,
        target: Optional[str] = None,
        related_file_reasons: Optional[List[Dict[str, Any]]] = None,
    ) -> List[str]:
        related: List[str] = []
        if target:
            related.append(target)

        for item in direct_callers or []:
            file_path = item.get("file")
            if file_path and file_path not in related:
                related.append(file_path)

        for item in indirect_dependents or []:
            file_path = item.get("file")
            if file_path and file_path not in related:
                related.append(file_path)

        for item in relationship_context.get("references", {}).get("files", []):
            file_path = item.get("file")
            if file_path and file_path not in related:
                related.append(file_path)

        symbol_impact = impact_context.get("symbol_impact", {})
        for file_path in symbol_impact.get("top_files", []) or []:
            if file_path and file_path not in related:
                related.append(file_path)

        file_impact = impact_context.get("file_impact", {})
        for item in file_impact.get("top_symbols", []) or []:
            if _is_generic_hook(item.get("symbol")):
                continue
            for file_path in item.get("files", []) or []:
                if file_path and file_path not in related:
                    related.append(file_path)

        # Every file surfaced in related_file_reasons (framework wiring,
        # co-change, semantic peers) must also appear in the primary
        # related_files list so related_files, relationship_buckets and
        # edit_plan.touch_files stay consistent.
        for item in related_file_reasons or []:
            file_path = item.get("file")
            if file_path and file_path not in related:
                related.append(file_path)

        if target and len(related) < max_related:
            for peer in self._cochange_peers(target, limit=max_related):
                file_path = peer.get("peer")
                if file_path and file_path not in related:
                    related.append(file_path)
                    if len(related) >= max_related:
                        break

        return related[:max_related]

    def _build_confidence_details(self, response: Dict[str, Any]) -> Dict[str, Any]:
        missing_context = response.get("missing_context", [])
        symbol_context = response.get("symbol_context", {})
        direct_callers = response.get("direct_callers", []) or []
        indirect_dependents = response.get("indirect_dependents", []) or []
        related_files = response.get("related_files", []) or []
        query_resolution = response.get("query_resolution") or {}
        relationship_buckets = response.get("relationship_buckets") or {}
        blast_radius = response.get("blast_radius") or {}
        has_blast_radius = bool(blast_radius) and (
            int(blast_radius.get("total_files") or 0) > 0
            or int(blast_radius.get("direct_usages") or 0) > 0
        )
        evidence = {
            "has_symbol_match": bool(symbol_context.get("found")),
            "direct_callers": len(direct_callers),
            "indirect_dependents": len(indirect_dependents),
            "related_files": len(related_files),
            "risk_reasons": len(response.get("risk_reasons", []) or []),
            "has_blast_radius": has_blast_radius,
            "query_resolved": bool(query_resolution),
            "query_path_role": query_resolution.get("path_role"),
            "certain_relationships": len(relationship_buckets.get("certain", []) or []),
            "probable_relationships": len(relationship_buckets.get("probable", []) or []),
            "inferred_relationships": len(relationship_buckets.get("inferred", []) or []),
        }

        score = 0.45
        if not missing_context:
            score += 0.2
        if evidence["has_symbol_match"]:
            score += 0.15
        if evidence["has_blast_radius"]:
            score += 0.1
        if evidence["direct_callers"]:
            score += min(0.08, evidence["direct_callers"] * 0.03)
        if evidence["indirect_dependents"]:
            score += min(0.05, evidence["indirect_dependents"] * 0.02)
        if evidence["query_resolved"] and evidence["query_path_role"] == "source":
            score += 0.05
        if "deep_index" in missing_context:
            score -= 0.2
        if "stale_index" in missing_context:
            score -= 0.15
        if "no_indexed_files" in missing_context:
            score -= 0.2
        if any(str(tag).startswith("ambiguous_symbol:") for tag in missing_context):
            score -= 0.12
        if response.get("target", {}).get("symbol") and not evidence["has_symbol_match"]:
            score -= 0.25
        if evidence["query_resolved"]:
            if evidence["query_path_role"] and evidence["query_path_role"] != "source":
                score -= 0.18
            if float(query_resolution.get("score_gap") or 0.0) < 0.35:
                score -= 0.12
            if query_resolution.get("score_ratio") is not None and float(query_resolution.get("score_ratio") or 0.0) < 1.12:
                score -= 0.08

        score = max(0.0, min(1.0, round(score, 2)))
        if score >= 0.8:
            level = "high"
        elif score >= 0.55:
            level = "medium"
        else:
            level = "low"

        inferred = []
        if evidence["indirect_dependents"]:
            inferred.append("Indirect dependents are inferred from direct-caller expansion.")
        if evidence["inferred_relationships"]:
            inferred.append(
                f"{evidence['inferred_relationships']} related file(s) come from softer signals such as semantic search or history."
            )
        if "deep_index" in missing_context:
            inferred.append("Symbol-level evidence is limited because the deep index is missing.")
        if "parse_error" in missing_context:
            inferred.append("The file could not be parsed for symbols (syntax error or unsupported construct); symbol-level context is unavailable.")
        if "no_indexed_files" in missing_context:
            inferred.append("The project snapshot reports no indexed source files; verify the project path and index.")
        if any(str(tag).startswith("ambiguous_symbol:") for tag in missing_context):
            inferred.append("The symbol name matches multiple classes; pass owner='<ClassName>' for precise callers.")
        if response.get("target", {}).get("symbol") and not evidence["has_symbol_match"]:
            inferred.append("The requested symbol was not resolved exactly; some impact data may be approximate.")
        if evidence["query_resolved"] and evidence["query_path_role"] != "source":
            inferred.append("Free-text query resolution landed on a non-source path, so the match may reflect supporting code.")
        if evidence["query_resolved"] and float(query_resolution.get("score_gap") or 0.0) < 0.35:
            inferred.append("The free-text query had a thin margin over the next candidate; verify query_resolution before editing.")

        return {
            "level": level,
            "score": score,
            "missing_context": list(missing_context),
            "evidence": evidence,
            "inferred_assumptions": inferred,
        }

    def _build_edit_plan(self, response: Dict[str, Any]) -> Dict[str, Any]:
        target = response.get("target", {})
        change_type = response.get("change_type", "modify")
        symbol_context = response.get("symbol_context", {})
        related_file_reasons = response.get("related_file_reasons", []) or []
        verification_targets = [
            item["file"]
            for item in related_file_reasons
            if item.get("role") in {"direct_caller", "indirect_dependent"}
            and "test" in str(item.get("file", "")).lower()
        ]
        touch_files = [item["file"] for item in related_file_reasons[:6]]

        symbol_label = symbol_context.get("canonical_name") or symbol_context.get("symbol")
        if change_type == "delete":
            steps = [
                f"Remove '{symbol_label}' from {target.get('file_path')}."
                if symbol_context.get("found") and symbol_label
                else f"Remove the target code from {target.get('file_path')}."
            ]
            if response.get("direct_callers"):
                steps.append("Remove or replace all direct callers in the same patch; no caller may reference the deleted symbol.")
        elif change_type == "rename":
            steps = [
                f"Rename '{symbol_label}' in {target.get('file_path')}."
                if symbol_context.get("found") and symbol_label
                else f"Apply the rename starting in {target.get('file_path')}."
            ]
        else:
            steps = [f"Edit {target.get('file_path')} first."]
            if symbol_context.get("found"):
                steps.append(
                    f"Keep changes scoped to '{symbol_label}' unless the contract must change."
                )
        if change_type in {"rename", "signature_change", "contract_change"}:
            steps.append("Update all direct callers in the same patch to avoid a half-migrated contract.")
        same_file_callers = symbol_context.get("same_file_callers") or []
        if same_file_callers and change_type in {"rename", "signature_change", "delete", "contract_change"}:
            names = ", ".join(str(name) for name in same_file_callers[:4])
            steps.append(
                f"Update same-file callers ({names}) in the same file; "
                "they are not part of direct_callers."
            )
        if response.get("indirect_dependents"):
            steps.append("Re-check indirect dependents after updating direct callers.")
        if verification_targets:
            steps.append("Run targeted tests for the affected verification files before broader checks.")
        else:
            steps.append("Re-read related_files after editing to confirm no important dependency was skipped.")

        coordination = (
            "high"
            if change_type in {"rename", "signature_change", "contract_change", "delete"}
            else response.get("blast_radius", {}).get("risk_level", "low")
        )

        return {
            "change_type": change_type,
            "coordination_level": coordination,
            "primary_file": target.get("file_path"),
            "primary_symbol": symbol_label if symbol_context.get("found") else None,
            "touch_files": touch_files,
            "verification_targets": verification_targets[:6],
            "steps": steps[:5],
        }

    def _build_target_overview(self, response: Dict[str, Any]) -> str:
        target = response.get("target", {})
        file_path = target.get("file_path") or "unknown target"
        category = target.get("category") or "other"
        project = response.get("project", {})
        parts = [
            f"{file_path} ({category}) in a {project.get('language', 'unknown')} / {project.get('framework', 'none')} codebase."
        ]

        symbol_context = response.get("symbol_context", {})
        unresolved_requested = bool(
            response.get("target", {}).get("symbol")
            and not symbol_context.get("found")
        )
        if symbol_context.get("found"):
            parts.append(
                f"Symbol '{symbol_context.get('symbol')}' is a {symbol_context.get('type', 'symbol')} "
                f"at lines {symbol_context.get('line')}:{symbol_context.get('end_line')}."
            )
        elif response.get("target", {}).get("symbol"):
            requested_symbol = response["target"]["symbol"]
            owner_hint = response["target"].get("owner")
            if owner_hint:
                parts.append(
                    f"Symbol '{requested_symbol}' was not found under owner '{owner_hint}'."
                )
            else:
                parts.append(
                    f"Symbol '{requested_symbol}' was not found in the requested scope."
                )

        blast_radius = response.get("blast_radius", {})
        if blast_radius and unresolved_requested:
            parts.append(
                "Blast radius is unverified because the requested symbol was not resolved."
            )
        elif blast_radius:
            parts.append(
                f"Blast radius is {blast_radius.get('risk_level', 'unknown')} for a {response.get('change_type', 'modify')} "
                f"across "
                f"{blast_radius.get('total_files', 0)} files "
                f"({blast_radius.get('direct_files', 0)} direct, {blast_radius.get('indirect_files', 0)} indirect)."
            )

        symbol_impact = response.get("impact_context", {}).get("symbol_impact")
        if symbol_impact and not unresolved_requested:
            parts.append(
                f"Ripple risk is {symbol_impact.get('risk_level', 'unknown')} across "
                f"{symbol_impact.get('total_files', 0)} related files."
            )

        file_impact = response.get("impact_context", {}).get("file_impact")
        if file_impact and not symbol_impact:
            parts.append(
                f"File-level impact is {file_impact.get('risk_level', 'unknown')} across "
                f"{file_impact.get('total_affected', 0)} affected files."
            )

        if response.get("missing_context"):
            parts.append(
                "Missing context: " + ", ".join(response["missing_context"]) + "."
            )

        return " ".join(parts)

    def _build_next_steps(
        self,
        intent: str,
        has_symbol: bool,
        missing_context: List[str],
        change_type: str,
        symbol_context: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        steps: List[str] = []

        if "deep_index" in missing_context:
            steps.append("Run build_deep_index() to unlock symbol-level context and stronger relationship analysis.")
        if "stale_index" in missing_context:
            steps.append("Index is stale: call build_deep_index() after file changes to refresh callers and blast radius.")
        if "parse_error" in missing_context:
            steps.append(
                "This file could not be parsed for symbols (syntax error or unsupported construct); "
                "use get_edit_region() or search_code() and check its syntax."
            )

        unresolved_symbol = next(
            (m.split(":", 1)[1] for m in missing_context if m.startswith("symbol:")), None
        )
        if unresolved_symbol:
            if (symbol_context or {}).get("symbol_lookup_unavailable"):
                language = (symbol_context or {}).get("language") or "this"
                steps.append(
                    f"{language} files have no indexed code symbols; use "
                    "get_edit_region(file_path, start_line=..., end_line=...) "
                    "or search_code() to find and read the relevant lines."
                )
                steps.append(
                    "Use get_context(target=<file>, intent='file') for file-level "
                    "context (imports, references, related files)."
                )
                return steps[:3]
            steps.append(
                f"Symbol '{unresolved_symbol}' was not found in the target scope; "
                "check file_context for exact names or verify owner= (and pass owner=<Class> when ambiguous)."
            )
            elsewhere = (symbol_context or {}).get("found_elsewhere") or []
            if elsewhere:
                first = elsewhere[0]
                file_hint = first.get("file")
                short = first.get("short_name") or unresolved_symbol
                owner_hint = short.rsplit(".", 1)[0] if "." in short else None
                call = f"get_context(target='{file_hint}', symbol='{short.rsplit('.', 1)[-1]}'"
                if owner_hint:
                    call += f", owner='{owner_hint}'"
                if len(elsewhere) > 1:
                    # Several other files define the same name: mention the
                    # ambiguity instead of steering the agent to the first.
                    alternatives = ", ".join(
                        f"{item.get('short_name') or unresolved_symbol} in {item.get('file')}"
                        for item in elsewhere[:5]
                        if isinstance(item, dict)
                    )
                    steps.append(
                        f"Symbol '{unresolved_symbol}' is defined in another file "
                        f"({len(elsewhere)} matches: {alternatives}); pick one and retry with {call}) or get_symbol_body()."
                    )
                else:
                    steps.append(
                        f"Symbol '{unresolved_symbol}' is defined in another file; "
                        f"retry with {call}) or get_symbol_body()."
                    )
            steps.append(
                "Use get_symbol_body() with symbol=/owner= or file_context methods to confirm the symbol exists."
            )
            return steps[:3]
        ambiguous_symbol = next(
            (m.split(":", 1)[1] for m in missing_context if m.startswith("ambiguous_symbol:")), None
        )
        if ambiguous_symbol:
            steps.append(
                f"Symbol '{ambiguous_symbol}' matched multiple owners; pass owner=<Class> to scope callers and edit hints."
            )
            steps.append("Use file_context classes/methods to identify the intended owner.")
            return steps[:3]

        if intent == "project":
            steps.append("Call get_context() with a file target before changing code.")
        elif intent == "impact" and not has_symbol:
            steps.append(
                "Pass symbol=<name> (and owner= when needed) to scope impact to one symbol instead of file-level impact."
            )
            steps.append(
                "Use get_symbol_body() or file_context methods to choose the symbol before editing."
            )
        elif has_symbol and intent in {"file", "before_edit", "impact", "symbol"}:
            steps.append("Inspect direct_callers and related_files before changing the symbol.")
            if change_type in {"rename", "signature_change", "contract_change"}:
                steps.append("Treat this as a coordinated refactor and update all direct callers in the same patch.")
            steps.append("Read risk_reasons and safe_edit_hints before making a cross-file change.")
            steps.append("Use get_edit_region() only for the exact area you plan to modify.")
        elif intent == "symbol":
            steps.append(
                "Pass symbol=<name> (and owner=<Class> when ambiguous) to get_context to inspect a specific symbol."
            )
            steps.append("Use file_context classes/functions/methods to pick a symbol name.")
        elif intent == "before_edit":
            steps.append(
                "Pass symbol=<name> to scope callers and edit hints to one symbol; the current result is file-level only."
            )
            steps.append("Use get_symbol_body() or file_context methods to choose the symbol to change.")
        else:
            steps.append("Use search_code() if you need more callers or implementation examples.")

        return steps[:3]

    @staticmethod
    def _build_lookup_candidates(requested_symbol: str, canonical_name: Optional[str]) -> List[str]:
        candidates = []
        derived = canonical_name.split(".")[-1] if canonical_name else None
        for name in (requested_symbol, canonical_name, derived):
            if name and name not in candidates:
                candidates.append(name)
        return candidates
