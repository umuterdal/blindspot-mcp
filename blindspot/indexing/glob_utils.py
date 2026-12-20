"""Shared glob matching for shallow and SQLite index ``find_files``.

Semantics
---------
Paths are matched as POSIX-style paths relative to the project root.

* Patterns **without** ``/`` match the basename at any depth, so
  ``*.py`` finds both ``main.py`` and ``src/app/main.py``. This is the
  behaviour agents expect from ``find_files``.
* Patterns **with** ``/`` are anchored to the project root. A ``**``
  segment matches zero or more directories, so ``**/*.py`` matches both
  root-level and nested files, and ``src/**/*.py`` matches
  ``src/a.py`` and ``src/pkg/a.py``. A single ``*`` never crosses ``/``,
  matching standard glob behaviour (``src/*.py`` is one level deep).
* A leading ``./`` is stripped.
* ``?`` matches one non-``/`` character, ``*`` any run of non-``/``
  characters, ``[abc]`` / ``[!abc]`` / ``[a-z]`` character classes, and
  ``{a,b}`` alternation (non-nested).
* Exact (case-sensitive) matches are preferred; when none match, a
  case-insensitive pass runs as a fallback.
"""

from __future__ import annotations

import re
from typing import List, Optional, Pattern


def normalize_pattern(pattern: Optional[str]) -> str:
    """Normalize separators and strip a leading ``./``."""
    if not isinstance(pattern, str):
        return "*"
    norm = pattern.strip() or "*"
    norm = norm.replace("\\\\", "/").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = re.sub(r"/{2,}", "/", norm)
    # Collapse consecutive ``**`` segments.
    parts = norm.split("/")
    collapsed: List[str] = []
    for part in parts:
        if part == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(part)
    return "/".join(collapsed)


def _translate_char_class(segment: str, i: int) -> tuple[str, int]:
    """Translate a ``[...]`` class starting at ``segment[i] == '['``.

    Returns ``(regex_piece, next_index)``. An unterminated class is
    treated as a literal ``[``.
    """
    j = i + 1
    if j < len(segment) and segment[j] in "!^":
        j += 1
    # A ']' immediately after '[' or '[!' is a literal member in globs.
    if j < len(segment) and segment[j] == "]":
        j += 1
    while j < len(segment) and segment[j] != "]":
        j += 1
    if j >= len(segment):
        return re.escape("["), i + 1
    body = segment[i + 1:j]
    if body.startswith("!"):
        body = "^" + body[1:]
    elif body.startswith("^"):
        body = "\\" + body
    # Escape backslashes that could break the class; keep ranges intact.
    body = body.replace("\\", "\\\\")
    return "[" + body + "]", j + 1


def _translate_segment(segment: str) -> str:
    out: List[str] = []
    i = 0
    n = len(segment)
    while i < n:
        c = segment[i]
        if c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            piece, i = _translate_char_class(segment, i)
            out.append(piece)
        elif c == "{":
            close = segment.find("}", i + 1)
            if close == -1:
                out.append(re.escape(c))
                i += 1
            else:
                options = segment[i + 1:close].split(",")
                alt = "|".join(_translate_segment(opt) for opt in options)
                out.append("(?:" + alt + ")")
                i = close + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def _translate_path(parts: List[str]) -> str:
    rx: List[str] = []
    need_slash = False
    last = len(parts) - 1
    for idx, seg in enumerate(parts):
        if seg == "**":
            if len(parts) == 1:
                rx.append(".*")
                need_slash = False
                continue
            if idx == last:
                # Trailing ``**``: matches the directory itself and any
                # descendant path.
                rx.append("(?:/.*)?")
                need_slash = False
                continue
            # Leading or interior ``**``: zero or more complete segments,
            # each consuming its trailing slash.
            if need_slash:
                rx.append("/")
            rx.append("(?:[^/]+/)*")
            need_slash = False
            continue
        if need_slash:
            rx.append("/")
        rx.append(_translate_segment(seg))
        need_slash = True
    return "".join(rx)


def compile_glob(pattern: str, ignore_case: bool = False) -> Pattern[str]:
    """Compile a glob pattern to a regex matched against relative POSIX paths."""
    norm = normalize_pattern(pattern)
    if norm in ("*", "**"):
        body = ".*"
    elif "/" not in norm:
        # Basename match at any depth (root-level files included).
        body = "(?:.*/)?" + _translate_segment(norm)
    else:
        body = _translate_path(norm.split("/"))
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile("^" + body + "$", flags)


def match_paths(files: List[str], pattern: str) -> List[str]:
    """Return ``files`` matching ``pattern``, preserving input order."""
    norm = normalize_pattern(pattern)
    if norm in ("*", "**"):
        return list(files)
    exact = compile_glob(norm)
    hits = [f for f in files if exact.match(f) is not None]
    if hits:
        return hits
    ci = compile_glob(norm, ignore_case=True)
    return [f for f in files if ci.match(f) is not None]
