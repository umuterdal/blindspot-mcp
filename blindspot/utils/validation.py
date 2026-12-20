"""
Common validation logic for the MCP server.

This module provides shared validation functions used across services
to ensure consistent validation behavior and reduce code duplication.
"""

import os
import re
import fnmatch
from typing import Optional, List

from ..indexing.qualified_names import normalize_file_path


class ValidationHelper:
    """
    Helper class containing common validation logic.

    This class provides static methods for common validation operations
    that are used across multiple services.
    """

    @staticmethod
    def validate_file_path(file_path: str, base_path: str) -> Optional[str]:
        """
        Validate a file path for security and accessibility.

        This method checks for:
        - Path traversal attempts
        - Absolute path usage (not allowed)
        - Path existence within base directory

        Args:
            file_path: The file path to validate (should be relative)
            base_path: The base project directory path

        Returns:
            Error message if validation fails, None if valid
        """
        if not file_path:
            return "File path cannot be empty"

        if not base_path:
            return "Base path not set"

        # Absolute paths are accepted only when they resolve inside the
        # project root (Claude Code tools frequently hand out absolute
        # paths). Outside the root they are rejected like traversal.
        is_absolute = os.path.isabs(file_path) or (len(file_path) > 1 and file_path[1] == ':')
        if is_absolute:
            try:
                real_file = os.path.realpath(file_path)
                real_base = os.path.realpath(base_path)
                common = os.path.commonpath([real_file, real_base])
            except ValueError:
                return f"Invalid path: {file_path}"
            if common != real_base or real_file == real_base:
                return (
                    f"Absolute file paths like '{file_path}' are not allowed outside the project. "
                    "Please use paths relative to the project root."
                )
            return None

        # Normalize the file path
        norm_path = os.path.normpath(file_path)

        # Check for path traversal attempts
        if "..\\" in norm_path or "../" in norm_path or norm_path.startswith(".."):
            return f"Invalid file path: {file_path} (directory traversal not allowed)"

        # Construct the full path and verify it's within the project bounds
        full_path = os.path.join(base_path, norm_path)
        try:
            real_file = os.path.realpath(full_path)
            real_base = os.path.realpath(base_path)
            common = os.path.commonpath([real_file, real_base])
            if common != real_base:
                return f"Path escapes project directory: {file_path}"
        except ValueError:
            return f"Invalid path: {file_path}"

        return None

    @staticmethod
    def validate_directory_path(dir_path: str) -> Optional[str]:
        """
        Validate a directory path for project initialization.

        Args:
            dir_path: The directory path to validate

        Returns:
            Error message if validation fails, None if valid
        """
        if not dir_path:
            return "Directory path cannot be empty"

        # Normalize and get absolute path
        try:
            norm_path = os.path.normpath(dir_path)
            abs_path = os.path.abspath(norm_path)
        except (OSError, ValueError) as e:
            return f"Invalid path format: {str(e)}"

        if not os.path.exists(abs_path):
            return f"Path does not exist: {abs_path}"

        if not os.path.isdir(abs_path):
            return f"Path is not a directory: {abs_path}"

        return None

    @staticmethod
    def validate_glob_pattern(pattern: str) -> Optional[str]:
        """
        Validate a glob pattern for file searching.

        Args:
            pattern: The glob pattern to validate

        Returns:
            Error message if validation fails, None if valid
        """
        if not pattern:
            return "Pattern cannot be empty"

        # Check for potentially dangerous patterns
        if pattern.startswith('/') or pattern.startswith('\\'):
            return "Pattern cannot start with path separator"

        # Test if the pattern is valid by trying to compile it
        try:
            # This will raise an exception if the pattern is malformed
            fnmatch.translate(pattern)
        except (ValueError, TypeError) as e:
            return f"Invalid glob pattern: {str(e)}"

        return None

    @staticmethod
    def validate_search_pattern(pattern: str, regex: bool = False) -> Optional[str]:
        """
        Validate a search pattern for code searching.

        Args:
            pattern: The search pattern to validate
            regex: Whether the pattern is a regex pattern

        Returns:
            Error message if validation fails, None if valid
        """
        if not isinstance(pattern, str):
            return f"Search pattern must be a string (got {type(pattern).__name__})"
        if not pattern:
            return "Search pattern cannot be empty"
        if not regex and not pattern.strip():
            return "Search pattern cannot be empty (whitespace only)"

        if regex:
            # Shared regex safety check (nested quantifiers / ambiguous
            # repeated alternations). Backend dialects like \p{L} or
            # lookbehind are allowed through so the selected tool can report
            # dialect errors; pure-Python basic search validates its own
            # pattern with re.compile.
            try:
                from ..search.base import (
                    is_safe_regex_pattern,
                    uses_backend_regex_syntax,
                )
            except Exception:  # pragma: no cover - defensive fallback
                is_safe_regex_pattern = None
                uses_backend_regex_syntax = None

            if is_safe_regex_pattern is None:
                try:
                    re.compile(pattern)
                except re.error as e:
                    return (
                        f"Invalid regex pattern: {str(e)}. "
                        "If you intended a literal search, pass regex=False."
                    )
                if re.search(r"\(\?[=!<].*\)[+*]", pattern):
                    return "Potentially dangerous regex pattern detected"
                return None

            try:
                re.compile(pattern)
            except re.error as e:
                if uses_backend_regex_syntax(pattern) and is_safe_regex_pattern(pattern):
                    return None
                return (
                    f"Invalid regex pattern: {str(e)}. "
                    "If you intended a literal search, pass regex=False."
                )

            if not is_safe_regex_pattern(pattern):
                return "Potentially dangerous regex pattern detected"

        return None

    @staticmethod
    def validate_pagination(start_index: int, max_results: Optional[int]) -> Optional[str]:
        """
        Validate pagination parameters for search queries.

        Args:
            start_index: The index of the first result to include.
            max_results: The maximum number of results to return.

        Returns:
            Error message if validation fails, None if valid.
        """
        if isinstance(start_index, bool) or not isinstance(start_index, int):
            return "start_index must be an integer"

        if start_index < 0:
            return "start_index cannot be negative"

        if max_results is None:
            return None

        if isinstance(max_results, bool) or not isinstance(max_results, int):
            return "max_results must be an integer when provided"

        if max_results <= 0:
            return "max_results must be greater than zero when provided"

        return None

    @staticmethod
    def validate_file_extensions(extensions: List[str]) -> Optional[str]:
        """
        Validate a list of file extensions.

        Args:
            extensions: List of file extensions to validate

        Returns:
            Error message if validation fails, None if valid
        """
        if not extensions:
            return "Extensions list cannot be empty"

        for ext in extensions:
            if not isinstance(ext, str):
                return "All extensions must be strings"

            if not ext.startswith('.'):
                return f"Extension '{ext}' must start with a dot"

            if len(ext) < 2:
                return f"Extension '{ext}' is too short"

        return None

    @staticmethod
    def sanitize_file_path(file_path: str) -> str:
        """
        Sanitize a file path by normalizing separators and removing dangerous elements.

        Args:
            file_path: The file path to sanitize

        Returns:
            Sanitized file path
        """
        if not file_path:
            return ""

        # Normalize path separators and structure
        sanitized = normalize_file_path(file_path)

        # Remove any leading slashes to ensure relative path
        sanitized = sanitized.lstrip('/')

        return sanitized
