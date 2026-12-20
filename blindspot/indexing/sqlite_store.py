"""
SQLite storage layer for deep code index data.

This module centralizes SQLite setup, schema management, and connection
pragmas so higher-level builders/managers can focus on data orchestration.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Generator, Optional

SCHEMA_VERSION = 7


class SQLiteSchemaMismatchError(RuntimeError):
    """Raised when the on-disk schema cannot be used safely."""


class SQLiteIndexStore:
    """Utility wrapper around an on-disk SQLite database for the deep index."""

    def __init__(self, db_path: str) -> None:
        if not db_path or not isinstance(db_path, str):
            raise ValueError("db_path must be a non-empty string")
        self.db_path = db_path
        self._lock = threading.RLock()

    def initialize_schema(self) -> None:
        """Create database schema if needed and validate schema version."""
        with self._lock:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            with self.connect(for_build=True) as conn:
                self._create_tables(conn)
                self._ensure_schema_version(conn)
                # Ensure metadata contains the canonical project path placeholder
                if self.get_metadata(conn, "project_path") is None:
                    self.set_metadata(conn, "project_path", "")

    @contextmanager
    def connect(self, *, for_build: bool = False) -> Generator[sqlite3.Connection, None, None]:
        """
        Context manager yielding a configured SQLite connection.

        Args:
            for_build: Apply write-optimized pragmas (journal mode, cache size).
        """
        with self._lock:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._apply_pragmas(conn, for_build)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def clear(self) -> None:
        """Remove existing database file."""
        with self._lock:
            if os.path.exists(self.db_path):
                os.remove(self.db_path)

    # Metadata helpers -------------------------------------------------

    def set_metadata(self, conn: sqlite3.Connection, key: str, value: Any) -> None:
        """Persist a metadata key/value pair (value stored as JSON string)."""
        conn.execute(
            """
            INSERT INTO metadata(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, json.dumps(value)),
        )

    def get_metadata(self, conn: sqlite3.Connection, key: str) -> Optional[Any]:
        """Retrieve a metadata value (deserialized from JSON)."""
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    # Internal helpers -------------------------------------------------

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                path TEXT UNIQUE NOT NULL,
                language TEXT,
                line_count INTEGER,
                imports TEXT,
                exports TEXT,
                package TEXT,
                docstring TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS symbols (
                id INTEGER PRIMARY KEY,
                symbol_id TEXT UNIQUE NOT NULL,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                type TEXT,
                line INTEGER,
                end_line INTEGER,
                signature TEXT,
                docstring TEXT,
                called_by TEXT,
                short_name TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_symbols_short_name ON symbols(short_name)
            """
        )
        # Per-file pending call edges emitted by parsing strategies at index
        # time. Persisting them lets reindex_file replay every file's calls
        # after a single file's rows are recreated, so cross-file refs into
        # (and out of) the reindexed file are not lost by ON DELETE CASCADE.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_calls (
                file_path TEXT NOT NULL,
                caller TEXT NOT NULL,
                called TEXT NOT NULL,
                PRIMARY KEY (file_path, caller, called)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS refs (
                caller_symbol_id TEXT NOT NULL,
                called_symbol_id TEXT NOT NULL,
                caller_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                called_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                PRIMARY KEY (caller_symbol_id, called_symbol_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_refs_called ON refs(called_symbol_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_refs_caller ON refs(caller_symbol_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_refs_called_file ON refs(called_file_id)
            """
        )
        # Git co-change signal: per-file-pair co-change counts over the
        # bounded window of recent commits. ``file_a`` < ``file_b`` is
        # enforced by the writer to avoid duplicate edges.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cochanges (
                file_a TEXT NOT NULL,
                file_b TEXT NOT NULL,
                count INTEGER NOT NULL,
                last_seen TEXT,
                PRIMARY KEY (file_a, file_b)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cochanges_file_a ON cochanges(file_a)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cochanges_file_b ON cochanges(file_b)
            """
        )
        # BM25 retrieval table: one row per indexed symbol with the
        # tokenised searchable blob and pre-computed document length.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_docs (
                symbol_id TEXT PRIMARY KEY,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                tokens TEXT NOT NULL,
                doc_length INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_search_docs_file ON search_docs(file_id)
            """
        )
        # Inverted index for BM25: term -> symbol_id -> tf
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_postings (
                term TEXT NOT NULL,
                symbol_id TEXT NOT NULL,
                tf INTEGER NOT NULL,
                PRIMARY KEY (term, symbol_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_search_postings_term ON search_postings(term)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_stats (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        # Optional dense vector index for semantic retrieval. Populated
        # only when an embedding backend is available; the context engine
        # gracefully skips it otherwise.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS embeddings (
                symbol_id TEXT PRIMARY KEY,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                model TEXT NOT NULL,
                dim INTEGER NOT NULL,
                vector BLOB NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_embeddings_file ON embeddings(file_id)
            """
        )

    def _ensure_schema_version(self, conn: sqlite3.Connection) -> None:
        stored = self.get_metadata(conn, "schema_version")
        if stored is None:
            self.set_metadata(conn, "schema_version", SCHEMA_VERSION)
            return

        if int(stored) != SCHEMA_VERSION:
            raise SQLiteSchemaMismatchError(
                f"Unexpected schema version {stored} (expected {SCHEMA_VERSION})"
            )

    def _apply_pragmas(self, conn: sqlite3.Connection, for_build: bool) -> None:
        # All PRAGMA statements are fully hardcoded — no dynamic string building
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        try:
            conn.execute("PRAGMA synchronous=NORMAL" if for_build else "PRAGMA synchronous=FULL")
        except sqlite3.DatabaseError:
            pass
        try:
            conn.execute("PRAGMA cache_size=-262144")
        except sqlite3.DatabaseError:
            pass
        try:
            # ON DELETE CASCADE (e.g. files -> symbols/refs on reindex) only
            # fires when foreign_keys is enabled on the connection, and the
            # pragma is per-connection, not persistent.
            conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.DatabaseError:
            pass
        if for_build:
            try:
                conn.execute("PRAGMA temp_store=MEMORY")
            except sqlite3.DatabaseError:
                pass

