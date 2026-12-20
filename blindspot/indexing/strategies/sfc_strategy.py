"""
Single-file component (SFC) parsing strategy for Vue and Svelte.

Extracts the contents of ``<script>`` / ``<script setup>`` blocks and
parses them with the existing TypeScript or JavaScript strategy. Non-script
content (template, style) is blanked while preserving newlines so symbol
line numbers stay accurate for the original file.
"""

import re
from typing import Dict, List, Tuple

from .base_strategy import ParsingStrategy
from .typescript_strategy import TypeScriptParsingStrategy
from .javascript_strategy import JavaScriptParsingStrategy
from ..models import SymbolInfo, FileInfo


# ``<script>`` blocks, optionally with attributes (``setup``, ``lang="ts"``,
# ``lang='tsx'``, ``context="module"``, ...). ``\b`` after ``script`` avoids
# matching ``<scriptx>``; ``</script>`` is matched case-insensitively without
# backreferences so mismatched quoting in attributes cannot break extraction.
_SCRIPT_BLOCK_RE = re.compile(
    r"<script\b([^>]*)>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_TS_LANG_RE = re.compile(
    r"""\blang\s*=\s*['"]?\s*(ts|tsx|typescript)\b""",
    re.IGNORECASE,
)
_EXTERNAL_SRC_RE = re.compile(r"""(?:^|\s)src\s*=""", re.IGNORECASE)


class SfcParsingStrategy(ParsingStrategy):
    """Parses ``<script>`` blocks of Vue/Svelte single-file components."""

    def __init__(self, language_name: str = "vue"):
        self.language_name = language_name
        self._ts_strategy = TypeScriptParsingStrategy()
        self._js_strategy = JavaScriptParsingStrategy()

    def get_language_name(self) -> str:
        return self.language_name

    def get_supported_extensions(self) -> List[str]:
        return ['.vue'] if self.language_name == "vue" else ['.svelte']

    @staticmethod
    def _extract_script_blocks(content: str) -> Tuple[str, str]:
        """Return ``(masked_content, script_language)``.

        ``masked_content`` keeps the original line count: script block
        bodies stay on their original lines and all other content is
        replaced by blank lines. ``script_language`` is ``"typescript"``
        when any block declares ``lang="ts"`` / ``lang="tsx"`` /
        ``lang="typescript"``, otherwise ``"javascript"``.
        """
        if not content:
            return "", "javascript"

        lines = content.splitlines(keepends=True)
        line_starts: List[int] = []
        offset = 0
        for line in lines:
            line_starts.append(offset)
            offset += len(line)

        # Keep only the line endings so every blanked line still counts.
        masked = [
            line[len(line.rstrip("\r\n")):] for line in lines
        ]
        has_ts = False
        found = False

        for match in _SCRIPT_BLOCK_RE.finditer(content):
            found = True
            attrs = match.group(1) or ""
            if _TS_LANG_RE.search(attrs):
                has_ts = True
            if _EXTERNAL_SRC_RE.search(attrs):
                # External script (``<script src="...">``): no inline body.
                continue
            body_start = match.start(2)
            body_end = match.end(2)
            if body_start >= body_end:
                continue
            start_line = content.count("\n", 0, body_start)
            end_line = content.count("\n", 0, body_end)
            if start_line >= len(lines):
                continue
            end_line = min(end_line, len(lines) - 1)
            for line_no in range(start_line, end_line + 1):
                src_start = line_starts[line_no]
                src_end = src_start + len(lines[line_no])
                seg_start = max(body_start, src_start)
                seg_end = min(body_end, src_end)
                if seg_start >= seg_end:
                    continue
                ending = lines[line_no][len(lines[line_no].rstrip("\r\n")):]
                masked[line_no] = (
                    " " * (seg_start - src_start)
                    + content[seg_start:seg_end].rstrip("\r\n")
                    + ending
                )

        if not found:
            return "", "javascript"
        return "".join(masked), "typescript" if has_ts else "javascript"

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        masked, script_language = self._extract_script_blocks(content)
        line_count = len(content.splitlines())

        if not masked.strip():
            return {}, FileInfo(
                language=self.language_name,
                line_count=line_count,
                symbols={"functions": [], "classes": [], "methods": []},
                imports=[],
                exports=[],
            )

        strategy = (
            self._ts_strategy
            if script_language == "typescript"
            else self._js_strategy
        )
        symbols, file_info = strategy.parse_file(file_path, masked)

        file_info.language = self.language_name
        file_info.line_count = line_count
        return symbols, file_info
