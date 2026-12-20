"""Blindspot MCP server.

This server intentionally exposes only the core context-engine surface.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Annotated, Any, Literal, Optional

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field
from mcp.types import ToolAnnotations

from .project_settings import ProjectSettings
from .services.code_intelligence_service import CodeIntelligenceService
from .services.context_engine_service import ContextEngineService
from .services.file_discovery_service import FileDiscoveryService
from .services.file_edit_service import FileEditService
from .services.index_management_service import IndexManagementService
from .services.project_management_service import ProjectManagementService
from .services.search_service import SearchService
from .utils import handle_mcp_tool_errors

MAX_CONCURRENT_REQUESTS = 5
MAX_DETAIL_FILES = 20


class FIFOConcurrencyLimiter:
    """FIFO queue-based concurrency limiter.

    Waiters hold a ticket in an ordered deque. A waiter may proceed only
    when it is at the head of the queue and a slot is free. A timed-out
    waiter removes its own ticket, so it can never advance the head past
    an earlier waiter (the previous `_serving_ticket` design let a later
    ticket timing out first permanently strand earlier tickets).
    """

    def __init__(self, max_concurrent: int, timeout: float = 60.0):
        self._max_concurrent = max_concurrent
        self._timeout = timeout
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._active_count = 0
        self._next_ticket = 0
        self._waiting: deque[int] = deque()

    def acquire(self, timeout: float | None = None) -> int:
        if timeout is None:
            timeout = self._timeout
        with self._condition:
            my_ticket = self._next_ticket
            self._next_ticket += 1
            self._waiting.append(my_ticket)
            start = time.monotonic()
            try:
                while (
                    self._waiting[0] != my_ticket
                    or self._active_count >= self._max_concurrent
                ):
                    remaining = timeout - (time.monotonic() - start)
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Queue timeout after {timeout}s (ticket {my_ticket})"
                        )
                    self._condition.wait(timeout=min(remaining, 1.0))
                self._waiting.popleft()
                self._active_count += 1
                self._condition.notify_all()
                return my_ticket
            finally:
                if my_ticket in self._waiting:
                    self._waiting.remove(my_ticket)
                    self._condition.notify_all()

    def release(self) -> None:
        with self._condition:
            self._active_count -= 1
            self._condition.notify_all()


_concurrency_limiter = FIFOConcurrencyLimiter(MAX_CONCURRENT_REQUESTS)


def _setup_signal_handlers() -> None:
    """Setup signal handlers for stable MCP startup/shutdown."""

    def sigint_handler(_signum, _frame):
        logging.getLogger(__name__).warning("Received SIGINT - ignoring for session stability")

    def sigterm_handler(_signum, _frame):
        logging.getLogger(__name__).info("Received SIGTERM - shutting down gracefully")
        sys.exit(0)

    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, sigint_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, sigterm_handler)


def with_concurrency_limit(func):
    """Decorator to limit concurrent tool execution."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            _concurrency_limiter.acquire()
        except TimeoutError as exc:
            logging.getLogger(__name__).warning("Queue timeout for %s: %s", func.__name__, exc)
            return {
                "status": "error",
                "error": "queue_timeout",
                "message": f"Server busy, request queued too long. Please retry. ({exc})",
            }
        try:
            return func(*args, **kwargs)
        finally:
            _concurrency_limiter.release()

    return wrapper


def _setup_logging() -> logging.Logger:
    logger = logging.getLogger("blindspot")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
        # WARNING (not ERROR) so failed searches, queue timeouts and index
        # warnings reach the MCP client's stderr log; DEBUG stays opt-in.
        level = logging.DEBUG if os.environ.get("BLINDSPOT_DEBUG") else logging.INFO
        handler.setLevel(level)
        logger.addHandler(handler)
        logger.setLevel(level)
    return logging.getLogger(__name__)


logger = _setup_logging()


def _read_only(title: str) -> ToolAnnotations:
    """Annotations for tools that only read source/index state.

    Detail-file spillover may write `.blindspot/output/*.json` inside the
    project, which is why tools that can compact are still marked
    readOnlyHint=True (they never mutate source files).
    """
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )


def _index_write(title: str) -> ToolAnnotations:
    """Annotations for tools that rebuild caches/indexes or switch project."""
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )


@dataclass
class BlindspotContext:
    """Context for the Blindspot MCP server."""

    base_path: str
    settings: ProjectSettings
    file_count: int = 0


@dataclass
class _CLIConfig:
    project_path: str | None = None


class _BootstrapRequestContext:
    """Minimal request context to bootstrap project services."""

    def __init__(self, lifespan_context: BlindspotContext):
        self.lifespan_context = lifespan_context
        self.session = None
        self.meta = None


_CLI_CONFIG = _CLIConfig()


@asynccontextmanager
async def indexer_lifespan(_server: FastMCP) -> AsyncIterator[BlindspotContext]:
    settings = ProjectSettings("", skip_load=True)
    context = BlindspotContext(base_path="", settings=settings, file_count=0)

    if _CLI_CONFIG.project_path:
        bootstrap_ctx = Context(
            request_context=_BootstrapRequestContext(context),
            fastmcp=mcp,
        )
        ProjectManagementService(bootstrap_ctx).initialize_project(_CLI_CONFIG.project_path)
    yield context


_INSTRUCTIONS = """
# Blindspot Context Engine

Blindspot is a local context engine for AI coding agents.
Use it to understand code before editing it.

What Blindspot is good at:
- project structure
- symbol ownership and relationships
- direct callers and indirect dependents
- likely blast radius of a change
- the smallest useful source excerpt for a safe edit

Preferred workflow:
1. `set_project_path()` once per repo.
2. `get_project_snapshot()` once per session.
3. `get_context(target=..., intent='before_edit', symbol=...)` before any important edit.
4. `get_symbol_body()` or `get_edit_region()` only when exact source is needed.
5. `search_code()` only when structured context is still insufficient.

Tool selection rules:
- Start with `get_context`. It is the main entrypoint.
- Use `get_project_snapshot` for repo-wide orientation, not for edit planning.
- Use `get_symbol_body` for one symbol, not an entire file.
- Use `get_edit_region` when you already know the symbol or lines you need.
- Use `find_files` to locate candidates, then return to `get_context`.
- Use `refresh_index` or `build_deep_index` only when index data is stale or missing.
- Pass `change_type='rename'` or `change_type='signature_change'` when planning a coordinated refactor.
"""


mcp = FastMCP("Blindspot", instructions=_INSTRUCTIONS, lifespan=indexer_lifespan, dependencies=["pathlib"])

CORE_CONTEXT_TOOL_NAMES = frozenset(
    {
        "set_project_path",
        "search_code",
        "find_files",
        "get_symbol_body",
        "refresh_index",
        "build_deep_index",
        "get_edit_region",
        "get_project_snapshot",
        "get_context",
    }
)


IntentType = Literal["project", "file", "symbol", "before_edit", "impact"]
ChangeType = Literal["modify", "rename", "delete", "signature_change", "contract_change"]


def _detail_output_path(base_path: str, tool_name: str) -> str:
    output_dir = os.path.join(base_path, ".blindspot", "output")
    os.makedirs(output_dir, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    # Unique suffix so concurrent requests within the same second do not
    # overwrite each other's detail file.
    unique = f"{os.getpid()}_{time.monotonic_ns() % 10**9}"
    filename = f"{tool_name}_{timestamp}_{unique}.json"
    full_path = os.path.join(output_dir, filename)

    # Retention: never prune a detail file that was just written/returned
    # within the last hour (an agent may still be about to read it); only
    # evict older files beyond MAX_DETAIL_FILES, and age-out ancient ones.
    try:
        now = time.time()
        existing = []
        for name in os.listdir(output_dir):
            if not name.endswith(".json"):
                continue
            path = os.path.join(output_dir, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if now - mtime > 3600:
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            existing.append((mtime, path))
        existing.sort()
        prunable = [
            path for mtime, path in existing
            if now - mtime > 60
        ]
        overflow = len(existing) - MAX_DETAIL_FILES + 1
        if overflow > 0 and prunable:
            for old_file in prunable[:overflow]:
                try:
                    os.remove(old_file)
                except OSError:
                    pass
    except OSError:
        pass

    return full_path


def _bounded_preview_lines(lines: list[str], max_lines: int = 40, max_chars: int = 200) -> tuple[list[str], bool]:
    clipped = False
    preview = []
    for line in lines[:max_lines]:
        if len(line) > max_chars:
            line = line[:max_chars] + " ..."
            clipped = True
        preview.append(line)
    return preview, clipped or len(lines) > max_lines


def _compact_response(tool_name: str, result: Any, ctx: Context | None = None) -> Any:
    """Save oversized dict responses to a detail file."""
    if not isinstance(result, dict):
        return result

    try:
        size_estimate = len(json.dumps(result, default=str))
    except Exception:
        return result

    if size_estimate < 3500:
        return result

    base_path = ""
    if ctx is not None:
        try:
            base_path = getattr(ctx.request_context.lifespan_context, "base_path", "") or ""
        except Exception:
            base_path = ""

    if not base_path:
        return result

    try:
        full_path = _detail_output_path(base_path, tool_name)
        with open(full_path, "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2, default=str)

        compact = {
            "status": result.get("status", "success"),
            "detail_file": os.path.relpath(full_path, base_path),
            "hint": (
                "Full response moved to detail_file to keep the context window small. "
                "Call get_context(target='<detail_file>') to read it back."
            ),
        }
        for key in (
            "intent",
            "change_type",
            "overview",
            "project",
            "target",
            "query_resolution",
            "confidence",
            "confidence_details",
            "related_files",
            "related_file_reasons",
            "relationship_buckets",
            "risk_reasons",
            "blast_radius",
            "edit_plan",
            "message",
            "direct_callers",
            "indirect_dependents",
            "missing_context",
            "safe_edit_hints",
            "suggested_next_steps",
            "project_snapshot",
            "index_freshness",
            "relationship_context",
            "impact_context",
        ):
            if key in result:
                compact[key] = result[key]
        if tool_name == "get_context" and isinstance(result.get("query_candidates"), list):
            candidates = result["query_candidates"]
            compact["query_candidates"] = candidates[:5]
            compact["query_candidates_total"] = len(candidates)
            if len(candidates) > 5:
                compact["query_candidates_truncated"] = True
        if "symbol_context" in result:
            symbol_context = result["symbol_context"]
            if isinstance(symbol_context, dict) and symbol_context:
                compact["symbol_context"] = {
                    key: symbol_context[key]
                    for key in (
                        "found",
                        "symbol",
                        "owner",
                        "qualified_name",
                        "canonical_name",
                        "match_type",
                        "type",
                        "file",
                        "file_path",
                        "line",
                        "end_line",
                        "signature",
                        "message",
                        "callers",
                        "lookup_candidates",
                        "ambiguous",
                        "ambiguous_matches",
                        "ambiguity_hint",
                        "line_corrected_from_live_parse",
                        "indexed_line",
                        "found_via_live_parse",
                        "index_stale",
                        "found_elsewhere",
                        "symbol_lookup_unavailable",
                        "parse_error",
                        "language",
                        "called_by",
                        "same_file_callers",
                        "same_file_callers_total",
                    )
                    if key in symbol_context
                }
                if isinstance(symbol_context.get("source_excerpt"), str):
                    excerpt_lines = symbol_context["source_excerpt"].splitlines()
                    preview, clipped = _bounded_preview_lines(excerpt_lines, 40)
                    compact["symbol_context"]["source_excerpt_preview"] = preview
                    if clipped:
                        compact["symbol_context"]["source_excerpt_truncated"] = True
                if symbol_context.get("source_excerpt_truncated"):
                    compact["symbol_context"]["source_excerpt_truncated"] = True
                    if symbol_context.get("truncation_note"):
                        compact["symbol_context"]["truncation_note"] = symbol_context["truncation_note"]
        if "file_context" in result:
            file_context = result["file_context"]
            if isinstance(file_context, dict) and file_context:
                compact["file_context"] = {
                    key: file_context[key]
                    for key in ("file_path", "category", "language", "line_count")
                    if key in file_context
                }
        # Bound the largest get_context collections so the inline summary is
        # genuinely smaller than the payload moved to detail_file; counts and
        # truncation markers keep the omitted size visible.
        if isinstance(compact.get("symbol_context"), dict):
            sc_callers = compact["symbol_context"].get("callers")
            if isinstance(sc_callers, list) and len(sc_callers) > 5:
                compact["symbol_context"]["callers"] = sc_callers[:5]
                compact["symbol_context"]["callers_total"] = len(sc_callers)
                compact["symbol_context"]["callers_truncated"] = True
        for list_key, limit in (
            ("direct_callers", 5),
            ("indirect_dependents", 5),
            ("related_files", 20),
            ("related_file_reasons", 10),
        ):
            value = compact.get(list_key)
            if isinstance(value, list) and len(value) > limit:
                compact[list_key] = value[:limit]
                compact[f"{list_key}_total"] = len(value)
                compact[f"{list_key}_truncated"] = True
        buckets = compact.get("relationship_buckets")
        if isinstance(buckets, dict):
            bounded = {}
            for bucket_key, bucket_value in buckets.items():
                if isinstance(bucket_value, list) and len(bucket_value) > 20:
                    bounded[bucket_key] = bucket_value[:20]
                    compact["relationship_buckets_truncated"] = True
                else:
                    bounded[bucket_key] = bucket_value
            compact["relationship_buckets"] = bounded
        plan = compact.get("edit_plan")
        if isinstance(plan, dict) and isinstance(plan.get("touch_files"), list) and len(plan["touch_files"]) > 10:
            plan = dict(plan)
            plan["touch_files_total"] = len(plan["touch_files"])
            plan["touch_files"] = plan["touch_files"][:10]
            compact["edit_plan"] = plan
        # Tool-specific actionable slices so the caller still sees the hit
        # that matters even when the full payload lives in detail_file.
        if tool_name == "search_code":
            if "results" in result:
                all_results = result["results"] if isinstance(result["results"], list) else []
                compact["results"] = all_results[:5]
                compact["results_shown"] = len(all_results[:5])
                compact["results_total"] = len(all_results)
                if len(all_results) > 5:
                    compact["results_truncated"] = True
            for key in ("total_matches", "has_more", "returned", "pagination"):
                if key in result:
                    compact[key] = result[key]
        elif tool_name == "get_symbol_body":
            for key in (
                "symbol_name",
                "canonical_name",
                "match_type",
                "type",
                "file_path",
                "line",
                "end_line",
                "signature",
                "truncated",
                "available_symbols",
                "compact",
                "ambiguous",
                "ambiguous_matches",
                "ambiguity_hint",
                "line_corrected_from_live_parse",
                "indexed_line",
                "found_via_live_parse",
                "index_stale",
                "found_elsewhere",
                "symbol_lookup_unavailable",
                "parse_error",
                "language",
            ):
                if key in result:
                    compact[key] = result[key]
            if isinstance(result.get("docstring"), str) and result["docstring"]:
                if len(result["docstring"]) > 600:
                    compact["docstring"] = result["docstring"][:600] + " ... (truncated; see detail_file)"
                    compact["docstring_truncated"] = True
                else:
                    compact["docstring"] = result["docstring"]
            if "cross_file_callers" in result:
                compact["cross_file_callers"] = result["cross_file_callers"][:5]
            compact.setdefault("code_lines_preview", [])
            if isinstance(result.get("code"), str):
                code_lines = result["code"].splitlines()
                preview, clipped = _bounded_preview_lines(code_lines, 40)
                compact["code_lines_preview"] = preview
                if clipped:
                    # The preview is clipped: never claim the symbol is
                    # complete; the full code lives in detail_file.
                    compact["truncated"] = True
                    compact["code_preview_truncated"] = True
        elif tool_name == "get_edit_region":
            for key in (
                "file_path",
                "total_lines",
                "region_start",
                "region_end",
                "target_start",
                "target_end",
                "available_symbols",
                "canonical_name",
                "clamped_end",
                "warnings",
                "line_corrected_from_live_parse",
                "found_via_live_parse",
                "index_stale",
                "found_elsewhere",
                "symbol_lookup_unavailable",
                "language",
            ):
                if key in result:
                    compact[key] = result[key]
            if isinstance(result.get("content"), str):
                content_lines = result["content"].splitlines()
                preview, clipped = _bounded_preview_lines(content_lines, 40)
                compact["content_lines_preview"] = preview
                if clipped:
                    compact["content_preview_truncated"] = True
        # Truncate very long prose fields so the compact envelope is
        # actually smaller than the full payload (the full text is always
        # available in detail_file).
        for prose_key in ("overview", "message", "hint"):
            value = compact.get(prose_key)
            if isinstance(value, str) and len(value) > 600:
                compact[prose_key] = value[:600] + " ... (truncated; see detail_file)"
        if isinstance(compact.get("project_snapshot"), dict):
            snapshot = dict(compact["project_snapshot"])
            snapshot.pop("import_graph", None)
            compact["project_snapshot"] = snapshot
        try:
            if len(json.dumps(compact, default=str)) >= size_estimate:
                return result
        except Exception:
            pass
        return compact
    except Exception:
        return result


@mcp.tool(annotations=_index_write("Set project path"))
@handle_mcp_tool_errors(return_type="str")
def set_project_path(path: Annotated[str, Field(description="Absolute or relative path to the project root.")], ctx: Context) -> str:
    """Call this first. Sets the active repo and initializes the available index state."""
    return ProjectManagementService(ctx).initialize_project(path)


@mcp.tool(annotations=_read_only("Search code"))
@handle_mcp_tool_errors(return_type="dict")
@with_concurrency_limit
def search_code(
    pattern: Annotated[str, Field(description="Text or regex to search for.")],
    ctx: Context,
    case_sensitive: Annotated[bool, Field(description="Case-sensitive match.")] = True,
    context_lines: Annotated[int, Field(description="Number of context lines around each match.")] = 0,
    file_pattern: Annotated[str | None, Field(description="Glob to restrict searched files (e.g. '*.py').")] = None,
    fuzzy: Annotated[bool, Field(description="Word-boundary/fuzzy matching.")] = False,
    regex: Annotated[bool | None, Field(description="Treat pattern as regex (default: literal).")] = None,
    start_index: Annotated[int, Field(description="Pagination offset into the match list.")] = 0,
    max_results: Annotated[int | None, Field(description="Max matches returned (default 10, None = all).")] = 10,
) -> dict[str, Any]:
    """Fallback text search. Use this only when `get_context` and symbol tools are not enough."""
    return _compact_response(
        "search_code",
        SearchService(ctx).search_code(
            pattern=pattern,
            case_sensitive=case_sensitive,
            context_lines=context_lines,
            file_pattern=file_pattern,
            fuzzy=fuzzy,
            regex=regex,
            start_index=start_index,
            max_results=max_results,
        ),
        ctx,
    )


@mcp.tool(annotations=_read_only("Find files"))
@handle_mcp_tool_errors(return_type="list")
def find_files(
    pattern: Annotated[str, Field(description="Glob pattern (e.g. '*.py', 'src/**/test_*.ts').")],
    ctx: Context,
    max_results: Annotated[int | None, Field(description="Max paths returned (default 200, None = all; must be a positive integer).")] = 200,
) -> list[str]:
    """Locate likely files by glob pattern, then use `get_context` on the best candidate."""
    return FileDiscoveryService(ctx).find_files(pattern, max_results=max_results)


@mcp.tool(annotations=_read_only("Get symbol body"))
@handle_mcp_tool_errors(return_type="dict")
@with_concurrency_limit
def get_symbol_body(
    file_path: Annotated[str, Field(description="Project-relative file path.")],
    symbol_name: Annotated[str, Field(description="Symbol/method name.")],
    ctx: Context,
    compact: Annotated[bool, Field(description="Metadata only (omit source code).")] = False,
    owner: Annotated[str | None, Field(description="Enclosing class/struct name to disambiguate.")] = None,
) -> dict[str, Any]:
    """Return one symbol's metadata or bounded source. Use this when exact symbol code is needed.

    Pass ``owner`` (for example the enclosing class) when a file defines
    identically named methods so the right symbol is selected.
    """
    return _compact_response(
        "get_symbol_body",
        CodeIntelligenceService(ctx).get_symbol_body(file_path, symbol_name, compact=compact, owner=owner),
        ctx,
    )


@mcp.tool(annotations=_index_write("Refresh index"))
@handle_mcp_tool_errors(return_type="str")
@with_concurrency_limit
def refresh_index(ctx: Context) -> str:
    """Rebuild shallow + deep indexes when file discovery or symbols look stale."""
    return IndexManagementService(ctx).rebuild_index()


@mcp.tool(annotations=_index_write("Build deep index"))
@handle_mcp_tool_errors(return_type="str")
@with_concurrency_limit
def build_deep_index(ctx: Context) -> str:
    """Build the deep symbol index required for rich relationship and impact analysis."""
    return IndexManagementService(ctx).rebuild_deep_index()


@mcp.tool(annotations=_read_only("Get edit region"))
@handle_mcp_tool_errors(return_type="dict")
@with_concurrency_limit
def get_edit_region(
    file_path: Annotated[str, Field(description="Project-relative file path.")],
    ctx: Context,
    symbol: Annotated[str | None, Field(description="Symbol/method name to locate.")] = None,
    start_line: Annotated[int | None, Field(description="1-based start line (use with end_line instead of symbol).")] = None,
    end_line: Annotated[int | None, Field(description="1-based end line.")] = None,
    context_lines: Annotated[int, Field(description="Extra context lines before/after.")] = 5,
    owner: Annotated[str | None, Field(description="Enclosing class name to disambiguate.")] = None,
) -> dict[str, Any]:
    """Return a tight numbered excerpt around a symbol or line range for precise edits.

    When ``symbol`` is ambiguous because a file defines identically named
    methods, pass ``owner`` (the enclosing class) to disambiguate.
    """
    return _compact_response(
        "get_edit_region",
        FileEditService(ctx).get_edit_region(
            file_path=file_path,
            symbol=symbol,
            start_line=start_line,
            end_line=end_line,
            context_lines=context_lines,
            owner=owner,
        ),
        ctx,
    )


@mcp.tool(annotations=_read_only("Get project snapshot"))
@handle_mcp_tool_errors(return_type="dict")
@with_concurrency_limit
def get_project_snapshot(ctx: Context) -> dict[str, Any]:
    """Session-start overview of the repo. Use this once before drilling into a specific edit."""
    return _compact_response(
        "get_project_snapshot",
        ContextEngineService(ctx).get_context(intent="project"),
        ctx,
    )


@mcp.tool(annotations=_read_only("Get context"))
@handle_mcp_tool_errors(return_type="dict")
@with_concurrency_limit
def get_context(
    ctx: Context,
    target: Annotated[str, Field(description="Project-relative file path (e.g. 'src/pricing.py'). Optional when 'query' is given.")] = "",
    intent: Annotated[IntentType, Field(description="project | file | symbol | before_edit | impact")] = "before_edit",
    symbol: Annotated[str | None, Field(description="Symbol/method name inside the target (e.g. 'rateFor').")] = None,
    include_source: Annotated[bool, Field(description="Include a bounded source excerpt for the symbol.")] = True,
    max_related: Annotated[int, Field(description="Max related files/callers returned (1-50; values above 50 are capped).")] = 10,
    change_type: Annotated[ChangeType, Field(description="modify | rename | delete | signature_change | contract_change")] = "modify",
    owner: Annotated[str | None, Field(description="Enclosing class/struct name to disambiguate same-named methods.")] = None,
    query: Annotated[str | None, Field(description="Free-text description when target/symbol are unknown; resolved via BM25.")] = None,
) -> dict[str, Any]:
    """Primary tool. Returns normalized file, symbol, relationship, and impact context before editing.

    Pass ``owner`` (for example the enclosing class) when a symbol name is
    ambiguous within a file, so the engine can disambiguate identically
    named methods such as ``User.save`` vs ``Order.save``.

    Pass ``query`` as a free-text description (e.g. "pricing quote total")
    when you do not know the exact file or symbol. The engine runs a BM25
    search over the indexed symbols, resolves target/symbol/owner from
    the top match, and echoes the inference under ``query_resolution``.

    If ``target`` points to a previously-saved detail file under
    ``.blindspot/output/*.json``, the stored payload is returned verbatim
    so oversized responses never strand the caller.
    """
    detail_payload = _read_detail_file(ctx, target)
    if detail_payload is not None:
        return detail_payload

    return _compact_response(
        "get_context",
        ContextEngineService(ctx).get_context(
            target=target,
            intent=intent,
            symbol=symbol,
            include_source=include_source,
            max_related=max_related,
            change_type=change_type,
            owner=owner,
            query=query,
        ),
        ctx,
    )


def _read_detail_file(ctx: Context, target: str) -> dict[str, Any] | None:
    """Return the parsed JSON payload when ``target`` is a detail file."""
    if not isinstance(target, str) or not target.endswith(".json"):
        return None
    normalized = target.replace(os.sep, "/")
    if "/.blindspot/output/" not in f"/{normalized}":
        return None

    base_path = ""
    try:
        base_path = getattr(ctx.request_context.lifespan_context, "base_path", "") or ""
    except Exception:
        base_path = ""

    candidate = target if os.path.isabs(target) else os.path.join(base_path or ".", target)
    if not os.path.isfile(candidate):
        return None

    # Containment: the candidate must resolve inside
    # <base_path>/.blindspot/output/, so `../x/.blindspot/output/secret.json`
    # or symlinks cannot read arbitrary files.
    if not base_path:
        return None
    output_root = os.path.realpath(os.path.join(base_path, ".blindspot", "output"))
    resolved = os.path.realpath(candidate)
    try:
        if os.path.commonpath([output_root, resolved]) != output_root:
            return None
    except ValueError:
        return None
    if os.path.dirname(resolved) != output_root:
        return None

    try:
        with open(candidate, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception as exc:
        return {
            "status": "error",
            "message": f"Detail file could not be read: {exc}",
            "detail_file": target,
        }

    if isinstance(payload, dict):
        payload.setdefault("status", "success")
        payload["served_from_detail_file"] = target
        return payload
    return {
        "status": "success",
        "detail_file": target,
        "payload": payload,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Blindspot MCP server")
    parser.add_argument(
        "--project-path",
        dest="project_path",
        help="Set the project path on startup.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="Transport protocol to use (default: stdio).",
    )
    parser.add_argument(
        "--mount-path",
        dest="mount_path",
        default=None,
        help="Mount path when using SSE transport (ignored for streamable-http).",
    )
    parser.add_argument(
        "--indexer-path",
        dest="indexer_path",
        default=None,
        help="Custom path for storing indices.",
    )
    parser.add_argument(
        "--tool-prefix",
        dest="tool_prefix",
        default=None,
        help="Prefix to add to all tool names.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for SSE / streamable-http transport (default: 8000).",
    )
    parser.add_argument(
        "--host",
        dest="host",
        default=None,
        help="Bind host for SSE / streamable-http transport (default: 127.0.0.1).",
    )
    return parser.parse_args(argv)


def _apply_tool_prefix(prefix: str) -> None:
    """Rename registered tools to ``<prefix><name>``.

    Also rewrites the server instructions so the tool names referenced in
    prose match the renamed tools the client actually sees.
    """
    import re as _re

    tool_registry = None
    if hasattr(mcp, "_tool_manager") and hasattr(mcp._tool_manager, "_tools"):
        tool_registry = mcp._tool_manager._tools
    elif hasattr(mcp, "_tools"):
        tool_registry = mcp._tools

    if not tool_registry:
        logger.warning("Could not find tool registry to apply prefix")
        return

    new_registry = {}
    for name, tool in tool_registry.items():
        new_name = f"{prefix}{name}"
        tool.name = new_name
        new_registry[new_name] = tool

    if hasattr(mcp, "_tool_manager") and hasattr(mcp._tool_manager, "_tools"):
        mcp._tool_manager._tools = new_registry
    elif hasattr(mcp, "_tools"):
        mcp._tools = new_registry

    # Rewrite instruction text so `get_context(...)` becomes `<prefix>get_context(...)`.
    try:
        server_core = getattr(mcp, "_mcp_server", None)
        if server_core is not None and isinstance(server_core.instructions, str):
            names = "|".join(_re.escape(n) for n in CORE_CONTEXT_TOOL_NAMES if n)
            server_core.instructions = _re.sub(
                rf"(?<![A-Za-z0-9_])(`?)({names})(`?)",
                lambda m: f"{m.group(1)}{prefix}{m.group(2)}{m.group(3)}",
                server_core.instructions,
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not rewrite instructions for tool prefix: %s", exc)


def main(argv: list[str] | None = None) -> None:
    _setup_signal_handlers()
    args = _parse_args(argv)
    _CLI_CONFIG.project_path = args.project_path

    if args.indexer_path:
        ProjectSettings.custom_index_root = args.indexer_path
        try:
            os.makedirs(args.indexer_path, exist_ok=True)
        except Exception as exc:
            logger.error("Failed to create custom indexer path %s: %s", args.indexer_path, exc)
            raise SystemExit(1) from exc

    if args.tool_prefix:
        try:
            _apply_tool_prefix(args.tool_prefix)
        except Exception as exc:
            logger.error("Failed to apply tool prefix: %s", exc)
            raise SystemExit(1) from exc

    if args.transport in ("sse", "streamable-http"):
        import asyncio
        import uvicorn
        from .middleware import ProjectContextMiddleware

        mcp.settings.port = args.port
        if getattr(args, "host", None):
            mcp.settings.host = args.host
        starlette_app = mcp.sse_app(args.mount_path) if args.transport == "sse" else mcp.streamable_http_app()
        starlette_app.add_middleware(ProjectContextMiddleware)

        config = uvicorn.Config(
            starlette_app,
            host=mcp.settings.host,
            port=mcp.settings.port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        try:
            asyncio.run(server.serve())
        except RuntimeError as exc:
            logger.error("MCP server terminated with error: %s", exc)
            raise SystemExit(1) from exc
    else:
        try:
            mcp.run(transport=args.transport)
        except RuntimeError as exc:
            logger.error("MCP server terminated with error: %s", exc)
            raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
