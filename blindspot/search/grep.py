"""
Search Strategy for standard grep

Search semantics: grep is recursive from the project root. It skips hidden
directories/files via --exclude-dir globs, ignores backend exclusion entries
from configure_excludes (and always .blindspot), respects case/regex/fuzzy
flags, and prefers PCRE (-P) when compiled in so \\d, \\b, \\w and lookbehind
behave like ripgrep/ugrep; otherwise it falls back to POSIX ERE (-E).
"""
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from .base import (
    ALWAYS_EXCLUDED_DIRS,
    SearchStrategy,
    is_excluded_search_path,
    parse_search_output,
    path_matches_glob,
    create_word_boundary_pattern,
    is_safe_regex_pattern,
    pattern_requires_multiline,
)


# Hard cap so a pathological regex or huge repo cannot hang the MCP server.
SEARCH_TIMEOUT = 30

_PCRE_SUPPORT: Dict[str, bool] = {}


def _grep_supports_pcre(executable: str) -> bool:
    """Probe whether the grep binary was built with PCRE (-P) support."""
    if executable in _PCRE_SUPPORT:
        return _PCRE_SUPPORT[executable]
    supported = False
    try:
        probe = subprocess.run(
            [executable, '-P', '', '/dev/null'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            check=False,
            timeout=5,
        )
        stderr = (probe.stderr or '').lower()
        supported = probe.returncode in (0, 1) and 'not supported' not in stderr
    except Exception:
        supported = False
    _PCRE_SUPPORT[executable] = supported
    return supported


class GrepStrategy(SearchStrategy):
    """
    Search strategy using the standard 'grep' command-line tool.
    
    This is intended as a fallback for when more advanced tools like
    ugrep, ripgrep, or ag are not available.
    """

    @property
    def name(self) -> str:
        """The name of the search tool."""
        return 'grep'

    def is_available(self) -> bool:
        """Check if 'grep' command is available on the system."""
        return shutil.which('grep') is not None

    def search(
        self,
        pattern: str,
        base_path: str,
        case_sensitive: bool = True,
        context_lines: int = 0,
        file_pattern: Optional[str] = None,
        fuzzy: bool = False,
        regex: bool = False
    ) -> Dict[str, List[Tuple[int, str]]]:
        """
        Execute a search using standard grep.

        Args:
            pattern: The search pattern
            base_path: Directory to search in
            case_sensitive: Whether search is case sensitive
            context_lines: Number of context lines to show
            file_pattern: File pattern to filter
            fuzzy: Enable word boundary matching
            regex: Enable regex pattern matching
        """
        if fuzzy and regex:
            raise ValueError("fuzzy and regex are mutually exclusive; pass only one")

        if pattern_requires_multiline(pattern, regex):
            # GNU grep matches line by line: a literal newline in a -F
            # pattern would silently become an OR of unrelated lines.
            raise RuntimeError(
                "grep does not support multiline patterns; "
                "falling back to another search backend"
            )

        executable = shutil.which('grep') or 'grep'

        # -r: recursive, -n: line number, -Z: NUL-terminate filename so
        # hyphenated paths/colons in content parse unambiguously.
        cmd = [executable, '-r', '-n', '-Z']

        # Prepare search pattern
        search_pattern = pattern
        
        if regex:
            # Use regex mode - check for safety first. Never fall back to
            # --no-ignore style behavior; grep has no gitignore awareness.
            if not is_safe_regex_pattern(pattern):
                raise ValueError(f"Potentially unsafe regex pattern: {pattern}")
            cmd.append('-P' if _grep_supports_pcre(executable) else '-E')
        elif fuzzy:
            # Use word boundary pattern for partial matching
            search_pattern = create_word_boundary_pattern(pattern)
            cmd.append('-P' if _grep_supports_pcre(executable) else '-E')
        else:
            # Literal search (regex=False). Never auto-promote to -E: the
            # other strategies (ripgrep/ag/ugrep) all use fixed-string mode
            # when regex is False, and auto-detection made grep results
            # differ from every other backend for patterns like `foo|bar`.
            cmd.append('-F')

        if not case_sensitive:
            cmd.append('-i')

        if context_lines > 0:
            cmd.extend(['-A', str(context_lines)])
            cmd.extend(['-B', str(context_lines)])

        path_glob: Optional[str] = None

        if file_pattern:
            if '/' in file_pattern.replace('\\', '/'):
                # grep --include matches basenames only; filter results by
                # project-relative path after parsing instead.
                path_glob = file_pattern
            else:
                cmd.append(f'--include={file_pattern}')

        # Never search hidden directories (covers .git/.venv/.blindspot) or
        # any explicitly configured exclusion. POSIX bracket globs match dot
        # directories other than . and ..; GNU grep does not special-case -Z
        # output for excluded directories.
        cmd.append('--exclude-dir=.[!.]*')
        cmd.append('--exclude-dir=..?*')

        exclude_dirs = getattr(self, 'exclude_dirs', [])
        exclude_file_patterns = getattr(self, 'exclude_file_patterns', [])

        processed_dirs = set()
        for directory in list(ALWAYS_EXCLUDED_DIRS) + list(exclude_dirs):
            normalized = str(directory).strip().replace('\\', '/').strip('/')
            if not normalized or normalized in processed_dirs:
                continue
            if '/' in normalized:
                # grep --exclude-dir matches basenames only; path-qualified
                # exclusions are enforced centrally by SearchService.
                continue
            cmd.append(f'--exclude-dir={normalized}')
            processed_dirs.add(normalized)

        processed_files = set()
        for file_pat in exclude_file_patterns:
            normalized = str(file_pat).strip()
            if not normalized or normalized in processed_files:
                continue
            if normalized.startswith('!'):
                normalized = normalized[1:]
            cmd.append(f'--exclude={normalized}')
            processed_files.add(normalized)

        # Add -- to treat pattern as a literal argument, preventing injection
        cmd.append('--')
        cmd.append(search_pattern)
        cmd.append('.')  # Use current directory since we set cwd=base_path
        
        try:
            # grep exits with 1 if no matches are found, which is not an error.
            # It exits with 0 on success (match found). >1 for errors.
            process = subprocess.run(
                cmd, 
                capture_output=True, 
                text=True, 
                encoding='utf-8',
                errors='replace',
                check=False,
                cwd=base_path,  # Set working directory to project base path for proper pattern resolution
                timeout=SEARCH_TIMEOUT,
            )
            
            if process.returncode > 1:
                raise RuntimeError(
                    f"grep failed with exit code {process.returncode}: "
                    f"{process.stderr.strip()}"
                )

            results = parse_search_output(process.stdout, base_path)
            if path_glob:
                results = {
                    rel: rows
                    for rel, rows in results.items()
                    if path_matches_glob(rel, path_glob)
                }
            exclude_dirs = list(ALWAYS_EXCLUDED_DIRS) + list(exclude_dirs)
            return {
                rel: rows
                for rel, rows in results.items()
                if not is_excluded_search_path(
                    rel, exclude_dirs, exclude_file_patterns
                )
            }
        
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"grep timed out after {SEARCH_TIMEOUT}s") from exc
        except FileNotFoundError as exc:
            raise RuntimeError("'grep' not found. Please install it and ensure it's in your PATH.") from exc
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"An error occurred while running grep: {e}") from e
