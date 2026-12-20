"""
Centralized file filtering logic for the Blindspot MCP server.

This module provides unified filtering capabilities used across all components
that need to determine which files and directories should be processed or excluded.
"""

import fnmatch
import os
from pathlib import Path
from typing import List, Optional, Set

from ..constants import FILTER_CONFIG


class FileFilter:
    """Centralized file filtering logic."""
    
    def __init__(self, additional_excludes: Optional[List[str]] = None):
        """
        Initialize the file filter.
        
        Args:
            additional_excludes: Additional directory patterns to exclude
        """
        self.exclude_dirs = set(FILTER_CONFIG["exclude_directories"])
        self.exclude_files = set(FILTER_CONFIG["exclude_files"])
        self.supported_extensions = set(FILTER_CONFIG["supported_extensions"])
        self.supported_filenames = set(FILTER_CONFIG.get("supported_filenames", ()))
        
        # Add user-defined exclusions
        if additional_excludes:
            self.exclude_dirs.update(additional_excludes)
    
    def should_exclude_directory(self, dir_name: str, relative_path: Optional[str] = None) -> bool:
        """
        Check if directory should be excluded from processing.
        
        Args:
            dir_name: Directory name (basename) to check
            relative_path: Optional project-relative POSIX path of the
                directory, used for patterns that contain ``/``.
            
        Returns:
            True if directory should be excluded, False otherwise
        """
        # Skip hidden directories except for specific allowed ones
        if dir_name.startswith('.') and dir_name not in {'.env', '.gitignore'}:
            return True

        rel = None
        if relative_path:
            rel = relative_path.replace('\\', '/').replace('\\', '/').strip('/')
            while rel.startswith('./'):
                rel = rel[2:]
        for pattern in self.exclude_dirs:
            if not isinstance(pattern, str) or not pattern:
                continue
            pat = pattern.replace('\\', '/').replace('\\', '/')
            if '/' in pat:
                if rel and fnmatch.fnmatch(rel, pat.strip('/')):
                    return True
                # Also allow matching the directory suffix of the path.
                if rel and fnmatch.fnmatch(rel, '*/' + pat.strip('/')):
                    return True
            elif fnmatch.fnmatch(dir_name, pat):
                return True
        return False
    
    def should_exclude_file(self, file_path: Path) -> bool:
        """
        Check if file should be excluded from processing.
        
        Args:
            file_path: Path object for the file to check
            
        Returns:
            True if file should be excluded, False otherwise
        """
        # Extension check - only process supported file types (extensionless
        # project files such as Makefile/Dockerfile are allow-listed by name)
        if not self._has_supported_type(file_path):
            return True

        # Hidden files (except explicitly allow-listed dotfiles such as
        # .gitignore/.env/.dockerignore/.editorconfig)
        if file_path.name.startswith('.') and file_path.name not in self.supported_filenames:
            return True
        
        # Filename pattern check using glob patterns
        for pattern in self.exclude_files:
            if fnmatch.fnmatch(file_path.name, pattern):
                return True
                
        return False
    
    def should_process_path(self, path: Path, base_path: Path) -> bool:
        """
        Unified path processing logic to determine if a file should be processed.
        
        Args:
            path: File path to check
            base_path: Project base path for relative path calculation
            
        Returns:
            True if file should be processed, False otherwise
        """
        try:
            # Ensure we're working with absolute paths
            if not path.is_absolute():
                path = base_path / path

            # Resolve symlinks on both sides so a symlinked file pointing
            # outside the project cannot bypass the containment check.
            real_path = Path(os.path.realpath(str(path)))
            real_base = Path(os.path.realpath(str(base_path)))
            try:
                if os.path.commonpath([str(real_path), str(real_base)]) != str(real_base):
                    return False
            except ValueError:
                return False
            if real_path == real_base:
                return False

            # Get relative path from base (resolved, so matches the real layout)
            relative_path = real_path.relative_to(real_base)

            # Check each path component for excluded directories
            prefix_parts = []
            for part in relative_path.parts[:-1]:  # Exclude filename
                prefix_parts.append(part)
                if self.should_exclude_directory(part, '/'.join(prefix_parts)):
                    return False

            # Check file itself
            return not self.should_exclude_file(real_path)

        except (ValueError, OSError):
            # Path not relative to base_path or other path errors
            return False
    
    def _has_supported_type(self, file_path: Path) -> bool:
        """Return True when the file extension or exact name is supported."""
        return (
            file_path.suffix.lower() in self.supported_extensions
            or file_path.name in self.supported_filenames
        )

    def is_supported_file_type(self, file_path: Path) -> bool:
        """
        Check if file type is supported for indexing.

        Args:
            file_path: Path to check

        Returns:
            True if file type is supported, False otherwise
        """
        return self._has_supported_type(file_path)
    
    def is_temporary_file(self, file_path: Path) -> bool:
        """
        Check if file appears to be a temporary file.
        
        Args:
            file_path: Path to check
            
        Returns:
            True if file appears temporary, False otherwise
        """
        name = file_path.name
        
        # Common temporary file patterns
        temp_patterns = ['*.tmp', '*.temp', '*.swp', '*.swo', '*~']
        
        for pattern in temp_patterns:
            if fnmatch.fnmatch(name, pattern):
                return True
        
        # Files ending in .bak or .orig
        if name.endswith(('.bak', '.orig')):
            return True
            
        return False
    
    def filter_file_list(self, files: List[str], base_path: str) -> List[str]:
        """
        Filter a list of file paths, keeping only those that should be processed.
        
        Args:
            files: List of file paths (absolute or relative)
            base_path: Project base path
            
        Returns:
            Filtered list of file paths that should be processed
        """
        base = Path(base_path)
        filtered = []
        
        for file_path_str in files:
            file_path = Path(file_path_str)
            if self.should_process_path(file_path, base):
                filtered.append(file_path_str)
                
        return filtered
    
    def get_exclude_summary(self) -> dict:
        """
        Get summary of current exclusion configuration.
        
        Returns:
            Dictionary with exclusion configuration details
        """
        return {
            "exclude_directories_count": len(self.exclude_dirs),
            "exclude_files_count": len(self.exclude_files),
            "supported_extensions_count": len(self.supported_extensions),
            "exclude_directories": sorted(self.exclude_dirs),
            "exclude_files": sorted(self.exclude_files)
        }