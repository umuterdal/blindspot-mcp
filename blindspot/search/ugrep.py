"""
Search Strategy for ugrep

Search semantics: ugrep skips hidden files by default (--hidden is NOT
passed), configure_excludes entries and .blindspot are passed via --ignore,
and fuzzy mode uses the same boundary-aware regex pattern as the other
backends (not ugrep's native --fuzzy edit-distance mode) for parity. Both
'ugrep' and 'ug' executables are accepted.
"""
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from .base import (
    ALWAYS_EXCLUDED_DIRS,
    SearchStrategy,
    parse_search_output,
    path_matches_glob,
    create_word_boundary_pattern,
    is_safe_regex_pattern,
    pattern_requires_multiline,
)


# Hard cap so a pathological regex or huge repo cannot hang the MCP server.
SEARCH_TIMEOUT = 30

class UgrepStrategy(SearchStrategy):
    """Search strategy using the 'ugrep' or 'ug' command-line tool."""

    @property
    def name(self) -> str:
        """The name of the search tool."""
        return 'ugrep'

    @staticmethod
    def _resolve_executable() -> Optional[str]:
        """Return the first available ugrep executable (ugrep or ug)."""
        for candidate in ('ugrep', 'ug'):
            resolved = shutil.which(candidate)
            if resolved:
                return resolved
        return None

    def is_available(self) -> bool:
        """Check if 'ugrep' or 'ug' command is available on the system."""
        return self._resolve_executable() is not None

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
        Execute a search using the 'ugrep' command-line tool.
        
        Args:
            pattern: The search pattern
            base_path: Directory to search in
            case_sensitive: Whether search is case sensitive
            context_lines: Number of context lines to show
            file_pattern: File pattern to filter
            fuzzy: Enable word-boundary matching (same pattern as other backends)
            regex: Enable regex pattern matching
        """
        if fuzzy and regex:
            raise ValueError("fuzzy and regex are mutually exclusive; pass only one")

        if pattern_requires_multiline(pattern, regex):
            # ugrep is line-oriented: fall back to a backend that handles
            # multi-line matches instead of silently matching line fragments.
            raise RuntimeError(
                "ugrep does not support multiline patterns; "
                "falling back to another search backend"
            )

        executable = self._resolve_executable()
        if not executable:
            raise RuntimeError(
                "ugrep (ugrep/ug) command not found. Please ensure it's installed and in your PATH."
            )

        cmd = [executable, '-r', '--line-number', '--no-heading']

        # Prepare search pattern
        search_pattern = pattern

        if regex:
            # Use regex mode - check for safety first
            if not is_safe_regex_pattern(pattern):
                raise ValueError(f"Potentially unsafe regex pattern: {pattern}")
            # Don't add --fixed-strings, use regex mode
        elif fuzzy:
            # Same boundary-aware pattern as grep/ripgrep/ag/basic.
            search_pattern = create_word_boundary_pattern(pattern)
        else:
            # Use literal string search
            cmd.append('--fixed-strings')

        if not case_sensitive:
            cmd.append('--ignore-case')
        
        if context_lines > 0:
            cmd.extend(['-A', str(context_lines), '-B', str(context_lines)])
            
        path_glob: Optional[str] = None
        if file_pattern:
            if '/' in file_pattern.replace('\\', '/'):
                # Path-qualified globs are enforced on parsed relative paths
                # instead of relying on --include basename matching.
                path_glob = file_pattern
            else:
                cmd.extend(['--include', file_pattern])

        processed_patterns = set()
        exclude_dirs = getattr(self, 'exclude_dirs', [])
        exclude_file_patterns = getattr(self, 'exclude_file_patterns', [])

        for directory in list(ALWAYS_EXCLUDED_DIRS) + list(exclude_dirs):
            normalized = str(directory).strip().replace('\\', '/').strip('/')
            if not normalized or normalized in processed_patterns:
                continue
            if any(ch in normalized for ch in '*?['):
                cmd.extend(['--ignore', f'{normalized}/**'])
            else:
                cmd.extend(['--ignore', f'**/{normalized}/**'])
            processed_patterns.add(normalized)

        for file_pat in exclude_file_patterns:
            normalized = str(file_pat).strip()
            if not normalized or normalized in processed_patterns:
                continue
            if normalized.startswith('!'):
                ignore_pattern = normalized[1:]
            elif any(ch in normalized for ch in '*?[') or '/' in normalized:
                ignore_pattern = normalized
            else:
                ignore_pattern = f'**/{normalized}'
            cmd.extend(['--ignore', ignore_pattern])
            processed_patterns.add(normalized)

        # Add '--' to treat pattern as a literal argument, preventing injection
        cmd.append('--')
        cmd.append(search_pattern)
        cmd.append('.')  # Use current directory since we set cwd=base_path

        try:
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                check=False,  # Do not raise exception on non-zero exit codes
                cwd=base_path,  # Set working directory to project base path for proper pattern resolution
                timeout=SEARCH_TIMEOUT,
            )
            
            # ugrep exits with 1 if no matches are found, which is not an error for us.
            # It exits with 2 for actual errors.
            if process.returncode > 1:
                error_output = (process.stderr or '').strip()
                raise RuntimeError(
                    f"ugrep execution failed with code {process.returncode}: {error_output}"
                )

            results = parse_search_output(process.stdout, base_path)
            if path_glob:
                results = {
                    rel: rows
                    for rel, rows in results.items()
                    if path_matches_glob(rel, path_glob)
                }
            return results

        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ugrep timed out after {SEARCH_TIMEOUT}s") from exc
        except FileNotFoundError as exc:
            raise RuntimeError(
                "ugrep (ugrep/ug) command not found. Please ensure it's installed and in your PATH."
            ) from exc
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"An error occurred while running ugrep: {e}") from e
