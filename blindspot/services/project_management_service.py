"""Project initialization for the core context engine."""

from __future__ import annotations

import logging
import os
from typing import List

from .base_service import BaseService
from ..indexing import get_index_manager, get_shallow_index_manager
from ..project_settings import ProjectSettings

logger = logging.getLogger(__name__)


class ProjectManagementService(BaseService):
    """Initialize project path, settings, and indices for the active session."""

    def __init__(self, ctx):
        super().__init__(ctx)
        self._index_manager = get_index_manager()
        self._shallow_manager = get_shallow_index_manager()

    def initialize_project(self, path: str) -> str:
        normalized_path = self._validate_and_normalize_path(path)
        # Refresh the per-path config cache so an edited .blindspot.yaml is
        # picked up (get_config caches forever per path otherwise).
        try:
            from ..config import clear_config_cache

            clear_config_cache(normalized_path)
        except Exception:
            pass
        settings = ProjectSettings(normalized_path, skip_load=False)

        excludes = self._get_exclude_patterns(settings)
        # Initialize indices BEFORE mutating the shared lifespan state, so a
        # failed switch does not leave base_path pointing at a half-initialized
        # project.
        if not self._shallow_manager.set_project_path(normalized_path, excludes):
            raise RuntimeError(f"Failed to set shallow project path: {normalized_path}")
        # A shallow list cached on disk reflects the config at build time.
        # When the project config or exclude list changed since, rebuild so
        # newly excluded/added files show up without an explicit refresh_index.
        if not self._shallow_manager.load_index() or self._shallow_config_changed(normalized_path, excludes):
            if not self._shallow_manager.build_index():
                raise RuntimeError("Failed to build shallow index")

        if self._index_manager.set_project_path(normalized_path, excludes):
            try:
                self._index_manager.load_index()
            except Exception as exc:  # pragma: no cover - best effort
                logger.debug("Deep index auto-load failed: %s", exc)

        file_count = len(self._shallow_manager.get_file_list())
        self.helper.update_base_path(normalized_path)
        self.helper.update_settings(settings)
        self.helper.update_file_count(file_count)

        return f"Project initialized: {normalized_path} ({file_count} files)"

    def _validate_and_normalize_path(self, path: str) -> str:
        if not path or not path.strip():
            raise ValueError("Project path cannot be empty")

        normalized = os.path.abspath(os.path.normpath(path.strip()))
        if not os.path.exists(normalized):
            raise ValueError(f"Path does not exist: {normalized}")
        if not os.path.isdir(normalized):
            raise ValueError(f"Path is not a directory: {normalized}")
        return normalized

    @staticmethod
    def _shallow_config_changed(normalized_path: str, excludes: List[str]) -> bool:
        """Return True when the shallow index predates a config edit."""
        try:
            index_path = getattr(
                get_shallow_index_manager(), "index_path", None
            )
            if not index_path or not os.path.exists(index_path):
                return True
            index_mtime = os.path.getmtime(index_path)
            for name in (".blindspot.yaml", ".blindspot.yml", ".blindspot.json"):
                cfg = os.path.join(normalized_path, name)
                if os.path.exists(cfg) and os.path.getmtime(cfg) > index_mtime:
                    return True
        except OSError:
            return False
        return False

    @staticmethod
    def _get_exclude_patterns(settings: ProjectSettings) -> List[str]:
        patterns: List[str] = []
        try:
            config = settings.get_file_watcher_config()
        except Exception:
            config = {}
        for key in ("exclude_patterns", "additional_exclude_patterns"):
            for pattern in config.get(key) or []:
                if isinstance(pattern, str) and pattern.strip():
                    patterns.append(pattern.strip())
        # Merge project-level `.blindspot.yaml` exclude_dirs so the shallow
        # and deep indexers skip the same directories that ProjectStructure
        # already excludes (otherwise snapshot metrics and symbols disagree).
        try:
            from ..config import get_config

            project_config = get_config(getattr(settings, "base_path", ""))
            for entry in project_config.exclude_dirs or []:
                if isinstance(entry, str) and entry.strip() and entry.strip() not in patterns:
                    patterns.append(entry.strip())
        except Exception:
            pass
        return patterns
