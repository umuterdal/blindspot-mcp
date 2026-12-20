"""Focused file-region extraction for safe edits."""

from __future__ import annotations

import os
from typing import Any, Dict

from .base_service import BaseService
from ..indexing import get_index_manager


class FileEditService(BaseService):
    """Return small, targeted regions instead of full-file dumps."""

    def _resolve_path(self, file_path: str) -> str:
        base = self.base_path
        if not base:
            manager = get_index_manager()
            base = manager.project_path if manager else None
        if not base:
            raise ValueError("Project path not set. Call set_project_path first.")
        if not isinstance(file_path, str):
            raise ValueError(
                f"file_path must be a string (got {type(file_path).__name__})."
            )
        if not file_path.strip():
            raise ValueError("file_path cannot be empty.")

        # Normalize backslash separators, duplicate slashes, "./" and
        # in-project dot segments the same way the code-intelligence index
        # lookup does, so "app\\m.py" / "app//m.py" / "app/../app/m.py" all
        # resolve to the same file.
        normalized = file_path.strip().replace("\\", "/")
        while "//" in normalized:
            normalized = normalized.replace("//", "/")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if not os.path.isabs(normalized):
            collapsed = os.path.normpath(normalized)
            if collapsed and collapsed != ".":
                normalized = collapsed
        full_path = os.path.normpath(os.path.join(base, normalized))
        real_path = os.path.realpath(full_path)
        real_base = os.path.realpath(base)
        try:
            common = os.path.commonpath([real_path, real_base])
        except ValueError as exc:
            raise ValueError(f"Path traversal blocked: {file_path}") from exc
        if common != real_base:
            raise ValueError(f"Path traversal blocked: {file_path}")
        return full_path

    def _read_file(self, full_path: str) -> str:
        with open(full_path, "rb") as handle:
            raw = handle.read()
        if b"\x00" in raw:
            raise ValueError(f"Binary file is not supported: {full_path}")
        # utf-8-sig first: utf-8 alone would leave a BOM (\ufeff) in line 1,
        # shifting the first line's content and breaking exact matches.
        for encoding in ("utf-8-sig", "latin-1"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ValueError(f"Could not decode file: {full_path}")

    @staticmethod
    def _summary_has_symbol(summary: Dict[str, Any], symbol: str, owner: str = None) -> bool:
        """Return True when the summary contains a matching exact/owner/suffix symbol."""
        from .code_intelligence_service import _owner_candidates

        if not isinstance(summary, dict) or not symbol:
            return False
        qualified = [
            f"{candidate}.{symbol}" for candidate in _owner_candidates(owner)
        ] if owner else []
        for pool_key in ("functions", "methods", "classes"):
            for item in summary.get(pool_key, []) or []:
                name = item.get("name", "")
                if not name:
                    continue
                if qualified:
                    if any(name == q or name.endswith(f".{q}") for q in qualified):
                        return True
                elif name == symbol or name.endswith(f".{symbol}"):
                    return True
        return False

    def _find_symbol_info(self, file_path: str, symbol: str, owner: str = None) -> Dict[str, Any]:
        from .code_intelligence_service import CodeIntelligenceService

        normalized_path = CodeIntelligenceService(self.ctx)._relative_index_path(file_path)
        summary = get_index_manager().get_file_summary(normalized_path)
        live_parsed = False
        if not summary:
            # No deep index yet: parse the single file live so agents can
            # locate a symbol before the first full index build.
            live = CodeIntelligenceService(self.ctx)._live_file_summary(normalized_path)
            if live.get("status") == "live_parse":
                summary = live
                live_parsed = True
            else:
                if live.get("parse_failed"):
                    return {
                        "status": "error",
                        "message": (
                            f"{live.get('message', 'Live parse failed')}. "
                            "Use get_edit_region(file_path, start_line=..., end_line=...) "
                            "to inspect the lines directly."
                        ),
                        "parse_error": True,
                    }
                return {
                    "status": "error",
                    "message": live.get("message", "File not in index. Run build_deep_index first."),
                }

        if owner and symbol.startswith(f"{owner}."):
            # Qualified input (``User.save``) together with owner=User.
            symbol = symbol[len(owner) + 1:]
        if not live_parsed and not self._summary_has_symbol(summary, symbol, owner):
            # The deep index may lag behind an edited file: a symbol added
            # after the last build is missing from the indexed summary.
            live = CodeIntelligenceService(self.ctx)._live_file_summary(normalized_path)
            if live.get("status") == "live_parse" and self._summary_has_symbol(live, symbol, owner):
                summary = live
        exact_matches = []
        suffix_matches = []
        for pool_key in ("functions", "methods", "classes"):
            for item in summary.get(pool_key, []):
                name = item.get("name", "")
                if name == symbol:
                    exact_matches.append(item)
                elif name.endswith(f".{symbol}"):
                    suffix_matches.append(item)

        matches = exact_matches or suffix_matches
        if owner:
            # Gather every candidate (bare exact + owner-qualified methods)
            # before filtering: a top-level function named `run` must not
            # shadow `Helper.run` when owner='Helper' is supplied.
            from .code_intelligence_service import _owner_candidates

            all_matches: list = []
            for item in exact_matches + suffix_matches:
                if item not in all_matches:
                    all_matches.append(item)
            owner_qualified = [
                f"{candidate}.{symbol}" for candidate in _owner_candidates(owner)
            ]
            owner_matches = [
                item for item in all_matches
                if any(
                    item.get("name", "") == q
                    or item.get("name", "").endswith(f".{q}")
                    for q in owner_qualified
                )
            ]
            if owner_matches:
                matches = owner_matches
            elif all_matches:
                return {
                    "status": "error",
                    "message": f"Symbol '{symbol}' exists in {file_path} but not under owner '{owner}'.",
                    "available_symbols": [item.get("name") for item in all_matches],
                }

        if len(matches) > 1:
            # Ambiguous: identically named methods on several classes. Return
            # the candidates so the caller can pass ``owner`` instead of
            # silently editing the wrong class.
            names = [item.get("name") for item in matches]
            return {
                "status": "error",
                "message": (
                    f"Symbol '{symbol}' is ambiguous in {file_path}: matches {names}. "
                    "Pass owner='<ClassName>' to pick one."
                ),
                "ambiguous_matches": names,
            }

        if matches:
            item = matches[0]
            start = item.get("line")
            end = item.get("end_line")
            if start is None:
                return {
                    "status": "error",
                    "message": f"Symbol '{symbol}' found but line info missing",
                }
            canonical = item.get("name")
            from .code_intelligence_service import CodeIntelligenceService

            ci = CodeIntelligenceService(self.ctx)
            if ci._live_symbol_removed(normalized_path, str(canonical or "")):
                return {
                    "status": "error",
                    "message": (
                        f"Symbol '{canonical or symbol}' no longer exists in {file_path} "
                        "according to a live parse; the deep index is stale. "
                        "Run refresh_index or build_deep_index, then retry."
                    ),
                    "index_stale": True,
                }
            # Indexed lines drift after edits; let a live parse correct them.
            corrected = None
            try:
                corrected = ci._live_line_correction(
                    normalized_path, {"line": start, "end_line": end, "name": canonical},
                )
            except Exception:
                corrected = None
            if corrected and corrected.get("line") is not None:
                corrected_end = corrected.get("end_line")
                result = {
                    "status": "ok",
                    "start_line": corrected["line"],
                    "end_line": corrected_end if corrected_end is not None else corrected["line"],
                    "name": canonical,
                    "line_corrected_from_live_parse": True,
                }
                return result
            return {
                "status": "ok",
                "start_line": start,
                "end_line": end if end is not None else start,
                "name": canonical,
            }

        result = {
            "status": "error",
            "message": f"Symbol '{symbol}' not found in {file_path}",
            "available_symbols": [
                item.get("name")
                for pool_key in ("functions", "methods", "classes")
                for item in summary.get(pool_key, [])
            ],
        }
        from .code_intelligence_service import DOCUMENT_ONLY_LANGUAGES

        language = str(summary.get("language") or "").lower()
        if language in DOCUMENT_ONLY_LANGUAGES:
            result["message"] = (
                f"No code symbols are indexed for {language} files "
                f"(symbol '{symbol}' not found); use start_line/end_line "
                "or search_code() to locate the lines."
            )
            result["language"] = language
            result["symbol_lookup_unavailable"] = True
        from .code_intelligence_service import find_symbol_elsewhere

        elsewhere = find_symbol_elsewhere(
            get_index_manager(), normalized_path, symbol, owner
        )
        if elsewhere:
            result["found_elsewhere"] = elsewhere
        return result

    def get_edit_region(
        self,
        file_path: str,
        symbol: str = None,
        start_line: int = None,
        end_line: int = None,
        context_lines: int = 5,
        owner: str = None,
    ) -> Dict[str, Any]:
        """Return a numbered region around a symbol or line range."""
        if isinstance(file_path, str):
            file_path = file_path.strip()
        if isinstance(symbol, str):
            from .code_intelligence_service import _normalize_symbol_input

            original = symbol
            cleaned = _normalize_symbol_input(symbol)
            if isinstance(cleaned, str):
                cleaned = cleaned.strip().strip(".")
                if original.strip() and not cleaned:
                    return {
                        "status": "error",
                        "message": "symbol cannot be empty or only punctuation; pass a symbol name or start_line/end_line.",
                    }
            symbol = cleaned or None
        if isinstance(owner, str):
            from .code_intelligence_service import _normalize_owner_input

            owner = _normalize_owner_input(owner)
        elif owner is not None:
            return {
                "status": "error",
                "message": f"owner must be a string (got {type(owner).__name__}).",
            }
        if symbol is not None and not isinstance(symbol, str):
            return {
                "status": "error",
                "message": f"symbol must be a string (got {type(symbol).__name__}).",
            }
        try:
            full_path = self._resolve_path(file_path)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}

        if not os.path.exists(full_path):
            return {"status": "error", "message": f"File not found: {file_path}"}
        if os.path.isdir(full_path):
            return {
                "status": "error",
                "message": (
                    f"'{file_path}' is a directory; get_edit_region expects a file path. "
                    "Use find_files(pattern) to locate a file, then pass it as file_path."
                ),
            }

        try:
            content = self._read_file(full_path)
        except (ValueError, OSError) as exc:
            return {"status": "error", "message": str(exc)}

        lines = content.split("\n")
        if lines and lines[-1] == "":
            # Trailing newline does not add a line.
            lines.pop()
        lines = [ln[:-1] if ln.endswith("\r") else ln for ln in lines]
        total_lines = len(lines)

        warnings: list[str] = []
        clamped_end = False

        if symbol:
            symbol_info = self._find_symbol_info(file_path, symbol, owner=owner)
            if symbol_info.get("status") != "ok":
                return symbol_info
            target_start = symbol_info["start_line"]
            target_end = symbol_info["end_line"]
            if target_end <= target_start:
                # Only indices that lack an end_line (or report an empty
                # span) need the heuristic. A genuine one-line symbol
                # (``def f(): return 1``) must stay within its own line.
                if symbol_info.get("end_line") is None:
                    target_end = max(target_start, self._estimate_block_end(lines, target_start))
                else:
                    target_end = target_start
            if start_line is not None or end_line is not None:
                warnings.append(
                    "symbol was supplied; start_line/end_line were ignored."
                )
            canonical_name = symbol_info.get("name")
        elif start_line is not None and end_line is not None:
            if isinstance(start_line, bool) or isinstance(end_line, bool):
                return {
                    "status": "error",
                    "message": "start_line and end_line must be integers (booleans are not accepted).",
                }
            try:
                start_line = int(start_line)
                end_line = int(end_line)
            except (TypeError, ValueError):
                return {
                    "status": "error",
                    "message": "start_line and end_line must be integers.",
                }
            if start_line > end_line:
                return {
                    "status": "error",
                    "message": (
                        f"Invalid line range: start_line ({start_line}) is greater "
                        f"than end_line ({end_line})."
                    ),
                }
            if start_line < 1 or end_line < 1:
                return {
                    "status": "error",
                    "message": f"Line numbers must be >= 1 (got {start_line}-{end_line}).",
                }
            if start_line > total_lines:
                return {
                    "status": "error",
                    "message": (
                        f"start_line ({start_line}) is beyond the end of the file "
                        f"({total_lines} lines)."
                    ),
                }
            target_start = start_line
            if end_line > total_lines:
                clamped_end = True
                warnings.append(
                    f"end_line ({end_line}) was beyond the file ({total_lines} lines) and was clamped."
                )
            target_end = min(total_lines, end_line)
        else:
            return {
                "status": "error",
                "message": "Provide 'symbol' or both 'start_line' and 'end_line'",
            }

        if isinstance(context_lines, bool):
            return {"status": "error", "message": "context_lines must be an integer."}
        try:
            context_lines = int(context_lines or 0)
        except (TypeError, ValueError):
            return {"status": "error", "message": "context_lines must be an integer."}
        if context_lines < 0:
            warnings.append(f"Negative context_lines ({context_lines}) treated as 0.")
            context_lines = 0
        MAX_CONTEXT_LINES = 200
        if context_lines > MAX_CONTEXT_LINES:
            warnings.append(
                f"context_lines capped at {MAX_CONTEXT_LINES} (requested {context_lines})."
            )
            context_lines = MAX_CONTEXT_LINES
        region_start = max(1, target_start - context_lines)
        region_end = min(total_lines, target_end + context_lines)
        region_lines = [f"{index + 1:4d} | {lines[index]}" for index in range(region_start - 1, region_end)]

        result: Dict[str, Any] = {
            "status": "success",
            "file_path": file_path,
            "total_lines": total_lines,
            "region_start": region_start,
            "region_end": region_end,
            "target_start": target_start,
            "target_end": target_end,
            "content": "\n".join(region_lines),
        }
        if symbol:
            result["canonical_name"] = canonical_name
            if symbol_info.get("line_corrected_from_live_parse"):
                result["line_corrected_from_live_parse"] = True
        if clamped_end:
            result["clamped_end"] = True
        if warnings:
            result["warnings"] = warnings
        return result

    @staticmethod
    def _estimate_block_end(lines: list, start_line: int) -> int:
        """Estimate a symbol's end line when the index lacks ``end_line``.

        Walks forward from ``start_line`` (1-based). For brace-delimited
        bodies, stops at the matching close brace; for Python-style
        indented bodies, stops when indentation returns to the declaration
        level. Falls back to the declaration line.
        """
        if start_line < 1 or start_line > len(lines):
            return start_line
        start_idx = start_line - 1
        # Skip leading decorator / attribute lines (``@dec``, ``[Attr]``) so
        # the declaration keyword determines indentation and brace counting;
        # braces inside decorator arguments must not count as a body.
        decl_idx = start_idx
        while decl_idx < len(lines):
            stripped = lines[decl_idx].lstrip()
            if stripped.startswith("@") or (
                stripped.startswith("[") and decl_idx < len(lines) - 1
            ):
                decl_idx += 1
                continue
            break
        if decl_idx >= len(lines):
            return start_line
        decl_text = lines[decl_idx]
        indent = len(decl_text) - len(decl_text.lstrip(" \t"))
        is_python = decl_text.lstrip().startswith(
            ("def ", "async def ", "class ")
        )
        if is_python:
            # Multi-line signatures (and column-0 continuation lines) are
            # part of the header until paren/bracket depth returns to zero;
            # the header always ends at a ``:`` (optionally followed by an
            # inline one-line body, e.g. ``def f(): return 1``).
            paren_depth = 0
            header_end_idx = decl_idx
            for idx in range(decl_idx, len(lines)):
                code = lines[idx].split("#", 1)[0]
                paren_depth += (
                    code.count("(") - code.count(")")
                    + code.count("[") - code.count("]")
                    + code.count("{") - code.count("}")
                )
                header_end_idx = idx
                if paren_depth > 0:
                    continue
                if code.rstrip().endswith("\\"):
                    continue
                if ":" not in code and idx == decl_idx:
                    # Decorated or malformed header without a colon on the
                    # declaration line: keep scanning continuation lines.
                    continue
                break
            last_content = header_end_idx + 1
            for idx in range(header_end_idx + 1, len(lines)):
                raw = lines[idx]
                text = raw.split("#", 1)[0]
                if not text.strip():
                    continue
                cur_indent = len(raw) - len(raw.lstrip(" \t"))
                if cur_indent <= indent and not text.strip().startswith(
                    ("else", "elif", "except", "finally")
                ):
                    # Return the last non-blank body line, not the dedented
                    # line index (which would include trailing blank lines).
                    return last_content
                last_content = idx + 1
            return last_content
        depth = 0
        seen_open = False
        last_content = decl_idx + 1
        for idx in range(decl_idx, len(lines)):
            raw = lines[idx]
            text = raw.split("#", 1)[0]
            opens = text.count("{")
            closes = text.count("}")
            if opens:
                seen_open = True
            depth += opens - closes
            if text.strip():
                last_content = idx + 1
            if seen_open and depth <= 0:
                return idx + 1 if text.strip() else last_content
            if (
                not seen_open
                and idx > decl_idx
                and text.strip()
                and text.rstrip().endswith(";")
            ):
                return idx + 1
        return last_content
