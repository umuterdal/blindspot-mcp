"""
Shallow Index Manager - Manages a minimal file-list-only index.

This manager builds and loads a shallow index consisting of relative file
paths only. It is optimized for fast initialization and filename-based
search/browsing. Content parsing and symbol extraction are not performed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
from typing import List, Optional

from .json_index_builder import JSONIndexBuilder
from ..constants import SETTINGS_DIR, INDEX_FILE_SHALLOW

logger = logging.getLogger(__name__)

_STALE_CHECK_TTL = 2.0


class ShallowIndexManager:
    """Manage shallow (file-list) index lifecycle and storage."""

    _STALE_CHECK_TTL = _STALE_CHECK_TTL

    def __init__(self) -> None:
        self.project_path: Optional[str] = None
        self.index_builder: Optional[JSONIndexBuilder] = None
        self.temp_dir: Optional[str] = None
        self.index_path: Optional[str] = None
        self._file_list: Optional[List[str]] = None
        self._lock = threading.RLock()

    def set_project_path(self, project_path: str, additional_excludes: Optional[List[str]] = None) -> bool:
        """Configure project path for shallow indexing.

        Args:
            project_path: Path to the project directory to index
            additional_excludes: Optional list of additional directory/file
                patterns to exclude from indexing (e.g., ['vendor', 'custom_deps'])

        Returns:
            True if configuration succeeded, False otherwise
        """
        with self._lock:
            try:
                if not isinstance(project_path, str) or not project_path.strip():
                    logger.error("Invalid project path for shallow index")
                    return False
                project_path = project_path.strip()
                if not os.path.isdir(project_path):
                    logger.error(f"Project path does not exist: {project_path}")
                    return False

                self.project_path = project_path
                self.index_builder = JSONIndexBuilder(project_path, additional_excludes)
                # Switching projects must not keep the previous file list.
                self._file_list = None
                self._last_stale_check = None
                self._handled_newest_mtime = None

                from .paths import per_project_index_dir

                self.temp_dir = per_project_index_dir(project_path)
                self.index_path = os.path.join(self.temp_dir, INDEX_FILE_SHALLOW)
                if additional_excludes:
                    logger.info("Shallow index additional excludes: %s", additional_excludes)
                return True
            except Exception as e:  # noqa: BLE001 - centralized logging
                logger.error(f"Failed to set project path (shallow): {e}")
                return False

    def build_index(self) -> bool:
        """Build and persist the shallow file list index."""
        with self._lock:
            if not self.index_builder or not self.index_path:
                logger.error("ShallowIndexManager not initialized")
                return False
            try:
                file_list = self.index_builder.build_shallow_file_list()
                with open(self.index_path, 'w', encoding='utf-8') as f:
                    json.dump(file_list, f, ensure_ascii=False)
                self._file_list = file_list
                logger.info(f"Built shallow index with {len(file_list)} files")
                return True
            except Exception as e:  # noqa: BLE001
                logger.error(f"Failed to build shallow index: {e}")
                return False

    def load_index(self) -> bool:
        """Load shallow index from disk to memory."""
        with self._lock:
            try:
                if not self.index_path or not os.path.exists(self.index_path):
                    return False
                with open(self.index_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                if isinstance(data, list):
                    # Normalize slashes/prefix
                    normalized: List[str] = []
                    for p in data:
                        if isinstance(p, str):
                            q = p.replace('\\\\', '/').replace('\\', '/')
                            if q.startswith('./'):
                                q = q[2:]
                            normalized.append(q)
                    self._file_list = normalized
                    return True
                return False
            except Exception as e:  # noqa: BLE001
                logger.error(f"Failed to load shallow index: {e}")
                return False

    def get_file_list(self) -> List[str]:
        with self._lock:
            return list(self._file_list or [])

    def _project_newest_mtime(self) -> Optional[float]:
        """Return the newest mtime of tracked source files, or None.

        Cheap enough for small/medium repos and used only to decide whether
        the persisted shallow list predates newly added source files. Errors
        (permissions, races) degrade to None so callers never fail.
        """
        if not self.project_path or not os.path.isdir(self.project_path):
            return None
        newest: Optional[float] = None
        try:
            from pathlib import Path
            base = Path(self.project_path)
            file_filter = getattr(self.index_builder, "file_filter", None)
            for dirpath, dirnames, filenames in os.walk(self.project_path):
                # Use the builder's own filter so excluded directories and
                # files (e.g. generated/) do not trigger rebuilds.
                if file_filter is not None:
                    dirnames[:] = [
                        d for d in dirnames
                        if not file_filter.should_exclude_directory(
                            d,
                            os.path.relpath(os.path.join(dirpath, d), self.project_path),
                        )
                    ]
                else:
                    dirnames[:] = [
                        d for d in dirnames
                        if d not in (".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target", ".blindspot")
                    ]
                for name in filenames:
                    full = os.path.join(dirpath, name)
                    if file_filter is not None:
                        try:
                            if not file_filter.should_process_path(Path(full), base):
                                continue
                        except Exception:
                            pass
                    try:
                        mtime = os.path.getmtime(full)
                    except OSError:
                        continue
                    if newest is None or mtime > newest:
                        newest = mtime
        except OSError:
            return None
        return newest

    def refresh_if_stale(self) -> bool:
        """Rebuild the shallow file list if newer source files appeared.

        Editing an existing file does not change the list, but creating a
        new file should surface in ``find_files`` without a manual
        ``refresh_index``. Returns True when a rebuild happened.
        """
        with self._lock:
            if not self.index_builder or not self.project_path:
                return False
            # The walk below is cheap for normal repos but should not run on
            # every find_files call; a short TTL keeps it amortized.
            import time as _time

            now = _time.monotonic()
            last_check = getattr(self, "_last_stale_check", None)
            if last_check is not None and now - last_check < self._STALE_CHECK_TTL:
                return False
            self._last_stale_check = now
            try:
                index_mtime = os.path.getmtime(self.index_path) if self.index_path and os.path.exists(self.index_path) else None
            except OSError:
                index_mtime = None
            newest = self._project_newest_mtime()
            if index_mtime is None:
                return self.build_index()
            # Filesystem mtimes can be slightly in the future (clock skew or
            # coarse filesystems). Remember the newest mtime we have already
            # handled so a rebuild does not loop until the clock catches up.
            handled_newest = getattr(self, "_handled_newest_mtime", None)
            baseline = index_mtime
            if handled_newest is not None and handled_newest > baseline:
                baseline = handled_newest
            if newest is not None and newest > baseline:
                rebuilt = self.build_index()
                self._handled_newest_mtime = self._project_newest_mtime()
                return rebuilt
            # Deletions do not move the newest mtime forward; explicitly drop
            # listed files that no longer exist on disk so find_files never
            # returns a removed path.
            if self._file_list and self._has_missing_listed_file():
                rebuilt = self.build_index()
                self._handled_newest_mtime = self._project_newest_mtime()
                return rebuilt
            return False

    def _has_missing_listed_file(self) -> bool:
        project_path = self.project_path
        if not project_path:
            return False
        for rel_path in self._file_list or []:
            try:
                if not os.path.exists(os.path.join(project_path, rel_path)):
                    return True
            except OSError:
                return True
        return False

    def find_files(self, pattern: str = "*") -> List[str]:
        from .glob_utils import match_paths

        with self._lock:
            if not isinstance(pattern, str):
                return []
            files = self._file_list or []
            return match_paths(files, pattern)

    @staticmethod
    def _dedupe_preserve_order(items: List[str]) -> List[str]:
        seen = set()
        result = []
        for item in items:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result

    def cleanup(self) -> None:
        with self._lock:
            self.project_path = None
            self.index_builder = None
            self.temp_dir = None
            self.index_path = None
            self._file_list = None
            self._last_stale_check = None
            self._handled_newest_mtime = None


# Note: get_shallow_index_manager() is now provided by project_manager_cache
# for per-project isolation. See indexing/__init__.py

