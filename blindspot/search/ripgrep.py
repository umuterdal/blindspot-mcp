"""
Search Strategy for ripgrep

Search semantics: ripgrep's defaults are used for ignore handling (respects
.gitignore/.ignore/.rgignore and skips hidden files/directories by default;
no --no-ignore), plus explicit --glob exclusions for configure_excludes and
.blindspot. Output uses --null so filenames are NUL-terminated.
"""
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from .base import (
    ALWAYS_EXCLUDED_DIRS,
    SearchStrategy,
    is_excluded_search_path,
    literal_to_multiline_regex,
    normalize_multiline_regex,
    parse_ripgrep_json_output,
    parse_search_output,
    create_word_boundary_pattern,
    is_safe_regex_pattern,
    pattern_requires_multiline,
    uses_backend_regex_syntax,
)


# Hard cap so a pathological regex or huge repo cannot hang the MCP server.
SEARCH_TIMEOUT = 30

class RipgrepStrategy(SearchStrategy):
    """Search strategy using the 'ripgrep' (rg) command-line tool."""

    @property
    def name(self) -> str:
        """The name of the search tool."""
        return 'ripgrep'

    def is_available(self) -> bool:
        """Check if 'rg' command is available on the system."""
        return shutil.which('rg') is not None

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
        Execute a search using ripgrep.
        
        Args:
            pattern: The search pattern
            base_path: Directory to search in
            case_sensitive: Whether search is case sensitive
            context_lines: Number of context lines to show
            file_pattern: File pattern to filter
            fuzzy: Enable word boundary matching (not true fuzzy search)
            regex: Enable regex pattern matching
        """
        if fuzzy and regex:
            raise ValueError("fuzzy and regex are mutually exclusive; pass only one")

        multiline = pattern_requires_multiline(pattern, regex)
        if multiline:
            # --json reports absolute match offsets so a match spanning
            # several lines is emitted once with its full matched text.
            cmd = ['rg', '--json', '--no-require-git', '--multiline']
        else:
            cmd = ['rg', '--line-number', '--no-heading', '--color=never', '--null', '--no-require-git']

        if not case_sensitive:
            cmd.append('--ignore-case')

        # Prepare search pattern
        search_pattern = pattern
        
        if regex:
            # Use regex mode - check for safety first
            if not is_safe_regex_pattern(pattern):
                raise ValueError(f"Potentially unsafe regex pattern: {pattern}")
            # Lookarounds, \p{..}, backrefs etc. need PCRE2 in ripgrep.
            if uses_backend_regex_syntax(pattern):
                cmd.append('--pcre2')
            # Don't add --fixed-strings, use regex mode
        elif fuzzy:
            # Use word boundary pattern for partial matching
            search_pattern = create_word_boundary_pattern(pattern)
        else:
            # Use literal string search
            cmd.append('--fixed-strings')

        if multiline:
            # Fixed-string and regex multiline patterns must match BOTH LF
            # and CRLF files (line-based backends see LF content); a literal
            # newline becomes a regex class and fixed-strings is dropped.
            cmd = [flag for flag in cmd if flag != '--fixed-strings']
            if regex or fuzzy:
                search_pattern = normalize_multiline_regex(search_pattern)
            else:
                search_pattern = literal_to_multiline_regex(search_pattern)

        if context_lines > 0:
            cmd.extend(['--context', str(context_lines)])
            
        # Search hidden files so allow-listed dotfiles (.env, .gitignore, ...)
        # can be found, but never descend into hidden directories. Hidden
        # files that are not allow-listed are dropped by the shared filter.
        cmd.extend([
            '--hidden',
            '--glob', '!**/.*/**',
        ])
        if file_pattern:
            cmd.extend(['--glob', file_pattern])

        exclude_dirs = getattr(self, 'exclude_dirs', [])
        exclude_file_patterns = getattr(self, 'exclude_file_patterns', [])

        processed_patterns = set()

        for directory in list(ALWAYS_EXCLUDED_DIRS) + list(exclude_dirs):
            normalized = str(directory).strip().replace('\\', '/').strip('/')
            if not normalized or normalized in processed_patterns:
                continue
            if any(ch in normalized for ch in '*?['):
                glob = f'!{normalized}/**'
            else:
                glob = f'!**/{normalized}/**'
            cmd.extend(['--glob', glob])
            processed_patterns.add(normalized)

        for file_pat in exclude_file_patterns:
            normalized = str(file_pat).strip()
            if not normalized or normalized in processed_patterns:
                continue
            if normalized.startswith('!'):
                glob_pattern = normalized
            elif any(ch in normalized for ch in '*?[') or '/' in normalized:
                glob_pattern = f'!{normalized}'
            else:
                glob_pattern = f'!**/{normalized}'
            cmd.extend(['--glob', glob_pattern])
            processed_patterns.add(normalized)

        # Add -- to treat pattern as a literal argument, preventing injection
        cmd.append('--')
        cmd.append(search_pattern)
        cmd.append('.')  # Use current directory since we set cwd=base_path
        
        try:
            # ripgrep exits with 1 if no matches are found, which is not an error.
            # It exits with 2 for actual errors.
            process = subprocess.run(
                cmd, 
                capture_output=True, 
                text=True, 
                encoding='utf-8',
                errors='replace',
                check=False,  # Do not raise CalledProcessError on non-zero exit
                cwd=base_path,  # Set working directory to project base path for proper glob resolution
                timeout=SEARCH_TIMEOUT,
            )
            if process.returncode > 1:
                raise RuntimeError(
                    f"ripgrep failed with exit code {process.returncode}: "
                    f"{process.stderr.strip()}"
                )

            if multiline:
                results = parse_ripgrep_json_output(
                    process.stdout, base_path, multiline=True
                )
            else:
                results = parse_search_output(process.stdout, base_path)
            exclude_dirs = list(ALWAYS_EXCLUDED_DIRS) + list(exclude_dirs)
            return {
                rel: rows
                for rel, rows in results.items()
                if not is_excluded_search_path(
                    rel, exclude_dirs, exclude_file_patterns
                )
            }
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ripgrep timed out after {SEARCH_TIMEOUT}s") from exc
        except FileNotFoundError as exc:
            raise RuntimeError("ripgrep (rg) not found. Please install it and ensure it's in your PATH.") from exc
        except RuntimeError:
            raise
        except Exception as e:
            # Re-raise other potential exceptions like permission errors
            raise RuntimeError(f"An error occurred while running ripgrep: {e}") from e
