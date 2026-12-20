"""
Search service for the Blindspot MCP server.

This service handles code search operations, search tool management,
and search strategy selection.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base_service import BaseService
from ..utils import FileFilter, ResponseFormatter, ValidationHelper
from ..search.base import ALWAYS_EXCLUDED_DIRS, is_excluded_search_path


class SearchService(BaseService):
    """Service for managing code search operations."""

    def __init__(self, ctx):
        super().__init__(ctx)
        self.file_filter = self._create_file_filter()

    def search_code(  # pylint: disable=too-many-arguments, too-many-locals
        self,
        pattern: str,
        case_sensitive: bool = True,
        context_lines: int = 0,
        file_pattern: Optional[str] = None,
        fuzzy: bool = False,
        regex: Optional[bool] = None,
        start_index: int = 0,
        max_results: Optional[int] = 10
    ) -> Dict[str, Any]:
        """Search for code patterns in the project."""
        self._require_project_setup()

        if regex is None:
            regex = False  # Default to literal search; only use regex when explicitly requested

        # Validate numeric/boolean options up front so strategy backends
        # (rg/grep/ag) fail with a clear message instead of a TypeError deep
        # inside subprocess args.
        if isinstance(context_lines, bool) or not isinstance(context_lines, int):
            raise ValueError(f"context_lines must be an integer (got {context_lines!r})")
        if context_lines < 0:
            raise ValueError(f"context_lines cannot be negative (got {context_lines})")
        if not isinstance(case_sensitive, bool):
            raise ValueError(f"case_sensitive must be a boolean (got {case_sensitive!r})")
        if not isinstance(fuzzy, bool):
            raise ValueError(f"fuzzy must be a boolean (got {fuzzy!r})")
        if regex is not None and not isinstance(regex, bool):
            raise ValueError(f"regex must be a boolean or None (got {regex!r})")

        if fuzzy and regex:
            raise ValueError(
                "fuzzy and regex are mutually exclusive; pass only one of them"
            )

        error = ValidationHelper.validate_search_pattern(pattern, regex)
        if error:
            raise ValueError(error)

        if file_pattern:
            error = ValidationHelper.validate_glob_pattern(file_pattern)
            if error:
                raise ValueError(f"Invalid file pattern: {error}")

        pagination_error = ValidationHelper.validate_pagination(start_index, max_results)
        if pagination_error:
            raise ValueError(pagination_error)

        if not self.settings:
            raise ValueError("Settings not available")

        strategies = self._available_strategies()
        if not strategies:
            raise ValueError("No search strategies available")

        failures: List[str] = []
        results = None
        for strategy in strategies:
            self._configure_strategy(strategy)
            try:
                results = strategy.search(
                    pattern=pattern,
                    base_path=self.base_path,
                    case_sensitive=case_sensitive,
                    context_lines=context_lines,
                    file_pattern=file_pattern,
                    fuzzy=fuzzy,
                    regex=regex
                )
                if isinstance(results, dict) and "error" in results:
                    details = results.get("details")
                    message = results.get("error")
                    if details:
                        message = f"{message}: {details}"
                    raise RuntimeError(str(message))
                break
            except Exception as exc:
                # Backend runtime/dialect errors: try the next strategy.
                # Input validation (regex safety, glob, pagination, fuzzy+regex
                # exclusivity) already ran above and raises immediately.
                failures.append(f"{strategy.name}: {exc}")
                results = None
                continue

        if results is None:
            detail = "; ".join(failures) if failures else "unknown error"
            raise ValueError(
                f"Search failed across all available backends ({detail})"
            )

        results = self._filter_results(results)
        try:
            formatted_results, pagination = self._paginate_results(
                results,
                start_index=start_index,
                max_results=max_results,
                context_lines=context_lines
            )
            return ResponseFormatter.search_results_response(
                formatted_results,
                pagination
            )
        except Exception as exc:
            raise ValueError(f"Search failed: {exc}") from exc

    def _available_strategies(self) -> List[Any]:
        """Return available strategies in priority order."""
        settings = self.settings
        if settings is None:
            return []
        strategies = list(getattr(settings, "available_strategies", None) or [])
        if not strategies:
            try:
                settings.refresh_available_strategies()
            except Exception:  # pragma: no cover - defensive
                pass
            strategies = list(getattr(settings, "available_strategies", None) or [])
        if not strategies:
            preferred = None
            try:
                preferred = settings.get_preferred_search_tool()
            except Exception:  # pragma: no cover - defensive
                preferred = None
            if preferred is not None:
                strategies = [preferred]
        return strategies

    def refresh_search_tools(self) -> str:
        """Refresh the available search tools."""
        if not self.settings:
            raise ValueError("Settings not available")

        self.settings.refresh_available_strategies()
        config = self.settings.get_search_tools_config()

        available = config['available_tools']
        preferred = config['preferred_tool']
        return f"Search tools refreshed. Available: {available}. Preferred: {preferred}."

    def get_search_capabilities(self) -> Dict[str, Any]:
        """Get information about search capabilities and available tools."""
        if not self.settings:
            return {"error": "Settings not available"}

        config = self.settings.get_search_tools_config()

        strategies = self._available_strategies()
        preferred = strategies[0] if strategies else None
        if preferred is None:
            preferred = self.settings.get_preferred_search_tool()

        def _supported(attr: str) -> bool:
            if preferred is None:
                return False
            return bool(getattr(preferred, attr, True))

        capabilities = {
            "available_tools": config.get('available_tools', []),
            "preferred_tool": config.get('preferred_tool', 'basic'),
            "supports_regex": _supported('supports_regex'),
            "supports_fuzzy": _supported('supports_fuzzy'),
            "supports_case_sensitivity": _supported('supports_case_sensitivity'),
            "supports_context_lines": _supported('supports_context_lines'),
            "supports_file_patterns": _supported('supports_file_patterns')
        }

        return capabilities

    def _configure_strategy(self, strategy) -> None:
        """Apply shared exclusion configuration to the strategy if supported."""
        configure = getattr(strategy, 'configure_excludes', None)
        if not configure:
            return

        try:
            configure(self.file_filter)
        except Exception:  # pragma: no cover - defensive fallback
            pass

    def _create_file_filter(self) -> FileFilter:
        """Build a shared file filter drawing from project settings."""
        additional_dirs: List[str] = []
        additional_file_patterns: List[str] = []

        settings = self.settings
        if settings:
            try:
                config = settings.get_file_watcher_config()
            except Exception:  # pragma: no cover - fallback if config fails
                config = {}

            for key in ('exclude_patterns', 'additional_exclude_patterns'):
                patterns = config.get(key) or []
                for pattern in patterns:
                    if not isinstance(pattern, str):
                        continue
                    normalized = pattern.strip()
                    if not normalized:
                        continue
                    additional_dirs.append(normalized)
                    additional_file_patterns.append(normalized)

        # Merge project-level `.blindspot.yaml` exclude_dirs so search honors
        # the same exclusions as ProjectStructure/indexers.
        base_path = getattr(self, "base_path", None)
        if base_path:
            try:
                from ..config import get_config

                project_config = get_config(base_path)
                for entry in project_config.exclude_dirs or []:
                    if isinstance(entry, str) and entry.strip():
                        normalized = entry.strip()
                        if normalized not in additional_dirs:
                            additional_dirs.append(normalized)
            except Exception:  # pragma: no cover - defensive
                pass

        file_filter = FileFilter(additional_dirs or None)

        if additional_file_patterns:
            file_filter.exclude_files.update(additional_file_patterns)

        return file_filter

    def _filter_results(self, results: Dict[str, Any]) -> Dict[str, Any]:
        """Filter out matches under excluded/hidden paths.

        Uses the search-specific filter in ``blindspot.search.base`` rather
        than ``FileFilter.should_process_path``: search must still find text
        in files whose extensions are not index-supported (pyproject.toml,
        Makefile, Dockerfile, requirements.txt, ...).
        """
        if not isinstance(results, dict) or not results:
            return results

        if 'error' in results:
            return results

        exclude_dirs: List[str] = list(ALWAYS_EXCLUDED_DIRS)
        exclude_files: List[str] = []
        if self.file_filter:
            exclude_dirs.extend(str(d) for d in getattr(self.file_filter, 'exclude_dirs', ()))
            exclude_files.extend(str(f) for f in getattr(self.file_filter, 'exclude_files', ()))

        # Merge project-level yaml exclude dirs even if base_path changed after
        # the service (and its file_filter) was created.
        base_path = getattr(self, "base_path", None)
        if base_path:
            try:
                from ..config import get_config

                project_config = get_config(base_path)
                for entry in project_config.exclude_dirs or []:
                    if isinstance(entry, str) and entry.strip():
                        normalized = entry.strip()
                        if normalized not in exclude_dirs:
                            exclude_dirs.append(normalized)
            except Exception:  # pragma: no cover - defensive
                pass

        if not base_path:
            return results

        filtered: Dict[str, Any] = {}
        for rel_path, matches in results.items():
            if not isinstance(rel_path, str):
                continue
            try:
                if not is_excluded_search_path(rel_path, exclude_dirs, exclude_files):
                    filtered[rel_path] = matches
            except Exception:  # pragma: no cover - defensive fallback
                continue

        return filtered

    def _paginate_results(
        self,
        results: Dict[str, Any],
        start_index: int,
        max_results: Optional[int],
        context_lines: int = 0,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Apply pagination to search results and format them for responses.

        Match rows drive pagination; context rows (from ``context_lines``)
        are attached around each match instead of being counted as hits.
        """
        normalized: Dict[str, List[Tuple[int, str, str]]] = {}
        total_matches = 0
        for path, matches in results.items():
            if not isinstance(path, str) or not isinstance(matches, (list, tuple)):
                continue
            rows: List[Tuple[int, str, str]] = []
            for match in matches:
                if not isinstance(match, (list, tuple)) or len(match) < 2:
                    continue
                kind = match[2] if len(match) >= 3 else "match"
                rows.append((match[0], match[1], kind))
                if kind == "match":
                    total_matches += 1
            normalized[path] = sorted(rows, key=lambda pair: pair[0])

        effective_start = min(max(start_index, 0), total_matches)

        if total_matches == 0 or effective_start >= total_matches:
            pagination = self._build_pagination_metadata(
                total_matches=total_matches,
                returned=0,
                start_index=effective_start,
                max_results=max_results
            )
            return [], pagination

        collected: List[Dict[str, Any]] = []
        current_index = 0

        sorted_items = sorted(normalized.items(), key=lambda item: item[0])

        for path, rows in sorted_items:
            for line_number, content, kind in rows:
                if kind != "match":
                    continue
                if current_index >= effective_start:
                    if max_results is None or len(collected) < max_results:
                        window = max(0, int(context_lines or 0))
                        match_end = line_number + str(content).count("\n")
                        collected.append({
                            "file": path,
                            "line": line_number,
                            "text": content,
                            "is_match": True,
                            "context": [
                                {"line": ctx_line, "text": ctx_text}
                                for ctx_line, ctx_text, ctx_kind in rows
                                if ctx_kind == "context"
                                and not (line_number <= ctx_line <= match_end)
                                and (
                                    line_number - ctx_line <= window
                                    if ctx_line < line_number
                                    else ctx_line - match_end <= window
                                )
                            ] if window else [],
                        })
                    else:
                        break
                current_index += 1
            if max_results is not None and len(collected) >= max_results:
                break

        pagination = self._build_pagination_metadata(
            total_matches=total_matches,
            returned=len(collected),
            start_index=effective_start,
            max_results=max_results
        )
        return collected, pagination

    @staticmethod
    def _build_pagination_metadata(
        total_matches: int,
        returned: int,
        start_index: int,
        max_results: Optional[int]
    ) -> Dict[str, Any]:
        """Construct pagination metadata for search responses."""
        end_index = start_index + returned
        metadata: Dict[str, Any] = {
            "total_matches": total_matches,
            "returned": returned,
            "start_index": start_index,
            "has_more": end_index < total_matches
        }

        if max_results is not None:
            metadata["max_results"] = max_results

        metadata["end_index"] = end_index
        return metadata
