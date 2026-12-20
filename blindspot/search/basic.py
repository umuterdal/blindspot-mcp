"""
Basic, pure-Python search strategy.

Search semantics: walks the tree, skips hidden directories/files and
configured exclusions, supports file_pattern matching against project-relative
paths (glob with '/' and '**'), attaches context lines with kind 'context',
skips binary files (NUL bytes), and returns paths with forward slashes.
"""
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .base import (
    SearchStrategy,
    _match_path_parts as _glob_match_path_parts,
    create_word_boundary_pattern,
    is_excluded_search_path,
    is_safe_regex_pattern,
    path_matches_glob,
    pattern_requires_multiline,
)

class BasicSearchStrategy(SearchStrategy):
    """
    A basic, pure-Python search strategy.

    This strategy iterates through files and lines manually. It's a fallback
    for when no advanced command-line search tools are available.
    """

    # Basic supports all advertised features (context lines, regex, fuzzy,
    # file patterns, case sensitivity); capabilities stay accurate if changed.
    supports_regex = True
    supports_fuzzy = True
    supports_case_sensitivity = True
    supports_context_lines = True
    supports_file_patterns = True

    @property
    def name(self) -> str:
        """The name of the search tool."""
        return 'basic'

    def is_available(self) -> bool:
        """This basic strategy is always available."""
        return True

    @staticmethod
    def _match_path_parts(path_parts: List[str], pat_parts: List[str]) -> bool:
        return _glob_match_path_parts(path_parts, pat_parts)

    def _matches_pattern(self, rel_path: str, pattern: str) -> bool:
        """Check if a project-relative path matches the glob pattern."""
        return path_matches_glob(rel_path, pattern)

    def search(
        self,
        pattern: str,
        base_path: str,
        case_sensitive: bool = True,
        context_lines: int = 0,
        file_pattern: Optional[str] = None,
        fuzzy: bool = False,
        regex: bool = False
    ) -> Dict[str, List[Tuple[int, str, str]]]:
        """
        Execute a basic, line-by-line search.

        Rows are (line_number, line_text, kind) with kind 'match' or
        'context' (matching parse_search_output from the CLI backends).
        """
        if fuzzy and regex:
            raise ValueError("fuzzy and regex are mutually exclusive; pass only one")

        results: Dict[str, List[Tuple[int, str, str]]] = {}
        
        flags = re.MULTILINE if case_sensitive else re.MULTILINE | re.IGNORECASE

        try:
            if regex:
                # Use regex mode - check for safety first
                if not is_safe_regex_pattern(pattern):
                    raise ValueError(f"Potentially unsafe regex pattern: {pattern}")
                search_regex = re.compile(pattern, flags)
            elif fuzzy:
                # Use word boundary pattern for partial matching
                search_pattern = create_word_boundary_pattern(pattern)
                search_regex = re.compile(search_pattern, flags)
            else:
                # Use literal string search
                search_regex = re.compile(re.escape(pattern), flags)
        except re.error as e:
            raise ValueError(f"Invalid regex pattern: {pattern}, error: {e}")

        multiline = pattern_requires_multiline(pattern, regex)

        file_filter = getattr(self, 'file_filter', None)
        exclude_dirs = list(getattr(self, 'exclude_dirs', []) or [])
        exclude_file_patterns = list(getattr(self, 'exclude_file_patterns', []) or [])
        base = Path(base_path)
        window = max(0, int(context_lines or 0))

        for root, dirs, files in os.walk(base_path):
            rel_root = os.path.relpath(root, base_path).replace('\\', '/')
            if rel_root == '.':
                rel_root = ''
            pruned = []
            for d in sorted(dirs):
                rel_dir = f"{rel_root}/{d}" if rel_root else d
                if d.startswith('.'):
                    continue
                try:
                    if is_excluded_search_path(rel_dir + '/x', exclude_dirs):
                        continue
                except Exception:
                    pass
                if file_filter:
                    try:
                        if file_filter.should_exclude_directory(d, rel_dir):
                            continue
                    except TypeError:
                        if file_filter.should_exclude_directory(d):
                            continue
                    except Exception:
                        pass
                pruned.append(d)
            dirs[:] = pruned

            for file in sorted(files):
                rel_path = f"{rel_root}/{file}" if rel_root else file
                rel_path = rel_path.replace('\\', '/')
                if file_pattern and not self._matches_pattern(rel_path, file_pattern):
                    continue
                if is_excluded_search_path(rel_path, exclude_dirs, exclude_file_patterns):
                    continue

                file_path = base / Path(rel_path)

                try:
                    with open(file_path, 'rb') as bf:
                        chunk = bf.read(8192)
                    if b'\x00' in chunk:
                        # Binary file: skip.
                        continue
                except (PermissionError, OSError):
                    continue

                try:
                    with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
                        content = f.read()
                except (PermissionError, OSError):
                    continue

                lines = content.splitlines()
                if multiline:
                    rows = self._multiline_rows(content, lines, search_regex, window)
                else:
                    rows = []
                    seen = set()
                    for idx, line in enumerate(lines):
                        if search_regex.search(line):
                            line_num = idx + 1
                            rows.append((line_num, line, 'match'))
                            seen.add(line_num)
                            if window:
                                start = max(0, idx - window)
                                end = min(len(lines), idx + window + 1)
                                for ctx_idx in range(start, end):
                                    ctx_num = ctx_idx + 1
                                    if ctx_num != line_num and ctx_num not in seen:
                                        rows.append((ctx_num, lines[ctx_idx], 'context'))
                                        seen.add(ctx_num)
                if rows:
                    rows.sort(key=lambda r: r[0])
                    results[rel_path] = rows

        return results

    @staticmethod
    def _multiline_rows(
        content: str,
        lines: List[str],
        search_regex: re.Pattern,
        window: int,
    ) -> List[Tuple[int, str, str]]:
        """Match a pattern containing newlines against the whole file text.

        Each match is reported once at its starting line with the matched
        text (which may span several lines). Context rows surround the full
        match span, not just its first line.
        """
        matches = []
        for match in search_regex.finditer(content):
            text = match.group(0)
            if not text:
                continue
            start_line = content.count("\n", 0, match.start()) + 1
            end_line = start_line + text.count("\n")
            matches.append((start_line, end_line, text))
        if not matches:
            return []

        rows: List[Tuple[int, str, str]] = [
            (start_line, text, "match") for start_line, _, text in matches
        ]
        if window:
            covered = set()
            for start_line, end_line, _ in matches:
                covered.update(range(start_line, end_line + 1))
            context_rows: Dict[int, Tuple[int, str, str]] = {}
            for start_line, end_line, _ in matches:
                low = max(1, start_line - window)
                high = min(len(lines), end_line + window)
                for line_num in range(low, high + 1):
                    if line_num in covered or line_num in context_rows:
                        continue
                    context_rows[line_num] = (
                        line_num,
                        lines[line_num - 1],
                        "context",
                    )
            rows.extend(context_rows.values())
        return rows
