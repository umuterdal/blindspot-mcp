"""Shared storage-path resolution for shallow and deep index managers.

``--indexer-path`` sets ``ProjectSettings.custom_index_root``; both index
managers must honor it so the flag actually moves index storage. When the
custom root is unset the OS temp directory (``<tmp>/blindspot_index``) is
used as before.
"""

from __future__ import annotations

import hashlib
import os
import tempfile

from ..constants import SETTINGS_DIR


def _project_hash(project_path: str) -> str:
    return hashlib.md5(project_path.encode()).hexdigest()[:12]


def index_storage_root() -> str:
    """Return the directory that holds per-project index folders."""
    try:
        from ..project_settings import ProjectSettings

        custom_root = getattr(ProjectSettings, "custom_index_root", None)
        if custom_root:
            return custom_root
    except Exception:
        pass
    return os.path.join(tempfile.gettempdir(), SETTINGS_DIR)


def per_project_index_dir(project_path: str) -> str:
    """Return the per-project index directory, creating it if needed."""
    directory = os.path.join(index_storage_root(), _project_hash(project_path))
    os.makedirs(directory, exist_ok=True)
    return directory
