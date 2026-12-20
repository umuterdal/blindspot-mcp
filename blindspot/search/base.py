"""
Search Strategies for Code Indexer

This module defines the abstract base class for search strategies and will contain
concrete implementations for different search tools like ugrep, ripgrep, etc.
"""
import base64
import fnmatch
import json
import os
import re
import sys
import warnings
from abc import ABC, abstractmethod
from typing import Dict, Iterable, List, Optional, Tuple, TYPE_CHECKING

from ..constants import SUPPORTED_FILENAMES
from ..indexing.qualified_names import normalize_file_path

try:  # Python 3.11+
    from re import _parser as _sre_parse, _constants as _sre_constants
except ImportError:  # pragma: no cover - older Python fallback
    import sre_parse as _sre_parse  # type: ignore
    import sre_constants as _sre_constants  # type: ignore

if TYPE_CHECKING:  # pragma: no cover
    from ..utils.file_filter import FileFilter

_REPEAT_OPS = {
    _sre_constants.MAX_REPEAT,
    _sre_constants.MIN_REPEAT,
}
if hasattr(_sre_constants, "POSSESSIVE_REPEAT"):
    _REPEAT_OPS.add(_sre_constants.POSSESSIVE_REPEAT)
_ASSERT_OPS = {
    _sre_constants.ASSERT,
    _sre_constants.ASSERT_NOT,
}
_ATOMIC_GROUP = getattr(_sre_constants, "ATOMIC_GROUP", None)
_MAX_REPEAT = _sre_constants.MAXREPEAT

# Directories that are never searched, regardless of backend/tool defaults.
# `.blindspot` holds the MCP server's own index/output artifacts; hidden
# directories in general are filtered out by ``is_excluded_search_path``.
ALWAYS_EXCLUDED_DIRS = (".blindspot",)

# Allow-listed dotfiles (e.g. .env, .gitignore) may be searched when they sit
# outside hidden directories; all other hidden paths stay excluded.
ALLOWED_HIDDEN_FILENAMES = frozenset(
    name for name in SUPPORTED_FILENAMES if name.startswith(".")
)

# Filename escape set for regex dialects (Python re, PCRE/grep -P, ripgrep,
# ugrep, ag). Only true regex metacharacters are escaped; escaping spaces or
# hyphens produces "stray escape" warnings in grep -E and similar tools.
_REGEX_META_CHARS = set(r"\.^$*+?{}[]|()")


def _split_null_line(line: str) -> Optional[Tuple[str, int, str, str]]:
    """Parse ``path\\0linenum<sep>content`` produced by --null/-Z output."""
    if "\0" not in line:
        return None
    path_part, rest = line.split("\0", 1)
    match = re.match(r"^(\d+)([:-])(.*)$", rest)
    if not match:
        return None
    kind = "match" if match.group(2) == ":" else "context"
    return path_part, int(match.group(1)), match.group(3), kind


def _split_plain_line(line: str) -> Optional[Tuple[str, int, str, str]]:
    """Best-effort parser for plain ``path:line:content`` / ``path-line-content``.

    Backends that support --null/-Z emit an unambiguous NUL separator (see
    ``_split_null_line``). For plain output this enumerates every possible
    ``<sep><digits><sep>`` boundary and keeps the last candidate whose path
    contains no whitespace: greedy ``.*`` handles hyphenated paths like
    ``tests/test-2-foo.py-10-    x = 1`` and colon/digit sequences in content.
    """
    valid: List[Tuple[str, int, str, str]] = []
    for match in re.finditer(r"([:-])(\d+)\1", line):
        sep = match.group(1)
        path = line[: match.start()]
        if not path or any(ch.isspace() for ch in path):
            continue
        kind = "match" if sep == ":" else "context"
        valid.append((path, int(match.group(2)), line[match.end():], kind))
    return valid[-1] if valid else None


_LINE_BREAK_PATTERN = r"(?:\r\n|\n|\r)"


def literal_to_multiline_regex(pattern: str) -> str:
    """Turn a literal multiline pattern into a regex matching LF and CRLF.

    Line breaks in the pattern (``\\r\\n``, ``\\n`` or ``\\r``) become
    ``(?:\\r\\n|\\n|\\r)`` so an LF-written pattern also matches CRLF files.
    Every other character is escaped as a regex literal.
    """
    parts = re.split(r"\r\n|\n|\r", pattern)
    return _LINE_BREAK_PATTERN.join(escape_regex_literal(part) for part in parts)


def normalize_multiline_regex(pattern: str) -> str:
    """Rewrite multiline regex line breaks to match LF and CRLF files.

    Actual newline characters, bare ``\\n`` / ``\\r`` escapes and ``\\r?\\n``
    (outside character classes) are rewritten to ``(?:\\r\\n|\\n|\\r)``.
    Escaped backslashes (``\\\\n``) and class contents are left untouched.
    """
    result: List[str] = []
    i = 0
    in_class = False
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            nxt = pattern[i + 1]
            if not in_class and pattern[i + 1 : i + 4] == "r?\\":
                if i + 4 < n and pattern[i + 4] == "n":
                    result.append(_LINE_BREAK_PATTERN)
                    i += 5
                    continue
            if not in_class and nxt in ("n", "r"):
                result.append(_LINE_BREAK_PATTERN)
                i += 2
                continue
            result.append(ch + nxt)
            i += 2
            continue
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        if ch == "\r" and i + 1 < n and pattern[i + 1] == "\n":
            result.append(_LINE_BREAK_PATTERN)
            i += 2
            continue
        if ch in ("\n", "\r"):
            result.append(_LINE_BREAK_PATTERN)
            i += 1
            continue
        result.append(ch)
        i += 1
    return "".join(result)


def pattern_requires_multiline(pattern: str, regex: bool = False) -> bool:
    """Return True when a search pattern can match across line boundaries.

    Literal newlines always require multiline mode. In regex mode an
    unescaped ``\\n`` / ``\\r`` escape (e.g. ``def save\\(\\):\\n    return``)
    also does; ``\\\\n`` (escaped backslash + n) does not.
    """
    if "\n" in pattern or "\r" in pattern:
        return True
    if regex:
        return re.search(r'(?<!\\)(?:\\\\)*\\[nr]', pattern) is not None
    return False


def _decode_field(value: object) -> str:
    """Decode a ripgrep JSON ``{text: ...}`` / ``{bytes: base64}`` field."""
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        raw = value.get("bytes")
        if isinstance(raw, str):
            try:
                return base64.b64decode(raw).decode("utf-8", errors="replace")
            except Exception:
                return ""
    return ""


def parse_ripgrep_json_output(
    output: str,
    base_path: str,
    multiline: bool = False,
) -> Dict[str, List[Tuple[int, str, str]]]:
    """Parse ``rg --json`` output using absolute byte offsets.

    Used for multiline searches: a match spanning several lines is reported
    once at its starting line with the full matched text (newlines included),
    and context lines carry kind ``context``. For single-line patterns the
    offsets also split multiple submatches on one line into one row each.
    """
    results: Dict[str, List[Tuple[int, str, str]]] = {}
    normalized_base_path = os.path.normpath(base_path)

    for raw_line in output.splitlines():
        raw_line = raw_line.strip()
        if not raw_line or not raw_line.startswith("{"):
            continue
        try:
            event = json.loads(raw_line)
        except (ValueError, TypeError):
            continue
        event_type = event.get("type")
        if event_type not in ("match", "context"):
            continue
        data = event.get("data") or {}
        path_text = _decode_field(data.get("path"))
        if not path_text:
            continue
        lines_text = _decode_field(data.get("lines"))
        line_number = data.get("line_number")
        if not isinstance(line_number, int):
            continue

        if os.path.isabs(path_text):
            relative_path = os.path.relpath(path_text, normalized_base_path)
        else:
            relative_path = path_text
        relative_path = normalize_file_path(relative_path)
        while relative_path.startswith("./"):
            relative_path = relative_path[2:]

        if event_type == "context":
            content = lines_text[:-1] if lines_text.endswith("\n") else lines_text
            if content.endswith("\r"):
                content = content[:-1]
            results.setdefault(relative_path, []).append(
                (line_number, content, "context")
            )
            continue

        submatches = data.get("submatches") or []
        if multiline or len(submatches) != 1:
            for submatch in submatches:
                match_info = (submatch or {}).get("match") or {}
                matched = _decode_field(match_info)
                offset = submatch.get("start", 0)
                if not isinstance(offset, int):
                    offset = 0
                if multiline:
                    # Report LF newlines to match the line-based backends
                    # (Python universal-newline reads normalize CRLF).
                    content = matched.replace("\r\n", "\n")
                    prefix = lines_text.encode("utf-8")[: max(0, offset)].decode(
                        "utf-8", errors="replace"
                    )
                    match_line = line_number + prefix.count("\n")
                else:
                    content = lines_text[:-1] if lines_text.endswith("\n") else lines_text
                    match_line = line_number
                results.setdefault(relative_path, []).append(
                    (match_line, content, "match")
                )
            if not submatches:
                content = lines_text[:-1] if lines_text.endswith("\n") else lines_text
                results.setdefault(relative_path, []).append(
                    (line_number, content, "match")
                )
        else:
            content = lines_text[:-1] if lines_text.endswith("\n") else lines_text
            results.setdefault(relative_path, []).append(
                (line_number, content, "match")
            )

    return results


def parse_search_output(
    output: str,
    base_path: str
) -> Dict[str, List[Tuple[int, str, str]]]:
    """
    Parse the output of command-line search tools (grep, ag, rg, ugrep).

    Match lines (``path:linenum:content``) carry kind ``match``; context
    lines emitted by ``--context``/``-C``/``-A``/``-B``
    (``path-linenum-content``) carry kind ``context``. Keeping the two
    apart lets pagination count real hits and attach surrounding context
    to them instead of treating context lines as separate results.

    Backends that support it pass ``--null``/``-Z`` so the filename is
    terminated by a NUL byte (``path\\0linenum:content``), which makes
    hyphenated paths and colons in content unambiguous.

    Args:
        output: The raw output from the command-line tool.
        base_path: The base path of the project to make file paths relative.

    Returns:
        A dictionary where keys are file paths and values are lists of
        (line_number, line_content, kind) tuples.
    """
    results: Dict[str, List[Tuple[int, str, str]]] = {}
    normalized_base_path = os.path.normpath(base_path)

    for line in output.splitlines():
        if not line.strip():
            continue
        parsed = _split_null_line(line) or _split_plain_line(line)
        if not parsed:
            continue
        file_path_abs, line_number, content, kind = parsed

        if os.path.isabs(file_path_abs):
            relative_path = os.path.relpath(file_path_abs, normalized_base_path)
        else:
            relative_path = file_path_abs

        relative_path = normalize_file_path(relative_path)
        while relative_path.startswith("./"):
            relative_path = relative_path[2:]

        results.setdefault(relative_path, []).append(
            (line_number, content, kind)
        )

    return results


def escape_regex_literal(pattern: str) -> str:
    """Escape literal text for a regex across Python/PCRE/Rust/ERE dialects.

    Only true metacharacters are backslash-escaped. Spaces and hyphens are
    left untouched so GNU grep -E does not emit "stray \\" warnings for
    patterns like ``foo bar`` or ``foo-bar``.
    """
    return "".join(
        "\\" + ch if ch in _REGEX_META_CHARS else ch for ch in pattern
    )


def _is_word_char(ch: str) -> bool:
    return bool(ch) and (ch.isalnum() or ch == "_")


def create_word_boundary_pattern(pattern: str) -> str:
    """Create a boundary-aware literal regex pattern for fuzzy matching.

    Word boundaries (``\\b``) are only added on pattern edges that actually
    consist of a word character. For patterns such as ``@Component``,
    ``foo-bar``, ``C++`` or ``foo bar`` a boundary is emitted only where it
    can match (e.g. ``\\bC\\+\\+`` not ``\\bC\\+\\+\\b``), avoiding wrong
    matches and backend escaping warnings.

    This is NOT true fuzzy search, but matches the pattern at word boundaries
    and as a full word (for patterns of at least 3 characters).
    """
    if not pattern:
        return pattern

    escaped = escape_regex_literal(pattern)
    left_boundary = _is_word_char(pattern[0])
    right_boundary = _is_word_char(pattern[-1])

    left = "\\b" if left_boundary else ""
    right = "\\b" if right_boundary else ""

    if len(pattern) >= 3:
        alternatives: List[str] = []
        if left_boundary:
            alternatives.append(f"{left}{escaped}")
        if right_boundary:
            alternatives.append(f"{escaped}{right}")
        if not alternatives:
            alternatives.append(escaped)
        return "|".join(alternatives)

    # Short patterns require full word boundaries (where applicable) to avoid
    # matching every occurrence.
    return f"{left}{escaped}{right}"


def _normalize_pcre_for_python(pattern: str) -> str:
    """Translate common PCRE/Rust-regex constructs Python's re rejects.

    Used only for safety analysis so valid ripgrep/ugrep patterns such as
    ``\\p{L}+`` or ``(?<name>...)`` are not rejected merely because Python's
    engine cannot compile them. Structure (groups, quantifiers, alternations)
    is preserved for the nested-quantifier check.
    """
    normalized = pattern
    # \Q...\E literal quoting
    normalized = re.sub(
        r"\\Q(.*?)\\E",
        lambda m: escape_regex_literal(m.group(1)),
        normalized,
        flags=re.S,
    )
    normalized = normalized.replace("\\Q", "")
    # Unicode property classes: \p{L}, \p{Latin}, \pL
    normalized = re.sub(r"\\[pP](?:\{[^{}]*\}|[A-Za-z])", "a", normalized)
    # Named groups (?<name>...) and (?'name'...) -> (?P<name>...)
    normalized = re.sub(
        r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", normalized
    )
    normalized = re.sub(
        r"\(\?'([A-Za-z_][A-Za-z0-9_]*)'", r"(?P<\1>", normalized
    )
    # Named backreferences \k<name> and \k'name' -> (?P=name)
    normalized = re.sub(
        r"\\k<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P=\1)", normalized
    )
    normalized = re.sub(
        r"\\k'([A-Za-z_][A-Za-z0-9_]*)'", r"(?P=\1)", normalized
    )
    # \K reset match start: zero-width in PCRE; drop it.
    normalized = normalized.replace("\\K", "")
    # PCRE-only character classes: map to a single-char placeholder.
    for token in ("\\h", "\\H", "\\R", "\\X"):
        normalized = normalized.replace(token, "a")
    normalized = normalized.replace("\\z", "\\Z")
    return normalized


def _contains_repeat(items) -> bool:
    """Return True if *items* contains a quantifier able to repeat."""
    for op, av in items:
        if op in _REPEAT_OPS:
            min_c, max_c, sub = av
            if max_c == _MAX_REPEAT or max_c > 1:
                return True
            if _contains_repeat(sub):
                return True
        elif op == _sre_constants.SUBPATTERN:
            if _contains_repeat(av[-1]):
                return True
        elif op == _sre_constants.BRANCH:
            for alt in av[1]:
                if _contains_repeat(alt):
                    return True
        elif op in _ASSERT_OPS:
            if _contains_repeat(av[1]):
                return True
        elif _ATOMIC_GROUP is not None and op == _ATOMIC_GROUP:
            if _contains_repeat(av):
                return True
    return False


def _expand_items(items, limit: int = 64) -> List[List[Tuple]]:
    """Expand groups/alternations into concrete token sequences (bounded)."""
    results: List[List[Tuple]] = [[]]
    for op, av in items:
        if op == _sre_constants.SUBPATTERN:
            alternatives = _expand_items(av[-1], limit)
        elif op == _sre_constants.BRANCH:
            alternatives = []
            for alt in av[1]:
                alternatives.extend(_expand_items(alt, limit))
                if len(alternatives) >= limit:
                    break
            alternatives = alternatives[:limit]
        else:
            alternatives = [[(op, av)]]
        new_results: List[List[Tuple]] = []
        for prefix in results:
            for alt in alternatives:
                new_results.append(prefix + alt)
                if len(new_results) >= limit:
                    break
            if len(new_results) >= limit:
                break
        results = new_results
    return results


def _first_charset(seq: List[Tuple]) -> Tuple[Optional[set], bool, bool]:
    """Describe the first character an alternative can consume.

    Returns ``(char_set, wildcard, can_be_empty)``. ``wildcard`` means the
    first char cannot be narrowed (any char may match).
    """
    if not seq:
        return set(), False, True
    op, av = seq[0]
    if op == _sre_constants.LITERAL:
        return {av}, False, False
    if op == _sre_constants.RANGE:
        return set(range(av[0], av[1] + 1)), False, False
    if op == _sre_constants.IN:
        chars = set()
        for item_op, item_av in av:
            if item_op == _sre_constants.LITERAL:
                chars.add(item_av)
            elif item_op == _sre_constants.RANGE:
                chars.update(range(item_av[0], item_av[1] + 1))
            else:
                # CATEGORY (e.g. \d, \w), NEGATE, etc.
                return set(), True, False
        return chars, False, False
    if op in (_sre_constants.ANY, _sre_constants.NOT_LITERAL):
        return set(), True, False
    if op in _REPEAT_OPS:
        min_c, _max_c, sub = av
        chars, wildcard, _ = _first_charset(list(sub))
        return chars, wildcard, min_c == 0
    if op == _sre_constants.SUBPATTERN:
        return _first_charset(list(av[-1]))
    if op == _sre_constants.BRANCH:
        chars = set()
        wildcard = False
        empty = False
        for alt in av[1]:
            c, w, e = _first_charset(list(alt))
            chars.update(c)
            wildcard = wildcard or w
            empty = empty or e
        return chars, wildcard, empty
    if op in _ASSERT_OPS:
        # Zero-width assertion: the first consumed char comes after it.
        return _first_charset(seq[1:])
    # Unknown/backref: be conservative.
    return set(), True, False


def _alternatives_ambiguous(alts: List[List[Tuple]]) -> bool:
    """True when repeated alternatives can match the same prefix/overlap."""
    if len(alts) < 2:
        return False
    descriptors = [_first_charset(alt) for alt in alts]
    for i in range(len(descriptors)):
        chars_i, wild_i, empty_i = descriptors[i]
        if empty_i:
            return True
        for j in range(i + 1, len(descriptors)):
            chars_j, wild_j, empty_j = descriptors[j]
            if empty_j or wild_i or wild_j:
                return True
            if chars_i & chars_j:
                return True
    return False


def _items_unsafe(items) -> bool:
    """Recursively detect catastrophic nested quantifiers / ambiguous repeats."""
    for op, av in items:
        if op in _REPEAT_OPS:
            min_c, max_c, sub = av
            repeats = max_c == _MAX_REPEAT or max_c > 1
            if repeats:
                if _contains_repeat(sub):
                    return True
                alts = _expand_items(sub)
                if _alternatives_ambiguous(alts):
                    return True
            if _items_unsafe(sub):
                return True
        elif op == _sre_constants.SUBPATTERN:
            if _items_unsafe(av[-1]):
                return True
        elif op == _sre_constants.BRANCH:
            for alt in av[1]:
                if _items_unsafe(alt):
                    return True
        elif op in _ASSERT_OPS:
            if _items_unsafe(av[1]):
                return True
        elif _ATOMIC_GROUP is not None and op == _ATOMIC_GROUP:
            if _items_unsafe(av):
                return True
    return False


_DIALECT_MARKERS = (
    "\\p{",
    "\\P{",
    "\\K",
    "\\h",
    "\\H",
    "\\R",
    "\\X",
    "\\Q",
    "\\E",
    "\\k<",
    "\\k'",
    "(?<",
    "(?'",
    "(?|",
    "(?(",
    "[[:",
    "\\z",
    "\\g",
    "\\o{",
    "\\c",
)


def uses_backend_regex_syntax(pattern: str) -> bool:
    """True when the pattern uses regex syntax Python's ``re`` lacks.

    Such patterns are valid for ripgrep/ugrep/grep -P (for example
    ``\\p{L}+`` or lookbehind); validation allows them through and lets the
    selected backend report dialect errors.
    """
    if not pattern:
        return False
    if re.search(r"\(\?<=|\(\?<!", pattern):
        return True
    return any(marker in pattern for marker in _DIALECT_MARKERS)


def _balanced_and_raw_safe(pattern: str) -> bool:
    """Crude syntax/safety check for patterns Python's engine cannot parse."""
    depth = 0
    in_class = 0
    escaped = False
    stripped: List[str] = []
    for ch in pattern:
        if escaped:
            escaped = False
            stripped.append("x")
            continue
        if ch == "\\":
            escaped = True
            continue
        if in_class:
            stripped.append("x")
            if ch == "]":
                in_class -= 1
            continue
        if ch == "[":
            in_class += 1
            stripped.append("x")
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
        stripped.append(ch)
    if escaped or in_class or depth != 0:
        return False

    plain = "".join(stripped)
    # Nested quantifier next to a closing group: `(...+...)+`, `(...)*`, etc.
    nested = re.search(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d*,?\d*\})", plain)
    if nested:
        return False
    return True


def is_safe_regex_pattern(pattern: str) -> bool:
    """Return True when ``pattern`` is syntactically acceptable and non-ReDoS.

    Syntax is checked after normalizing PCRE/Rust-regex constructs Python's
    ``re`` does not understand (``\\p{L}``, ``(?<name>...)``, ``\\K`` ...), so
    valid ripgrep/ugrep patterns are allowed through and the backend reports
    any dialect-specific error. Obviously broken patterns (unterminated
    classes/groups, e.g. ``[invalid``) still return False.

    Safety uses the parsed regex AST to reject nested quantifiers such as
    ``(a+)+``, ``(.+)+`` and ambiguous repeated alternations like
    ``(a|aa)+$`` while allowing ordinary patterns like ``\\d+``,
    ``def \\w+``, ``foo|bar`` or ``(?:foo|bar)+``.
    """
    if not pattern:
        return False

    normalized = _normalize_pcre_for_python(pattern)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            re.compile(normalized)
            parsed = _sre_parse.parse(normalized)
        except (re.error, ValueError, TypeError, OverflowError):
            # Backend-specific syntax Python rejects: allow it through when
            # it is structurally plausible and has no obvious nested repeat.
            if uses_backend_regex_syntax(pattern):
                return _balanced_and_raw_safe(pattern)
            return False

        try:
            if _items_unsafe(parsed):
                return False
        except Exception:  # pragma: no cover - defensive: treat unknown as unsafe
            return False
    return True


def is_excluded_search_path(
    rel_path: str,
    exclude_dirs: Iterable[str] = (),
    exclude_file_patterns: Iterable[str] = (),
) -> bool:
    """Return True when a search result path should be dropped.

    Search-specific filter (intentionally NOT using FileFilter's extension
    allow-list, so text searches in ``pyproject.toml``, ``Makefile``,
    ``Dockerfile`` or ``requirements.txt`` still work):

    - Any hidden path component (dot-directory or dot-file) is excluded, which
      also covers ``.git``, ``.venv`` and ``.blindspot/output``.
    - Directory components and full paths are matched with fnmatch against
      configured exclude directory entries.
    - The file basename/full path is matched against ``exclude_file_patterns``
      (entries starting with ``!`` are treated as negated/ignored).
    """
    if not rel_path:
        return True
    normalized = normalize_file_path(str(rel_path).replace("\\", "/"))
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized:
        return True

    parts = [p for p in normalized.split("/") if p and p != "."]
    if not parts:
        return True

    # Hidden directories/files are skipped by default (e.g. .git, .blindspot).
    # Allow-listed dotfiles (.env, .gitignore, ...) pass only when no
    # directory component is hidden.
    if any(part.startswith(".") for part in parts[:-1]):
        return True
    basename = parts[-1]
    if basename.startswith(".") and basename not in ALLOWED_HIDDEN_FILENAMES:
        return True

    dir_parts = parts[:-1]
    for entry in exclude_dirs or ():
        if not isinstance(entry, str):
            continue
        pattern = entry.strip().replace("\\", "/").strip("/")
        while pattern.startswith("./"):
            pattern = pattern[2:]
        if not pattern:
            continue
        component_pattern = pattern[3:] if pattern.startswith("**/") else pattern
        for idx, part in enumerate(dir_parts):
            if fnmatch.fnmatchcase(part, pattern) or fnmatch.fnmatchcase(
                part, component_pattern
            ):
                return True
            prefix = "/".join(parts[: idx + 1])
            if fnmatch.fnmatchcase(prefix, pattern):
                return True
        if fnmatch.fnmatchcase(normalized, pattern):
            return True

    basename = parts[-1]
    for entry in exclude_file_patterns or ():
        if not isinstance(entry, str):
            continue
        pattern = entry.strip()
        if not pattern or pattern.startswith("!"):
            continue
        pattern = pattern.replace("\\", "/")
        if "/" in pattern:
            if fnmatch.fnmatchcase(normalized, pattern.lstrip("/")):
                return True
        elif fnmatch.fnmatchcase(basename, pattern):
            return True

    return False


def _match_path_parts(path_parts: List[str], pat_parts: List[str]) -> bool:
    if not pat_parts:
        return not path_parts
    head = pat_parts[0]
    if head == "**":
        if _match_path_parts(path_parts, pat_parts[1:]):
            return True
        return bool(path_parts) and _match_path_parts(path_parts[1:], pat_parts)
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], head) and _match_path_parts(
        path_parts[1:], pat_parts[1:]
    )


def path_matches_glob(rel_path: str, pattern: str) -> bool:
    """Match a project-relative path against a glob pattern.

    Patterns without ``/`` match the basename at any depth; patterns with
    ``/`` are anchored to the root and ``**`` matches zero or more segments.
    """
    if not pattern:
        return True
    normalized = str(rel_path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    pat = str(pattern).replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    if "/" not in pat:
        return fnmatch.fnmatchcase(normalized.rsplit("/", 1)[-1], pat)
    return _match_path_parts(normalized.split("/"), pat.split("/"))


class SearchStrategy(ABC):
    """
    Abstract base class for a search strategy.
    
    Each strategy is responsible for searching code using a specific tool or method.
    """

    # Capability flags reported by SearchService.get_search_capabilities().
    supports_regex: bool = True
    supports_fuzzy: bool = True
    supports_case_sensitivity: bool = True
    supports_context_lines: bool = True
    supports_file_patterns: bool = True

    def configure_excludes(self, file_filter: Optional['FileFilter']) -> None:
        """Configure shared exclusion settings for the strategy."""
        self.file_filter = file_filter
        if file_filter:
            self.exclude_dirs = sorted(set(file_filter.exclude_dirs))
            self.exclude_file_patterns = sorted(set(file_filter.exclude_files))
        else:
            self.exclude_dirs = []
            self.exclude_file_patterns = []

    @property
    @abstractmethod
    def name(self) -> str:
        """The name of the search tool (e.g., 'ugrep', 'ripgrep')."""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """
        Check if the search tool for this strategy is available on the system.
        
        Returns:
            True if the tool is available, False otherwise.
        """
        pass

    @abstractmethod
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
        Execute a search using the specific strategy.

        Args:
            pattern: The search pattern.
            base_path: The root directory to search in.
            case_sensitive: Whether the search is case-sensitive.
            context_lines: Number of context lines to show around each match.
            file_pattern: Glob pattern to filter files (e.g., "*.py").
            fuzzy: Whether to enable fuzzy/partial matching.
            regex: Whether to enable regex pattern matching.

        Returns:
            A dictionary mapping filenames to lists of (line_number, line_content) tuples.
        """
        pass
