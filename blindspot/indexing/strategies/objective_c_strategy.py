"""
Objective-C parsing strategy using regex patterns.
"""

import inspect
import os
import re
import threading
from typing import Dict, List, Tuple, Optional, Set
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo


# `[receiver selector...]` — receiver is `self`/`super`, a simple identifier,
# or a dot/arrow-separated access chain such as `self.inner` / `x.inner`.
_OBJC_SEND_RE = re.compile(
    r'\[\s*([A-Za-z_]\w*(?:\s*(?:\.|->)\s*[A-Za-z_]\w*)*)\s+([A-Za-z_]\w*)'
)
# Nested send: `[[receiver selector] outerSelector]` with an optional
# dot/arrow receiver chain on the inner send.
_OBJC_NESTED_SEND_RE = re.compile(
    r'\[\s*\[\s*([A-Za-z_]\w*(?:\s*(?:\.|->)\s*[A-Za-z_]\w*)*)\s+'
    r'([A-Za-z_]\w*)\s*\]\s*([A-Za-z_]\w*)'
)
# `Type *var` / `Type * var` local declarations.
_OBJC_VAR_RE = re.compile(r'\b([A-Z]\w*)\s*\*\s*([a-z_]\w*)\b')
# Method parameters: `- (void)run:(Wallet *)w`.
_OBJC_PARAM_RE = re.compile(r'\(\s*([A-Z]\w*)\s*\*\s*\)\s*([A-Za-z_]\w*)')
# Typed declaration used by @property and ivar parsing.
_OBJC_TYPED_NAME_RE = re.compile(r'\b([A-Z]\w*)\s*\*\s*([A-Za-z_]\w*)')
# Generic declarations: `NSArray<Wallet *> *wallets`. The element type is
# recorded as `NSArray<Wallet>` so collection access can be typed without
# guessing for unparameterized or non-generic properties.
_OBJC_GENERIC_VAR_RE = re.compile(
    r'\b([A-Z]\w*)\s*<\s*([A-Z]\w*)\s*\*?\s*>\s*\*\s*([A-Za-z_]\w*)\b'
)
_OBJC_GENERIC_IVAR_RE = re.compile(
    r'\b([A-Z]\w*)\s*<\s*([A-Z]\w*)\s*\*?\s*>\s*\*\s*([A-Za-z_]\w*)'
)
_COLLECTION_ELEMENT_SELECTORS: Set[str] = {"firstObject", "lastObject", "anyObject"}
_OBJC_TYPE_MODIFIERS_RE = re.compile(
    r'\b(?:nullable|nonnull|null_resettable|null_unspecified'
    r'|_Nullable|_Nonnull|_Null_unspecified|_Nullable_result'
    r'|__weak|__strong|__unsafe_unretained|__autoreleasing|__kindof'
    r'|__covariant|__contravariant|IBOutlet|IBInspectable|NS_ASSUME_NONNULL'
    r'|static|const|extern|volatile|__block|_Atomic)\b'
)
# Plain C function calls: `helper(x)`.
_C_CALL_RE = re.compile(r'\b([A-Za-z_]\w*)\s*\(')
_OBJC_CALL_BLACKLIST: Set[str] = {
    "if", "for", "while", "switch", "return", "sizeof", "typeof",
    "NSLog", "NSAssert", "NSLocalizedString", "instancetype",
}

# Header summaries keyed by (path, mtime_ns, size) so repeated cross-file
# property lookups during a build do not re-read or re-parse unchanged files.
_HEADER_SUMMARY_CACHE_LOCK = threading.Lock()
_HEADER_SUMMARY_CACHE: Dict[
    Tuple[str, int, int],
    Tuple[Dict[str, Dict[str, str]], List[str]],
] = {}
_HEADER_SUMMARY_CACHE_LIMIT = 2048


def _read_header_summary(
    path: str,
) -> Optional[Tuple[Dict[str, Dict[str, str]], List[str]]]:
    """Return ``(class_fields, import_paths)`` for a header, cached by mtime/size."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    with _HEADER_SUMMARY_CACHE_LOCK:
        cached = _HEADER_SUMMARY_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return None
    header_lines = content.splitlines()
    summary = (
        ObjectiveCParsingStrategy._collect_class_fields(header_lines),
        ObjectiveCParsingStrategy._parse_import_paths(header_lines),
    )
    with _HEADER_SUMMARY_CACHE_LOCK:
        if len(_HEADER_SUMMARY_CACHE) >= _HEADER_SUMMARY_CACHE_LIMIT:
            _HEADER_SUMMARY_CACHE.clear()
        _HEADER_SUMMARY_CACHE[key] = summary
    return summary


class ObjectiveCParsingStrategy(ParsingStrategy):
    """Objective-C parsing strategy using regex patterns."""

    def get_language_name(self) -> str:
        return "objective-c"

    def get_supported_extensions(self) -> List[str]:
        return ['.m', '.mm']

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Parse Objective-C file using regex patterns."""
        symbols = {}
        functions = []
        classes = []
        imports = []
        pending_calls: List[Tuple[str, str]] = []
        pending_set: Set[Tuple[str, str]] = set()
        function_ranges: List[Tuple[str, int, int]] = []

        lines = content.splitlines()
        class_fields = self._collect_class_fields(lines)
        class_fields = self._merge_imported_fields(file_path, lines, class_fields)
        method_returns = self._collect_method_returns(lines)
        current_class = None
        current_method: Optional[str] = None
        current_method_index: Optional[int] = None

        for i, line in enumerate(lines):
            line = line.strip()

            # Import statements
            if line.startswith('#import ') or line.startswith('#include '):
                import_match = re.search(r'#(?:import|include)\s+[<"]([^>"]+)[>"]', line)
                if import_match:
                    imports.append(import_match.group(1))

            # Interface declarations
            elif line.startswith('@interface '):
                interface_match = re.match(r'@interface\s+(\w+)', line)
                if interface_match:
                    class_name = interface_match.group(1)
                    current_class = class_name
                    symbol_id = self._create_symbol_id(file_path, class_name)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type="class",
                            file=file_path,
                            line=i + 1,
                            end_line=self._estimate_block_end(lines, i),
                        )
                        classes.append(class_name)

            # Implementation declarations: also a class definition when
            # there is no matching @interface in this file.
            elif line.startswith('@implementation '):
                impl_match = re.match(r'@implementation\s+(\w+)', line)
                if impl_match:
                    current_class = impl_match.group(1)
                    symbol_id = self._create_symbol_id(file_path, current_class)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type="class",
                            file=file_path,
                            line=i + 1,
                            end_line=self._estimate_block_end(lines, i),
                        )
                        classes.append(current_class)

            # Method definitions/declarations
            elif line.startswith(('- (', '+ (')):
                method_match = re.search(r'[+-]\s*\([^)]+\)\s*(\w+)', line)
                if method_match:
                    method_name = method_match.group(1)
                    full_name = f"{current_class}.{method_name}" if current_class else method_name
                    symbol_id = self._create_symbol_id(file_path, full_name)
                    if line.endswith(';'):
                        # Declaration only (`- (void)pay;`): never extends
                        # into the following implementation's bodies.
                        end_line = i + 1
                    else:
                        end_line = self._estimate_block_end(lines, i)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type="method",
                            file=file_path,
                            line=i + 1,
                            end_line=end_line,
                            signature=line,
                        )
                        functions.append(full_name)
                    current_method = symbol_id
                    current_method_index = i
                    function_ranges.append((symbol_id, i + 1, end_line))

            # C function definitions
            elif re.match(r'\w+.*\s+\w+\s*\([^)]*\)\s*\{?', line) and not line.startswith(('if', 'for', 'while')):
                func_match = re.search(r'\s(\w+)\s*\([^)]*\)', line)
                if func_match:
                    func_name = func_match.group(1)
                    symbol_id = self._create_symbol_id(file_path, func_name)
                    end_line = self._estimate_block_end(lines, i)
                    if symbol_id not in symbols:
                        symbols[symbol_id] = SymbolInfo(
                            type="function",
                            file=file_path,
                            line=i + 1,
                            end_line=end_line,
                            signature=line,
                        )
                        functions.append(func_name)
                    function_ranges.append((symbol_id, i + 1, end_line))

            # End of class
            elif line == '@end':
                current_class = None
                current_method = None
                current_method_index = None

        # Phase 2: cross-file pending calls from method/function bodies.
        for caller_id, start_line, end_line in function_ranges:
            var_types: Dict[str, str] = {}
            body_start = max(0, start_line - 1)
            body_end = min(len(lines), max(end_line, start_line))
            for i in range(body_start, body_end):
                raw = lines[i]
                stripped = raw.strip()
                if not stripped or stripped.startswith("//"):
                    continue
                for container, elem, var_name in _OBJC_GENERIC_VAR_RE.findall(stripped):
                    var_types[var_name] = f"{container}<{elem}>"
                for type_name, var_name in _OBJC_VAR_RE.findall(stripped):
                    var_types.setdefault(var_name, type_name)
                for type_name, var_name in _OBJC_PARAM_RE.findall(stripped):
                    var_types[var_name] = type_name
                for send in _OBJC_SEND_RE.finditer(stripped):
                    receiver, selector = send.group(1), send.group(2)
                    called = self._resolve_send(
                        receiver, selector, caller_id, var_types, class_fields
                    )
                    if called:
                        self._queue_call(pending_calls, pending_set, caller_id, called)
                for caller, called in self._resolve_nested_sends(
                    stripped,
                    caller_id,
                    var_types,
                    class_fields,
                    method_returns,
                ):
                    self._queue_call(pending_calls, pending_set, caller, called)
                if i == body_start:
                    # Skip the method's own declaration line for C-style calls.
                    continue
                for match in _C_CALL_RE.finditer(stripped):
                    called = match.group(1)
                    if called in _OBJC_CALL_BLACKLIST:
                        continue
                    # Skip message-send keywords like `[obj rateFor:2]`.
                    if match.start() > 0 and stripped[match.start() - 1] == '[':
                        continue
                    if match.start() > 0 and stripped[match.start() - 1].isspace():
                        prefix = stripped[:match.start()].rstrip()
                        if prefix.endswith("[") or re.search(r"\[\s*\w+$", prefix):
                            self._queue_call(pending_calls, pending_set, caller_id, called)
                            continue
                    if re.search(r"\[\s*\w+\s+$", stripped[:match.start()]):
                        self._queue_call(pending_calls, pending_set, caller_id, called)
                        continue
                    self._queue_call(pending_calls, pending_set, caller_id, called)

        file_info = FileInfo(
            language=self.get_language_name(),
            line_count=len(lines),
            symbols={"functions": functions, "classes": classes},
            imports=imports
        )
        if pending_calls:
            file_info.pending_calls = pending_calls

        return symbols, file_info

    @staticmethod
    def _queue_call(
        pending: List[Tuple[str, str]],
        seen: Set[Tuple[str, str]],
        caller: str,
        called: str,
    ) -> None:
        if not called:
            return
        key = (caller, called)
        if key not in seen:
            seen.add(key)
            pending.append(key)

    @staticmethod
    def _strip_generics(text: str) -> str:
        """Remove balanced `<...>` generic argument lists from a type."""
        out: List[str] = []
        depth = 0
        for ch in text:
            if ch == '<':
                depth += 1
            elif ch == '>':
                if depth:
                    depth -= 1
            elif depth == 0:
                out.append(ch)
        return ''.join(out)

    @classmethod
    def _parse_property(cls, line: str) -> List[Tuple[str, str]]:
        """Parse `@property (...) Type *name;` into ``(name, Type)`` pairs.

        Generic properties keep their element type as ``Container<Element>``
        (e.g. ``NSArray<Wallet *> *wallets`` -> ``("wallets", "NSArray<Wallet>")``).
        """
        rest = line[len('@property'):] if line.startswith('@property') else line
        # Drop the attribute list `(nonatomic, strong, nullable, ...)`.
        rest = re.sub(r'^\s*\([^)]*\)', ' ', rest)
        rest = _OBJC_TYPE_MODIFIERS_RE.sub(' ', rest)
        results: List[Tuple[str, str]] = []
        seen_names: Set[str] = set()
        for container, elem, name in _OBJC_GENERIC_IVAR_RE.findall(rest):
            if container in ("id", "void", "Class") or elem in ("id", "void", "Class"):
                continue
            if name not in seen_names:
                seen_names.add(name)
                results.append((name, f"{container}<{elem}>"))
        rest = cls._strip_generics(rest)
        for type_name, name in _OBJC_TYPED_NAME_RE.findall(rest):
            if type_name in ("id", "void", "Class") or name in seen_names:
                continue
            seen_names.add(name)
            results.append((name, type_name))
        return results

    @classmethod
    def _parse_typed_declarations(cls, line: str) -> List[Tuple[str, str]]:
        """Parse `Type *name` declarations (ivars) on a line."""
        results: List[Tuple[str, str]] = []
        seen_names: Set[str] = set()
        for container, elem, name in _OBJC_GENERIC_IVAR_RE.findall(line):
            if container in ("id", "void", "Class") or elem in ("id", "void", "Class"):
                continue
            if name not in seen_names:
                seen_names.add(name)
                results.append((name, f"{container}<{elem}>"))
        cleaned = cls._strip_generics(line)
        for type_name, name in _OBJC_TYPED_NAME_RE.findall(cleaned):
            if type_name in ("id", "void", "Class") or name in seen_names:
                continue
            seen_names.add(name)
            results.append((name, type_name))
        return results

    @classmethod
    def _collect_class_fields(cls, lines: List[str]) -> Dict[str, Dict[str, str]]:
        """Collect property and ivar types per class: ``Class -> field -> Type``."""
        fields: Dict[str, Dict[str, str]] = {}
        current_class: Optional[str] = None
        expect_ivar_block = False
        in_ivar_block = False
        ivar_depth = 0

        for raw in lines:
            line = raw.strip()
            if not line or line.startswith('//'):
                continue

            if line.startswith('@interface ') or line.startswith('@implementation '):
                header = re.match(r'@(?:interface|implementation)\s+(\w+)', line)
                if header:
                    current_class = header.group(1)
                    fields.setdefault(current_class, {})
                expect_ivar_block = True
                in_ivar_block = False
                ivar_depth = 0
                if '{' in line:
                    after_brace = line.split('{', 1)[1]
                    ivar_depth = line.count('{') - line.count('}')
                    for name, type_name in cls._parse_typed_declarations(after_brace):
                        fields[current_class].setdefault(name, type_name)
                    if ivar_depth > 0:
                        in_ivar_block = True
                    expect_ivar_block = False
                continue

            if line.startswith('@end'):
                current_class = None
                expect_ivar_block = False
                in_ivar_block = False
                ivar_depth = 0
                continue

            if current_class is None:
                continue

            if in_ivar_block:
                for name, type_name in cls._parse_typed_declarations(line):
                    fields[current_class].setdefault(name, type_name)
                ivar_depth += line.count('{') - line.count('}')
                if ivar_depth <= 0:
                    in_ivar_block = False
                continue

            if expect_ivar_block:
                expect_ivar_block = False
                if line.startswith('{'):
                    in_ivar_block = True
                    ivar_depth = line.count('{') - line.count('}')
                    for name, type_name in cls._parse_typed_declarations(
                        line.replace('{', ' ', 1)
                    ):
                        fields[current_class].setdefault(name, type_name)
                    if ivar_depth <= 0:
                        in_ivar_block = False
                    continue

            if line.startswith('@property'):
                for name, type_name in cls._parse_property(line):
                    fields[current_class][name] = type_name

        return fields

    @staticmethod
    def _project_root_hint() -> Optional[str]:
        """Best-effort project root when the strategy needs to read headers."""
        try:
            from ...request_context import get_request_project_path

            path = get_request_project_path()
            if path and os.path.isdir(path):
                return path
        except Exception:
            pass
        frame = None
        try:
            frame = inspect.currentframe()
            depth = 0
            while frame is not None and depth < 256:
                owner = frame.f_locals.get("self")
                if owner is not None and (
                    hasattr(owner, "strategy_factory")
                    or hasattr(owner, "index_builder")
                ):
                    candidate = getattr(owner, "project_path", None)
                    if isinstance(candidate, str) and os.path.isdir(candidate):
                        return candidate
                frame = frame.f_back
                depth += 1
        except Exception:
            pass
        finally:
            frame = None
        return None

    @staticmethod
    def _parse_import_paths(lines: List[str]) -> List[str]:
        paths = []
        for raw in lines:
            match = re.match(r'\s*#(?:import|include)\s*[<"]([^>"]+)[>"]', raw)
            if match:
                paths.append(match.group(1))
        return paths

    def _find_header(self, import_path: str, current_file: str, root: str) -> Optional[str]:
        base_dir = os.path.dirname(os.path.join(root, current_file))
        candidates = []
        if os.path.isabs(import_path):
            candidates.append(import_path)
        else:
            candidates.append(os.path.join(base_dir, import_path))
            candidates.append(os.path.join(root, import_path))
            candidates.append(os.path.join(base_dir, os.path.basename(import_path)))
            candidates.append(os.path.join(root, os.path.basename(import_path)))
        for candidate in candidates:
            candidate = os.path.normpath(candidate)
            if os.path.isfile(candidate):
                return candidate
        return None

    def _merge_imported_fields(
        self,
        file_path: str,
        lines: List[str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> Dict[str, Dict[str, str]]:
        """Read imported ObjC headers for property/ivar types of other classes."""
        root = self._project_root_hint()
        if not root:
            return class_fields
        merged: Dict[str, Dict[str, str]] = {
            cls: dict(fields) for cls, fields in class_fields.items()
        }
        seen_bases: Set[str] = set()
        pending = self._parse_import_paths(lines)
        visited_files: Set[str] = set()
        depth = 0
        while pending and depth < 4:
            next_pending: List[str] = []
            for import_path in pending:
                header = self._find_header(import_path, file_path, root)
                if not header or header in visited_files:
                    continue
                visited_files.add(header)
                summary = _read_header_summary(header)
                if summary is None:
                    continue
                header_fields, header_imports = summary
                for cls, fields in header_fields.items():
                    if cls in merged:
                        for name, type_name in fields.items():
                            merged[cls].setdefault(name, type_name)
                    else:
                        merged[cls] = dict(fields)
                for extra in header_imports:
                    if extra not in seen_bases:
                        seen_bases.add(extra)
                        next_pending.append(extra)
            pending = next_pending
            depth += 1
        return merged

    @classmethod
    def _parse_method_return_type(cls, line: str) -> Optional[str]:
        """Declared class return type of an ObjC method line, if any.

        ``- (Wallet *)self2;`` -> ``Wallet``. ``void``/``id``/primitives yield
        None so callers never guess a receiver type.
        """
        match = re.match(r'[+-]\s*\(\s*([A-Z]\w*)\s*\*?\s*\)', line.strip())
        if not match:
            return None
        type_name = match.group(1)
        if type_name in ("id", "void", "Class"):
            return None
        return type_name

    @classmethod
    def _collect_method_returns(cls, lines: List[str]) -> Dict[str, str]:
        """Map same-file ``Class.selector`` to its declared return type."""
        returns: Dict[str, str] = {}
        current_class: Optional[str] = None
        for raw in lines:
            line = raw.strip()
            if line.startswith('@interface ') or line.startswith('@implementation '):
                header = re.match(r'@(?:interface|implementation)\s+(\w+)', line)
                current_class = header.group(1) if header else current_class
                continue
            if line == '@end':
                current_class = None
                continue
            if current_class and line.startswith(('- (', '+ (')):
                name_match = re.search(r'[+-]\s*\([^)]*\)\s*(\w+)', line)
                ret_type = cls._parse_method_return_type(line)
                if name_match and ret_type:
                    returns[f"{current_class}.{name_match.group(1)}"] = ret_type
        return returns

    @staticmethod
    def _generic_parts(type_name: str) -> Optional[Tuple[str, str]]:
        """Split ``NSArray<Wallet>`` into ``("NSArray", "Wallet")``."""
        match = re.match(r'^([A-Z]\w*)<([A-Z]\w*)>$', type_name or "")
        if not match:
            return None
        return match.group(1), match.group(2)

    @staticmethod
    def _lookup_field(
        class_fields: Dict[str, Dict[str, str]],
        class_name: str,
        name: str,
    ) -> Optional[str]:
        fields = class_fields.get(class_name) or {}
        next_type = fields.get(name)
        if next_type is None:
            next_type = fields.get("_" + name)
        if next_type is None:
            stripped = name.lstrip("_")
            next_type = fields.get(stripped) or fields.get("_" + stripped)
        return next_type

    @classmethod
    def _resolve_receiver_type(
        cls,
        receiver: str,
        caller_id: str,
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> Optional[str]:
        """Resolve the static type of a receiver expression (dot/arrow chain).

        Returns None when any hop is unknown rather than guessing. For a
        generic collection type (``NSArray<Wallet>``) an element accessor
        such as ``firstObject`` yields the element type.
        """
        normalized = re.sub(r'\s*(?:->|\.)\s*', '.', receiver.strip())
        parts = normalized.split('.')
        if "super" in parts:
            return None

        owner = caller_id.split("::")[-1].split(".")[0]
        root = parts[0]
        if root == "self":
            current_type: Optional[str] = owner or None
        else:
            current_type = var_types.get(root)

        if len(parts) == 1:
            return current_type

        for part in parts[1:]:
            if not current_type:
                return None
            generic = cls._generic_parts(current_type)
            if generic and part in _COLLECTION_ELEMENT_SELECTORS:
                current_type = generic[1]
                continue
            next_type = cls._lookup_field(class_fields, current_type, part)
            if not next_type:
                return None
            current_type = next_type

        return current_type

    @classmethod
    def _resolve_inner_send_type(
        cls,
        receiver: str,
        selector: str,
        caller_id: str,
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
        method_returns: Dict[str, str],
    ) -> Optional[str]:
        """Type produced by an inner message send, or None when unknown.

        Handles declared method return types, property/getter selectors on
        the receiver class (including imported header properties), and
        element accessors on generic collection properties.
        """
        receiver_type = cls._resolve_receiver_type(
            receiver, caller_id, var_types, class_fields
        )
        if not receiver_type:
            return None
        generic = cls._generic_parts(receiver_type)
        if generic and selector in _COLLECTION_ELEMENT_SELECTORS:
            return generic[1]
        declared = method_returns.get(f"{receiver_type}.{selector}")
        if declared:
            return declared
        prop_type = cls._lookup_field(class_fields, receiver_type, selector)
        if prop_type:
            return prop_type
        return None

    @staticmethod
    def _resolve_nested_sends(
        line: str,
        caller_id: str,
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
        method_returns: Dict[str, str],
    ) -> List[Tuple[str, str]]:
        """Resolve nested sends whose receiver is another message send.

        ``[[w self2] pay]`` / ``[[self makeWallet] pay]`` / ``[[h wallet] pay]``:
        when the inner send's result type is known (declared method return,
        property type from the same file or an imported header, or a generic
        collection element accessor), the outer send qualifies as
        ``Type.pay``. Unknown selectors or unknown inner receivers yield
        nothing (no bare-name guess).
        """
        results: List[Tuple[str, str]] = []
        for match in _OBJC_NESTED_SEND_RE.finditer(line):
            inner_receiver, inner_selector, outer_selector = match.groups()
            result_type = ObjectiveCParsingStrategy._resolve_inner_send_type(
                inner_receiver,
                inner_selector,
                caller_id,
                var_types,
                class_fields,
                method_returns,
            )
            if not result_type:
                continue
            generic = ObjectiveCParsingStrategy._generic_parts(result_type)
            call_receiver_type = generic[0] if generic else result_type
            results.append((caller_id, f"{call_receiver_type}.{outer_selector}"))
        return results

    @classmethod
    def _resolve_send(
        cls,
        receiver: str,
        selector: str,
        caller_id: str,
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> Optional[str]:
        """Resolve a message send to ``Type.selector`` or a bare selector."""
        normalized = re.sub(r'\s*(?:->|\.)\s*', '.', receiver.strip())
        parts = normalized.split('.')
        root = parts[0]
        if root == "super" or "super" in parts:
            return None

        owner = caller_id.split("::")[-1].split(".")[0]

        if len(parts) == 1:
            if root == "self":
                return f"{owner}.{selector}" if owner else selector
            if root in var_types:
                type_name = var_types[root]
                generic = cls._generic_parts(type_name)
                return f"{generic[0] if generic else type_name}.{selector}"
            return selector

        # Dot chain: every hop must resolve, otherwise emit nothing rather
        # than a bare selector (which could suffix-match an unrelated symbol).
        current_type = cls._resolve_receiver_type(
            receiver, caller_id, var_types, class_fields
        )
        if not current_type:
            return None
        generic = cls._generic_parts(current_type)
        return f"{generic[0] if generic else current_type}.{selector}"

    def _estimate_block_end(self, lines: List[str], start_index: int) -> int:
        """Estimate the 1-based end line of a brace-delimited block."""
        depth = 0
        started = False
        for idx in range(start_index, len(lines)):
            text = lines[idx]
            # Ignore braces in line comments/strings crudely.
            text = re.sub(r'//.*$', '', text)
            text = re.sub(r'"(?:\\.|[^"\\])*"', '', text)
            opens = text.count('{')
            closes = text.count('}')
            if opens:
                started = True
            depth += opens - closes
            if started and depth <= 0:
                return idx + 1
        return min(len(lines), start_index + 1)

    def _analyze_objc_calls(self, content: str, symbols: Dict[str, SymbolInfo], file_path: str):
        """Analyze Objective-C method calls for relationships (legacy helper)."""
        lines = content.splitlines()
        current_function = None

        for i, line in enumerate(lines):
            line = line.strip()

            # Track current method context
            if line.startswith('- (') or line.startswith('+ ('):
                func_name = self._extract_objc_method_name(line)
                if func_name:
                    current_function = self._create_symbol_id(file_path, func_name)

            # Find method calls: [obj methodName] or functionName()
            if current_function and ('[' in line and ']' in line or ('(' in line and ')' in line)):
                called_functions = self._extract_objc_called_functions(line)
                for called_func in called_functions:
                    for symbol_id, symbol_info in symbols.items():
                        if called_func in symbol_id.split("::")[-1]:
                            if current_function not in symbol_info.called_by:
                                symbol_info.called_by.append(current_function)

    def _extract_objc_method_name(self, line: str) -> Optional[str]:
        """Extract method name from Objective-C method declaration."""
        try:
            match = re.search(r'[+-]\s*\([^)]*\)\s*(\w+)', line)
            if match:
                return match.group(1)
        except Exception:
            return None
        return None

    def _extract_objc_called_functions(self, line: str) -> List[str]:
        """Extract method names that are being called in this line."""
        called_functions = []
        patterns = [
            r'\[\s*\w+\s+(\w+)\s*[\]:]',
            r'(\w+)\s*\(',
        ]
        for pattern in patterns:
            matches = re.findall(pattern, line)
            called_functions.extend(matches)
        return called_functions
