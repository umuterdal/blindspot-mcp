"""
SQLite-backed index builder leveraging existing strategy pipeline.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeoutError
from typing import Dict, Iterable, List, Optional, Tuple


# Reject short_name values that are clearly code fragments rather than
# identifiers. Strategies that fail to extract a clean name sometimes
# emit truncated source like ``"s() {\n            "``; those poison
# BM25 alternatives and suffix-based call resolution.
#
# FP guard: allow alphanumerics, underscores, dots (``Class.method``),
# dollar (PHP/JS), hyphen, and Unicode letters. Reject anything that
# contains whitespace, brackets, quotes, or newlines.
# FN guard: also reject empty/overly long names (>128 chars) which are
# invariably source spans, not identifiers.
_SHORT_NAME_BAD_CHARS = re.compile(r"[\s\(\)\{\}\[\]\"';,`]")
_SHORT_NAME_MAX_LEN = 128


def _is_clean_short_name(name: Optional[str]) -> bool:
    if not name:
        return False
    if len(name) > _SHORT_NAME_MAX_LEN:
        return False
    return _SHORT_NAME_BAD_CHARS.search(name) is None

from .json_index_builder import JSONIndexBuilder
from .sqlite_store import SQLiteIndexStore
from .models import FileInfo, SymbolInfo
from .cochange import collect_cochanges, write_cochanges
from .search_index import build_search_index
from .embedding_index import build_embedding_index, embeddings_enabled

logger = logging.getLogger(__name__)


# Languages that can legitimately call into each other. Everything else
# only links within the same language so identically named symbols in
# different stacks never create bogus `refs` edges.
_LANGUAGE_FAMILIES: Tuple[frozenset, ...] = (
    frozenset({"javascript", "typescript", "vue", "svelte"}),
    frozenset({"php", "blade"}),
    frozenset({"c", "cpp", "h", "hpp", "objective-c"}),
)

# Languages where identical bare names in different files are independent
# symbols (module namespaces) rather than declaration/definition pairs.
_DISTINCT_MODULE_LANGUAGES = frozenset({
    "javascript", "typescript", "vue", "svelte", "rust", "kotlin", "php",
    "go", "ruby", "java", "csharp", "python", "haskell", "scala", "swift",
    "lua", "shell",
})


def _languages_can_link(caller_language: Optional[str], callee_language: Optional[str]) -> bool:
    """Return True when a call edge across these two languages is plausible."""
    if not caller_language or not callee_language:
        return True
    if caller_language == callee_language:
        return True
    pair = {caller_language, callee_language}
    return any(pair.issubset(family) for family in _LANGUAGE_FAMILIES)


_PRIMITIVE_RETURN_TYPES = frozenset({
    "void", "int", "long", "short", "char", "bool", "boolean", "byte",
    "double", "float", "decimal", "string", "object", "dynamic", "var",
    "auto", "unsigned", "signed", "error", "interface", "struct", "func",
    "map", "chan", "any", "uint", "ulong", "ushort", "sbyte", "rune",
    "int8", "int16", "int32", "int64", "uint8", "uint16", "uint32", "uint64",
    "float32", "float64", "complex64", "complex128", "static", "inline",
    "const", "virtual", "extern", "public", "private", "protected",
    "internal", "override", "sealed", "abstract", "async", "unsafe",
    "partial", "new", "readonly",
})


def _signature_return_type(language: Optional[str], signature: Optional[str]) -> Optional[str]:
    """Extract the declared return type from a stored symbol signature.

    Used to resolve chained calls (``var m = _f.Make(); m.Charge()``) when
    the callee lives in another file: the callee's stored signature carries
    the return type even though the strategy could not see it locally.
    """
    if not signature:
        return None
    text = signature.strip()
    if not text:
        return None
    if language == "go":
        # Interface method signatures omit the leading ``func`` keyword:
        # ``Find(id int) *Wallet`` vs ``func (r Repo) Find() *Wallet``.
        match = re.match(
            r"(?:func\s+)?(?:\([^)]*\)\s*)?[A-Za-z_]\w*\s*(?:\[[^\]]*\])?\s*\([^)]*\)"
            r"\s*(?:\([^)]*\)\s*)?\*?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)",
            text,
        )
        if match:
            ret = match.group(1)
            if ret not in _PRIMITIVE_RETURN_TYPES and ret[:1].isupper():
                return ret
        return None
    if language in ("cpp", "c", "h", "hpp", "cc", "cxx", "hh", "hxx"):
        head = text.split("{", 1)[0].split(";", 1)[0]
        match = re.match(
            r"^(?:inline\s+|static\s+|virtual\s+|explicit\s+|constexpr\s+)*"
            r"((?:const\s+)?[A-Za-z_][\w:]*(?:\s*<[^>]*>)?)\s*\*?\s+"
            r"[A-Za-z_]\w*\s*\(",
            head,
        )
        if match:
            ret = match.group(1).replace("const", "").strip().rstrip("*").strip()
            if "<" in ret:
                # Smart-pointer returns (`std::unique_ptr<Wallet>`) yield the
                # pointee type; other templates drop their args.
                base = ret.split("<", 1)[0].strip().rsplit("::", 1)[-1].strip()
                inner = ret.split("<", 1)[1].rsplit(">", 1)[0].strip()
                if base in ("unique_ptr", "shared_ptr", "weak_ptr") and inner:
                    if "<" not in inner and "," not in inner:
                        ret = inner
                    else:
                        ret = base
                else:
                    ret = base
            ret = ret.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
            if ret and ret not in _PRIMITIVE_RETURN_TYPES:
                return ret
        return None
    if language in ("typescript", "javascript", "vue", "svelte"):
        # Stored TS signatures: ``function make(): Wallet {``,
        # ``const mk = (): Wallet =>``, ``make(): Wallet {``.
        match = re.search(
            r":\s*([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*(?:\{|=>|$)",
            text.split("{", 1)[0] if "=>" not in text else text.split("=>", 1)[0],
        )
        if match:
            ret = match.group(1)
            if ret not in _PRIMITIVE_RETURN_TYPES and ret not in (
                "void", "never", "unknown", "number", "string", "boolean",
                "any", "object", "bigint", "symbol", "undefined", "null",
            ):
                return ret
        return None
    if language == "swift":
        # Stored Swift signatures: ``func make() -> Wallet {``,
        # ``static func make() throws -> Wallet {``.
        head = text.split("{", 1)[0]
        match = re.search(r"->\s*([A-Za-z_]\w*)", head)
        if match:
            ret = match.group(1)
            if ret not in _PRIMITIVE_RETURN_TYPES and ret not in (
                "Void", "Never", "Any", "AnyObject", "Optional", "Int",
                "String", "Bool", "Double", "Float",
            ):
                return ret
        return None
    if language == "ruby":
        # Stored Ruby signatures rarely carry return types; `def self.make`
        # has none. Chains through Ruby factories resolve from the method
        # body's last expression only when the symbol is in-file, so a
        # cross-file factory chain stays unresolved (no guessing).
        return None
    if language == "php":
        # Stored PHP signatures: ``public static function make(): Wallet``,
        # ``public function init(): self``.
        head = text.split("{", 1)[0].split(";", 1)[0]
        match = re.search(r"\)\s*:\s*\??\s*([A-Za-z_]\w*)", head)
        if match:
            ret = match.group(1)
            if ret not in _PRIMITIVE_RETURN_TYPES and ret not in (
                "void", "mixed", "never", "null", "false", "true", "int",
                "string", "bool", "float", "array", "object", "callable",
                "iterable", "self", "static",
            ):
                return ret
        return None
    if language == "kotlin":
        # Stored Kotlin signatures: ``fun make(): Wallet {``,
        # ``fun Wallet.ext(): Wallet {``.
        head = text.split("{", 1)[0].split("=", 1)[0]
        match = re.search(r"\)\s*:\s*([A-Za-z_]\w*)", head)
        if match:
            ret = match.group(1)
            if ret not in _PRIMITIVE_RETURN_TYPES and ret not in (
                "Unit", "Any", "Nothing", "Int", "String", "Boolean",
                "Double", "Float", "Long", "Char",
            ):
                return ret
        return None
    if language in ("csharp", "java"):
        head = text.split("{", 1)[0].split("=>", 1)[0]
        if "(" in head:
            head = head.split("(", 1)[0]
        tokens = [
            tok for tok in head.replace("?", "").split()
            if tok not in _PRIMITIVE_RETURN_TYPES or tok[:1].isupper()
        ]
        # Keep only non-modifier tokens; the last two are ``ReturnType Name``.
        if len(tokens) >= 2:
            ret = tokens[-2]
            generic = re.search(r"<([A-Za-z_][\w.]*)>", ret)
            if generic:
                ret = generic.group(1)
            ret = ret.rsplit(".", 1)[-1].rstrip("[]")
            if ret and ret not in _PRIMITIVE_RETURN_TYPES:
                return ret
        return None
    return None


class SQLiteIndexBuilder(JSONIndexBuilder):
    """
    Build the deep index directly into SQLite storage.

    Inherits scanning/strategy utilities from JSONIndexBuilder but writes rows
    to the provided SQLiteIndexStore instead of assembling large dictionaries.
    """

    def __init__(
        self,
        project_path: str,
        store: SQLiteIndexStore,
        additional_excludes: Optional[List[str]] = None,
    ):
        super().__init__(project_path, additional_excludes)
        self.store = store

    def build_index(
        self,
        parallel: bool = True,
        max_workers: Optional[int] = None,
    ) -> Dict[str, int]:
        """
        Build the SQLite index and return lightweight statistics.

        Args:
            parallel: Whether to parse files in parallel.
            max_workers: Optional override for worker count.

        Returns:
            Dictionary with totals for files, symbols, and languages.
        """
        logger.info("Building SQLite index (parallel=%s)...", parallel)
        start_time = time.time()

        files_to_process = self._get_supported_files()
        total_files = len(files_to_process)
        if total_files == 0:
            logger.warning("No files to process")
            with self.store.connect(for_build=True) as conn:
                self._reset_database(conn)
                self._persist_metadata(conn, 0, 0, [], 0, 0, {})
            return {
                "files": 0,
                "symbols": 0,
                "languages": 0,
            }

        specialized_extensions = set(self.strategy_factory.get_specialized_extensions())
        # Files whose parse failed (syntax errors, decode issues) are still
        # real source files: record their relative path + mtime so the
        # freshness check does not keep reporting them as "newly added".
        failed_files: Dict[str, Optional[float]] = {}

        def _record_failed(path: str) -> None:
            try:
                rel = os.path.relpath(path, self.project_path).replace("\\", "/")
            except ValueError:
                return
            try:
                failed_files[rel] = os.path.getmtime(path)
            except OSError:
                failed_files[rel] = None

        results_iter: Iterable[Tuple[Dict[str, SymbolInfo], Dict[str, FileInfo], str, bool]]

        executor = None

        if parallel and total_files > 1:
            if max_workers is None:
                max_workers = min(os.cpu_count() or 4, total_files)
            logger.info("Using ThreadPoolExecutor with %s workers", max_workers)
            executor = ThreadPoolExecutor(max_workers=max_workers)
            future_to_file = {
                executor.submit(self._process_file, file_path, specialized_extensions): file_path
                for file_path in files_to_process
            }

            def _iter_results():
                for future in as_completed(future_to_file):
                    file_path = future_to_file[future]
                    try:
                        result = future.result(timeout=30)
                        if result:
                            yield result
                        else:
                            _record_failed(file_path)
                    except FutureTimeoutError:
                        logger.warning("Timeout processing file: %s (skipped)", file_path)
                        _record_failed(file_path)
                    except Exception as exc:
                        logger.warning("Error processing file %s: %s (skipped)", file_path, exc)
                        _record_failed(file_path)

            results_iter = _iter_results()
        else:
            logger.info("Using sequential processing")

            def _iter_results_sequential():
                for file_path in files_to_process:
                    result = self._process_file(file_path, specialized_extensions)
                    if result:
                        yield result
                    else:
                        _record_failed(file_path)

            results_iter = _iter_results_sequential()

        languages = set()
        specialized_count = 0
        fallback_count = 0
        pending_calls: List[Tuple[str, str]] = []
        total_symbols = 0
        symbol_types: Dict[str, int] = {}
        processed_files = 0

        self.store.initialize_schema()
        with self.store.connect(for_build=True) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            self._reset_database(conn)
            # Clear persisted pending calls when the database is reset.
            conn.execute("DELETE FROM pending_calls")

            for symbols, file_info_dict, language, is_specialized in results_iter:
                file_path, file_info = next(iter(file_info_dict.items()))
                file_id = self._insert_file(conn, file_path, file_info)
                file_pending = getattr(file_info, "pending_calls", [])
                if file_pending:
                    pending_calls.extend(file_pending)
                    self._store_pending_calls(conn, file_path, file_pending)
                symbol_rows = self._prepare_symbol_rows(symbols, file_id)

                if symbol_rows:
                    conn.executemany(
                        """
                        INSERT INTO symbols(
                            symbol_id,
                            file_id,
                            type,
                            line,
                            end_line,
                            signature,
                            docstring,
                            called_by,
                            short_name
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        symbol_rows,
                    )

                languages.add(language)
                processed_files += 1
                total_symbols += len(symbol_rows)

                if is_specialized:
                    specialized_count += 1
                else:
                    fallback_count += 1

                for _, _, symbol_type, _, _, _, _, _, _ in symbol_rows:
                    key = symbol_type or "unknown"
                    symbol_types[key] = symbol_types.get(key, 0) + 1

            self._persist_metadata(
                conn,
                processed_files,
                total_symbols,
                sorted(languages),
                specialized_count,
                fallback_count,
                symbol_types,
                failed_files=failed_files,
            )
            self._resolve_pending_calls_sqlite(conn, pending_calls)

            # Co-change signal: bounded git-log scan, indexed files only.
            try:
                indexed_paths = {
                    row["path"] for row in conn.execute("SELECT path FROM files")
                }
                counts, last_seen = collect_cochanges(
                    self.project_path, indexed_files=indexed_paths
                )
                write_cochanges(conn, counts, last_seen)
                if counts:
                    logger.info("Co-change pairs recorded: %s", len(counts))
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Co-change extraction failed: %s", exc)

            # BM25 retrieval index over symbol short_name + signature + docstring.
            try:
                build_search_index(conn)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("Search index build failed: %s", exc)

            # Optional dense embedding index — opt-in, skipped otherwise.
            if embeddings_enabled():
                try:
                    build_embedding_index(conn)
                except Exception as exc:  # pragma: no cover - best effort
                    logger.warning("Embedding index build failed: %s", exc)

            try:
                conn.execute("PRAGMA optimize")
            except Exception:  # pragma: no cover - best effort
                pass

        if executor:
            executor.shutdown(wait=True)

        elapsed = time.time() - start_time
        logger.info(
            "SQLite index built: files=%s symbols=%s languages=%s elapsed=%.2fs",
            processed_files,
            total_symbols,
            len(languages),
            elapsed,
        )

        return {
            "files": processed_files,
            "symbols": total_symbols,
            "languages": len(languages),
        }

    def reindex_file(self, rel_path: str, full_path: str) -> bool:
        """
        Re-index a single file in the SQLite store.

        Deletes existing data for the file and re-parses + inserts fresh data.
        This keeps the index consistent after an in-place file edit.

        Args:
            rel_path: Relative path of the file (as stored in the index).
            full_path: Absolute path to the file on disk.

        Returns:
            True if re-indexing succeeded, False otherwise.
        """
        try:
            # Parse BEFORE touching the database: a failed parse must leave
            # the previously indexed rows intact.
            specialized_extensions = set(self.strategy_factory.get_specialized_extensions())
            result = self._process_file(full_path, specialized_extensions)
            if not result:
                logger.debug("reindex_file: _process_file returned None for %s", rel_path)
                return False

            symbols, file_info_dict, language, is_specialized = result

            with self.store.connect(for_build=True) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                # Delete existing file entry (CASCADE removes its symbols/refs)
                conn.execute("DELETE FROM files WHERE path = ?", (rel_path,))

                # Normalize key to relative path — _process_file returns absolute path key
                for abs_key in list(file_info_dict.keys()):
                    if abs_key != rel_path:
                        file_info_dict[rel_path] = file_info_dict.pop(abs_key)
                        break
                file_path_key, file_info = next(iter(file_info_dict.items()))
                file_id = self._insert_file(conn, file_path_key, file_info)
                symbol_rows = self._prepare_symbol_rows(symbols, file_id)

                if symbol_rows:
                    conn.executemany(
                        """
                        INSERT INTO symbols(
                            symbol_id,
                            file_id,
                            type,
                            line,
                            end_line,
                            signature,
                            docstring,
                            called_by,
                            short_name
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        symbol_rows,
                    )

                file_pending = list(getattr(file_info, "pending_calls", []) or [])
                conn.execute(
                    "DELETE FROM pending_calls WHERE file_path = ?",
                    (file_path_key,),
                )
                self._store_pending_calls(conn, file_path_key, file_pending)

                # Replaying only this file's pending calls is not enough:
                # deleting the file cascaded refs contributed by OTHER files
                # that call into it. Re-resolve every file's stored pending
                # calls so those edges come back.
                all_pending = self._load_pending_calls(conn)
                self._resolve_pending_calls_sqlite(conn, all_pending)

                # Rebuild search docs for the new symbols.
                try:
                    build_search_index(conn)
                except Exception as exc:  # pragma: no cover - best effort
                    logger.warning("Search index build failed during reindex: %s", exc)

            logger.debug(
                "reindex_file: updated %s (%d symbols)",
                rel_path,
                len(symbol_rows),
            )
            return True
        except Exception as exc:
            logger.warning("reindex_file failed for %s: %s", rel_path, exc)
            return False

    def _store_pending_calls(
        self,
        conn,
        file_path: str,
        pending_calls: List[Tuple[str, str]],
    ) -> None:
        if not pending_calls:
            return
        rows = [
            (file_path, str(caller), str(called))
            for caller, called in pending_calls
        ]
        conn.executemany(
            """
            INSERT OR IGNORE INTO pending_calls(file_path, caller, called)
            VALUES (?, ?, ?)
            """,
            rows,
        )

    def _load_pending_calls(self, conn) -> List[Tuple[str, str]]:
        rows = conn.execute(
            "SELECT caller, called FROM pending_calls"
        ).fetchall()
        return [(row["caller"], row["called"]) for row in rows]

    # Internal helpers -------------------------------------------------

    def _reset_database(self, conn):
        conn.execute("DELETE FROM refs")
        conn.execute("DELETE FROM pending_calls")
        conn.execute("DELETE FROM embeddings")
        conn.execute("DELETE FROM search_postings")
        conn.execute("DELETE FROM search_docs")
        conn.execute("DELETE FROM search_stats")
        conn.execute("DELETE FROM cochanges")
        conn.execute("DELETE FROM symbols")
        conn.execute("DELETE FROM files")
        conn.execute(
            "DELETE FROM metadata WHERE key NOT IN ('schema_version')"
        )

    def _insert_file(self, conn, path: str, file_info: FileInfo) -> int:
        params = (
            path,
            file_info.language,
            file_info.line_count,
            json.dumps(file_info.imports or []),
            json.dumps(file_info.exports or []),
            file_info.package,
            file_info.docstring,
        )
        cur = conn.execute(
            """
            INSERT INTO files(
                path,
                language,
                line_count,
                imports,
                exports,
                package,
                docstring
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            params,
        )
        return cur.lastrowid

    def _prepare_symbol_rows(
        self,
        symbols: Dict[str, SymbolInfo],
        file_id: int,
    ) -> List[Tuple[str, int, Optional[str], Optional[int], Optional[int], Optional[str], Optional[str], str, str]]:
        rows: List[Tuple[str, int, Optional[str], Optional[int], Optional[int], Optional[str], Optional[str], str, str]] = []
        for symbol_id, symbol_info in symbols.items():
            short_name = symbol_id.split("::")[-1]
            # Skip symbols whose short_name is a raw code fragment
            # rather than an identifier; they are BM25 noise and would
            # never be resolvable by name anyway.
            if not _is_clean_short_name(short_name):
                continue
            called_by = json.dumps(symbol_info.called_by or [])
            rows.append(
                (
                    symbol_id,
                    file_id,
                    symbol_info.type,
                    symbol_info.line,
                    symbol_info.end_line,
                    symbol_info.signature,
                    symbol_info.docstring,
                    called_by,
                    short_name,
                )
            )
        return rows

    def _persist_metadata(
        self,
        conn,
        file_count: int,
        symbol_count: int,
        languages: List[str],
        specialized_count: int,
        fallback_count: int,
        symbol_types: Dict[str, int],
        failed_files: Optional[Dict[str, Optional[float]]] = None,
    ) -> None:
        metadata = {
            "project_path": self.project_path,
            "indexed_files": file_count,
            "index_version": "3.0.0-sqlite",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "built_epoch": time.time(),
            "languages": languages,
            "total_symbols": symbol_count,
            "specialized_parsers": specialized_count,
            "fallback_files": fallback_count,
            "symbol_types": symbol_types,
        }
        if failed_files:
            # Files that exist in the project but could not be parsed (e.g.
            # transient syntax errors). Freshness uses their mtimes so a
            # broken file is not perpetually reported as "newly added".
            metadata["failed_files"] = dict(failed_files)
        self.store.set_metadata(conn, "project_path", self.project_path)
        self.store.set_metadata(conn, "index_metadata", metadata)

    def _resolve_pending_calls_sqlite(
        self,
        conn,
        pending_calls: List[Tuple[str, str]]
    ) -> None:
        """Resolve cross-file call relationships directly in SQLite storage.

        Produces two outputs:
        - Back-compatible `called_by` JSON column on each `symbols` row.
        - Normalized rows in `refs(caller_symbol_id, called_symbol_id,
          caller_file_id, called_file_id)` used by the query-time engine
          for O(1) cross-file reference lookup.
        """
        if not pending_calls:
            return

        rows = list(conn.execute(
            """
            SELECT s.symbol_id, s.short_name, s.called_by, s.file_id, s.signature,
                   f.language, f.path
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            """
        ))
        symbol_map = {row["symbol_id"]: row for row in rows}
        file_imports: Dict[str, List[str]] = {}
        file_packages: Dict[str, str] = {}
        module_files: Dict[str, List[str]] = defaultdict(list)
        for file_row in conn.execute("SELECT path, imports, package FROM files"):
            path = (file_row["path"] or "").replace("\\", "/")
            if path.startswith("./"):
                path = path[2:]
            try:
                parsed_imports = json.loads(file_row["imports"] or "[]")
            except (TypeError, json.JSONDecodeError):
                parsed_imports = []
            if isinstance(parsed_imports, list):
                file_imports[path] = [str(item) for item in parsed_imports]
            file_packages[path] = (file_row["package"] or "").strip()
            base_path = os.path.splitext(path)[0]
            module_files[base_path].append(path)
            if base_path.endswith("/__init__"):
                module_files[base_path[: -len("/__init__")]].append(path)
            elif base_path == "__init__":
                module_files[""].append(path)

        short_name_index: Dict[str, List[str]] = defaultdict(list)
        suffix_index: Dict[str, List[str]] = defaultdict(list)
        symbol_rows_by_file: Dict[str, List] = defaultdict(list)
        for row in rows:
            short_name = row["short_name"] or ""
            symbol_id = row["symbol_id"]
            if short_name:
                short_name_index[short_name].append(symbol_id)

            parts = short_name.split(".") if short_name else []
            # Record proper suffixes only (exclude the full name) to match the
            # previous suffix-scan behavior that required a leading dot.
            for i in range(1, len(parts)):
                suffix = ".".join(parts[-i:])
                suffix_index[suffix].append(symbol_id)

            file_path = (row["path"] or "").replace("\\", "/")
            if file_path.startswith("./"):
                file_path = file_path[2:]
            symbol_rows_by_file[file_path].append(row)

        def _relative_base_dir(caller_path: Optional[str], level: int) -> Optional[str]:
            if not caller_path or level < 1:
                return None
            normalized = caller_path.replace("\\", "/")
            if normalized.startswith("./"):
                normalized = normalized[2:]
            base_dir = os.path.dirname(normalized)
            for _ in range(level - 1):
                if not base_dir:
                    return None
                base_dir = os.path.dirname(base_dir)
            return base_dir

        def _match_symbol_in_rows(rows_in_file, symbol_part: str) -> Tuple[List[str], List[str]]:
            exact: List[str] = []
            suffixed: List[str] = []
            for candidate_row in rows_in_file:
                sn = candidate_row["short_name"] or ""
                if sn == symbol_part:
                    exact.append(candidate_row["symbol_id"])
                elif sn.endswith("." + symbol_part):
                    suffixed.append(candidate_row["symbol_id"])
            return exact, suffixed

        def _filter_candidates(candidates: List[str], caller_language: Optional[str]) -> List[str]:
            return [
                cid for cid in dict.fromkeys(candidates)
                if cid in symbol_map
                and _languages_can_link(
                    caller_language, symbol_map[cid]["language"]
                )
            ]

        def _resolve_reexport_files(
            files_in_module: List[str],
            symbol_part: str,
            caller_language: Optional[str],
            visited: set,
            depth: int,
        ) -> Tuple[bool, List[str]]:
            """Return ``(ambiguous, candidates)`` following re-export imports."""
            if depth >= 5:
                return False, []
            resolved: List[str] = []
            for file_path in files_in_module:
                if not file_path.endswith("__init__.py"):
                    continue
                if file_path in visited:
                    continue
                for target in file_imports.get(file_path) or []:
                    if not target:
                        continue
                    if not (
                        target == symbol_part
                        or target.endswith("." + symbol_part)
                    ):
                        continue
                    nested_visited = set(visited)
                    nested_visited.add(file_path)
                    nested_result = _resolve_module_qualified(
                        target,
                        caller_language,
                        file_path,
                        nested_visited,
                        depth + 1,
                    )
                    if nested_result is None:
                        continue
                    if nested_result == []:
                        return True, []
                    for cid in nested_result:
                        if cid not in resolved:
                            resolved.append(cid)
            if len(resolved) > 1:
                return True, []
            return False, resolved

        def _resolve_in_files(
            files_in_module: List[str],
            symbol_part: str,
            caller_language: Optional[str],
            visited: set,
            depth: int,
        ) -> Tuple[bool, List[str]]:
            """Return ``(ambiguous, candidates)`` for one module's files."""
            exact: List[str] = []
            suffixed: List[str] = []
            for file_path in files_in_module:
                file_exact, file_suffixed = _match_symbol_in_rows(
                    symbol_rows_by_file.get(file_path) or [], symbol_part
                )
                exact.extend(file_exact)
                suffixed.extend(file_suffixed)
            candidates = _filter_candidates(exact or suffixed, caller_language)
            if not candidates:
                ambiguous, reexported = _resolve_reexport_files(
                    files_in_module,
                    symbol_part,
                    caller_language,
                    visited,
                    depth,
                )
                if ambiguous:
                    return True, []
                candidates = _filter_candidates(reexported, caller_language)
            if len(candidates) == 1:
                return False, candidates
            if candidates:
                # Multiple distinct definitions: do not guess.
                return True, []
            return False, []

        def _resolve_module_qualified(
            called_name: str,
            caller_language: Optional[str],
            caller_path: Optional[str] = None,
            visited: Optional[set] = None,
            depth: int = 0,
        ) -> Optional[List[str]]:
            """Resolve ``pkg.mod.func`` (absolute or relative) against indexed paths.

            Returns a single-element list on success, ``[]`` when the module
            matched multiple candidates (ambiguous), and ``None`` when no
            module/symbol matched at all.
            """
            visited = visited if visited is not None else set()
            if not called_name:
                return None
            level = len(called_name) - len(called_name.lstrip("."))
            if level:
                if caller_language not in (None, "python"):
                    return None
                rest = [part for part in called_name.lstrip(".").split(".") if part]
                if len(rest) < 2:
                    # ``from . import name`` — package-relative without module
                    # information; do not guess.
                    return None
                base_dir = _relative_base_dir(caller_path, level)
                if base_dir is None:
                    return None
                for i in range(len(rest) - 1, 0, -1):
                    module_parts = rest[:i]
                    symbol_part = ".".join(rest[i:])
                    norm = os.path.normpath(
                        os.path.join(base_dir, *module_parts)
                    ).replace("\\", "/")
                    if norm.startswith("./"):
                        norm = norm[2:]
                    files_in_module = module_files.get(norm)
                    if not files_in_module:
                        continue
                    ambiguous, candidates = _resolve_in_files(
                        files_in_module,
                        symbol_part,
                        caller_language,
                        visited,
                        depth,
                    )
                    if ambiguous:
                        return []
                    if candidates:
                        return candidates
                return None
            parts = called_name.split(".")
            if len(parts) < 2:
                return None
            # Module files may themselves contain dots (``src/payment.service``).
            # Prefer the longest indexed module base that prefixes the called
            # name so ``src/payment.service.charge`` resolves before the
            # generic split loop below mangles it into ``src/payment/service``.
            best_base: Optional[str] = None
            for key in module_files:
                if key and called_name.startswith(key + ".") and (
                    best_base is None or len(key) > len(best_base)
                ):
                    best_base = key
            if best_base:
                symbol_part = called_name[len(best_base) + 1:]
                if symbol_part:
                    ambiguous, candidates = _resolve_in_files(
                        module_files[best_base],
                        symbol_part,
                        caller_language,
                        visited,
                        depth,
                    )
                    if ambiguous:
                        return []
                    if candidates:
                        return candidates
            for i in range(len(parts) - 1, 0, -1):
                module_part = ".".join(parts[:i]).lstrip(".")
                symbol_part = ".".join(parts[i:])
                if not module_part:
                    continue
                norm = module_part.replace(".", "/")
                files_in_module: List[str] = []
                if norm in module_files:
                    files_in_module.extend(module_files[norm])
                else:
                    for key, paths in module_files.items():
                        if key.endswith("/" + norm):
                            files_in_module.extend(paths)
                if not files_in_module:
                    continue
                ambiguous, candidates = _resolve_in_files(
                    files_in_module,
                    symbol_part,
                    caller_language,
                    visited,
                    depth,
                )
                if ambiguous:
                    return []
                if candidates:
                    return candidates
            return None

        updates: Dict[str, set] = defaultdict(set)
        ref_rows: List[Tuple[str, str, int, int]] = []

        for caller, called in pending_calls:
            caller_row = symbol_map.get(caller)
            caller_language = caller_row["language"] if caller_row else None

            if called.startswith("__chain__:"):
                # Chained return-type call: strategy saw a receiver variable
                # whose type is the return value of a function/method it
                # cannot see (cross-file). ``__chain__:<callee>|<member>``:
                # resolve the callee, read its return type from the stored
                # signature, then resolve ``ReturnType.member`` normally.
                spec = called[len("__chain__:"):]
                segments = spec.split("|")
                if len(segments) < 2 or not segments[-1]:
                    continue
                callee_expr, members = segments[0], segments[1:]
                callee_candidates: List[str] = []
                if callee_expr in symbol_map:
                    callee_candidates = [callee_expr]
                else:
                    callee_candidates = _filter_candidates(
                        list(short_name_index.get(callee_expr) or []), caller_language
                    )
                    if not callee_candidates:
                        callee_candidates = _filter_candidates(
                            list(suffix_index.get(callee_expr) or []), caller_language
                        )
                if not callee_candidates and "." in callee_expr and caller_language == "kotlin":
                    # Kotlin top-level extensions are stored under their bare
                    # name (``fun Wallet.ext()`` -> ``ext``): match by the
                    # receiver type in the stored signature.
                    qualifier, tail = callee_expr.rsplit(".", 1)
                    qualifier = qualifier.rsplit(".", 1)[-1]
                    ext_matches = [
                        sid for sid, row in symbol_map.items()
                        if row["language"] == "kotlin"
                        and row["short_name"] == tail
                        and f"fun {qualifier}." in (row["signature"] or "")
                    ]
                    callee_candidates = ext_matches
                if not callee_candidates:
                    continue
                ret_types = {
                    _signature_return_type(
                        caller_language, symbol_map[cid]["signature"]
                    )
                    for cid in callee_candidates
                    if cid in symbol_map
                }
                ret_types.discard(None)
                if len(ret_types) != 1:
                    # Unknown or conflicting return types: do not guess.
                    continue
                ret_type = ret_types.pop()
                # Narrow ambiguous same-name methods to the caller's own file
                # when that leaves exactly one.
                if len(callee_candidates) > 1:
                    caller_file_id = caller_row["file_id"] if caller_row else None
                    same_file = [
                        cid for cid in callee_candidates
                        if cid in symbol_map and symbol_map[cid]["file_id"] == caller_file_id
                    ]
                    if len(same_file) == 1:
                        ret_type = _signature_return_type(
                            caller_language, symbol_map[same_file[0]]["signature"]
                        ) or ret_type
                # Multi-hop chains: ``__chain__:f|m1|m2|m3`` walks the stored
                # return types of intermediate ``Type.m`` methods. Stop (and
                # skip the edge) if any hop's return type is unknown/ambiguous.
                chain_ok = True
                for member in members[:-1]:
                    hop = f"{ret_type}.{member}"
                    hop_candidates: List[str] = []
                    if hop in symbol_map:
                        hop_candidates = [hop]
                    else:
                        hop_candidates = _filter_candidates(
                            list(short_name_index.get(hop) or []), caller_language
                        )
                        if not hop_candidates:
                            hop_candidates = _filter_candidates(
                                list(suffix_index.get(hop) or []), caller_language
                            )
                    hop_returns = {
                        _signature_return_type(
                            caller_language, symbol_map[cid]["signature"]
                        )
                        for cid in hop_candidates
                        if cid in symbol_map
                    }
                    hop_returns.discard(None)
                    if len(hop_returns) != 1:
                        chain_ok = False
                        break
                    ret_type = hop_returns.pop()
                if not chain_ok:
                    continue
                called = f"{ret_type}.{members[-1]}"

            target_ids: List[str] = []
            candidate_names = [called]
            if "." in called:
                # Classes without an explicit constructor (plain classes,
                # dataclasses) have no ``Class.__init__`` symbol, but
                # instantiation still targets the class itself.
                tail = called.rsplit(".", 1)[-1]
                if tail in {"__init__", "__construct", "constructor", "#ctor"}:
                    candidate_names.append(called.rsplit(".", 1)[0])
            for candidate_name in candidate_names:
                if candidate_name in symbol_map:
                    target_ids = [candidate_name]
                    break
                candidates = list(short_name_index.get(candidate_name) or [])
                used_suffix_index = False
                if not candidates:
                    candidates = list(suffix_index.get(candidate_name) or [])
                    used_suffix_index = True
                # Language-incompatible candidates can never become targets
                # (they are dropped later anyway). Drop them BEFORE ambiguity
                # handling: a same-name function in an unrelated language must
                # not shadow a valid same-language suffix match.
                compatible = _filter_candidates(candidates, caller_language)
                if not compatible and not used_suffix_index:
                    compatible = _filter_candidates(
                        suffix_index.get(candidate_name) or [], caller_language
                    )
                candidates = compatible
                if len(candidates) > 1:
                    # Identical qualified short_name in multiple files is a
                    # duplicate declaration/definition (C/C++ header
                    # prototype + source definition, partial classes), not
                    # an ambiguity: keep every candidate. JS/TS modules are
                    # independent namespaces: two files defining the same
                    # exported name are distinct symbols, so fall through
                    # to the ambiguity handling (same-file wins, otherwise
                    # do not guess).
                    if (
                        caller_language not in _DISTINCT_MODULE_LANGUAGES
                        and all(
                            cid in symbol_map
                            and symbol_map[cid]["short_name"] == candidate_name
                            for cid in candidates
                        )
                    ):
                        pass
                    else:
                        # Ambiguous bare name (two classes define the same method
                        # in one language). Prefer candidates in the caller's own
                        # file, then filter by language compatibility; if more
                        # than one still remains, do not guess and skip the edge.
                        caller_file_id = caller_row["file_id"] if caller_row else None
                        same_file = [
                            cid for cid in candidates
                            if cid in symbol_map and symbol_map[cid]["file_id"] == caller_file_id
                        ]
                        if same_file:
                            candidates = same_file
                        elif caller_language == "php":
                            # PHP: same short class name in different
                            # namespaces is common (``A\\Charge`` vs
                            # ``B\\Charge``). The caller's ``use`` imports
                            # (or its own namespace) disambiguate.
                            caller_path = (
                                (caller_row["path"] or "").replace("\\", "/")
                                if caller_row else ""
                            )
                            if caller_path.startswith("./"):
                                caller_path = caller_path[2:]
                            imports_norm = {
                                str(item).lstrip("\\")
                                for item in (file_imports.get(caller_path) or [])
                            }
                            caller_pkg = file_packages.get(caller_path) or ""

                            def _php_namespace_matches(cid: str) -> bool:
                                row = symbol_map.get(cid)
                                if row is None:
                                    return False
                                target_path = (row["path"] or "").replace("\\", "/")
                                if target_path.startswith("./"):
                                    target_path = target_path[2:]
                                pkg = file_packages.get(target_path) or ""
                                short = row["short_name"] or ""
                                class_part = short.split(".", 1)[0]
                                fqn = f"{pkg}\\{class_part}" if pkg else class_part
                                if fqn in imports_norm:
                                    return True
                                # Same-namespace siblings need no `use`.
                                return bool(pkg) and pkg == caller_pkg

                            filtered = [
                                cid for cid in candidates
                                if _php_namespace_matches(cid)
                            ]
                            candidates = filtered if len(filtered) == 1 else []
                        else:
                            same_lang = [
                                cid for cid in candidates
                                if cid in symbol_map
                                and _languages_can_link(caller_language, symbol_map[cid]["language"])
                            ]
                            if len(same_lang) > 1 or not same_lang:
                                candidates = []
                            else:
                                candidates = same_lang
                if candidates:
                    target_ids = candidates
                    break

            if not target_ids and "." in called:
                target_ids = _resolve_module_qualified(
                    called,
                    caller_language,
                    caller_row["path"] if caller_row else None,
                ) or []

            if not target_ids and "." in called and caller_language == "kotlin":
                # Kotlin extension functions: ``m.doubleCharge()`` is a
                # top-level ``fun Money.doubleCharge()``. If no
                # ``Type.member`` symbol exists, fall back to the
                # top-level Kotlin functions with that name; when several
                # receivers declare the same extension name, keep only the
                # one whose receiver type matches the call's qualifier.
                tail = called.rsplit(".", 1)[-1]
                qualifier = called.rsplit(".", 1)[0].rsplit(".", 1)[-1]
                top_level = [
                    sid for sid, row in symbol_map.items()
                    if row["language"] == "kotlin"
                    and row["short_name"] == tail
                ]
                if len(top_level) == 1:
                    target_ids = top_level
                elif len(top_level) > 1:
                    matching = [
                        sid for sid in top_level
                        if f"fun {qualifier}." in (symbol_map[sid]["signature"] or "")
                    ]
                    if len(matching) == 1:
                        target_ids = matching

            if not target_ids:
                continue

            for target_id in target_ids:
                target_row = symbol_map.get(target_id)
                if not target_row:
                    continue
                # Never link a call to a symbol in an unrelated language
                # family: a PHP `->charge()` must not resolve to a
                # TypeScript `PaymentService.charge`, and a Python `info()`
                # must not resolve to a Zig `Logger.info`. Same-language
                # and JS/TS interop edges are kept.
                if not _languages_can_link(caller_language, target_row["language"]):
                    continue
                updates[target_id].add(caller)

                caller_file_id = caller_row["file_id"] if caller_row else None
                called_file_id = target_row["file_id"]
                if caller_file_id is not None and called_file_id is not None:
                    ref_rows.append((caller, target_id, caller_file_id, called_file_id))

        for symbol_id, callers in updates.items():
            row = symbol_map.get(symbol_id)
            if not row:
                continue
            existing = []
            if row["called_by"]:
                try:
                    existing = json.loads(row["called_by"])
                except json.JSONDecodeError:
                    existing = []
            merged = list(dict.fromkeys(existing + list(callers)))
            conn.execute(
                "UPDATE symbols SET called_by=? WHERE symbol_id=?",
                (json.dumps(merged), symbol_id),
            )

        if ref_rows:
            conn.executemany(
                """
                INSERT OR IGNORE INTO refs(
                    caller_symbol_id,
                    called_symbol_id,
                    caller_file_id,
                    called_file_id
                ) VALUES (?, ?, ?, ?)
                """,
                ref_rows,
            )
