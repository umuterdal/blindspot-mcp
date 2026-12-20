"""
Fallback parsing strategy for unsupported languages and file types.
"""

import os
import re
from typing import Dict, List, Optional, Set, Tuple
from .base_strategy import ParsingStrategy
from ..models import SymbolInfo, FileInfo
from ...adapters.language_syntax import get_language_syntax


# Swift stdlib / builtin free functions never in-repo chain candidates.
_SWIFT_BUILTIN_CALLS = frozenset({
    "print", "debugPrint", "dump", "stride", "zip", "min", "max", "abs",
    "fatalError", "precondition", "assert", "type", "withUnsafePointer",
    "withUnsafeMutablePointer", "unsafeBitCast", "numericCast",
})


class FallbackParsingStrategy(ParsingStrategy):
    """Fallback parser for unsupported languages and file types."""

    # Languages handled by the local regex extractor when no syntax adapter
    # exists (or when the adapter path produced no symbols).
    _REGEX_LANGUAGES = frozenset({"swift", "lua", "scala", "haskell", "shell"})

    _SHELL_FUNC_RE = re.compile(
        r"^\s*(?:function\s+)?([A-Za-z_][\w.:-]*)\s*(?:\(\s*\))?\s*\{"
    )
    _SHELL_FUNC_KEYWORD_RE = re.compile(
        r"^\s*function\s+([A-Za-z_][\w.:-]*)"
    )

    _SWIFT_MODIFIERS = (
        r"(?:(?:@\w+(?:\([^)]*\))?|public|private|internal|fileprivate|open|"
        r"final|static|class|override|mutating|nonmutating|convenience|"
        r"required|nonisolated|lazy|weak|unowned|indirect)\s+)*"
    )
    _SWIFT_TYPE_RE = re.compile(
        r"(?:^|[{};\n])\s*" + _SWIFT_MODIFIERS +
        r"(class|struct|enum|protocol|extension|actor)\s+"
        r"(?!func\b|var\b|let\b|subscript\b)([A-Za-z_]\w*)"
    )
    _SWIFT_FUNC_RE = re.compile(
        r"(?:^|[{};\n])\s*" + _SWIFT_MODIFIERS +
        r"func\s+([A-Za-z_]\w*)\s*(?:<[^>{}]*>)?\s*\("
    )
    _SWIFT_INIT_RE = re.compile(
        r"(?:^|[{};\n])\s*" + _SWIFT_MODIFIERS +
        r"(init)[?!]?\s*\("
    )
    _SWIFT_TYPE_MAP = {
        "class": "class",
        "actor": "class",
        "extension": "class",
        "struct": "struct",
        "enum": "enum",
        "protocol": "interface",
    }

    _LUA_FUNC_RE = re.compile(
        r"^\s*(?:local\s+)?function\s+"
        r"([A-Za-z_]\w*(?:\s*[.:]\s*[A-Za-z_]\w*)*)\s*\("
    )
    _LUA_ASSIGN_FUNC_RE = re.compile(
        r"^\s*(?:local\s+)?([A-Za-z_]\w*)"
        r"(?:\s*([.:])\s*([A-Za-z_]\w*))?\s*=\s*function\s*\("
    )
    _LUA_BLOCK_TOKEN_RE = re.compile(
        r"\b(function|if|for|while|do|repeat|end|until)\b"
    )

    _SCALA_TYPE_RE = re.compile(
        r"(?:^|[{};\n])\s*(?:(?:sealed|abstract|final|implicit|lazy|case|"
        r"private|protected|override)\s+)*"
        r"(class|object|trait|enum)\s+([A-Za-z_]\w*)"
    )
    _SCALA_DEF_RE = re.compile(
        r"(?:^|[{};\n])\s*(?:(?:override|private|protected|final|implicit|lazy|"
        r"abstract|sealed|case|@\w+(?:\([^)]*\))?)\s+)*def\s+([A-Za-z_]\w*)"
    )
    _SCALA_TYPE_MAP = {
        "class": "class",
        "object": "class",
        "trait": "trait",
        "enum": "enum",
    }

    _HASKELL_MODULE_RE = re.compile(r"^module\s+([A-Z][A-Za-z0-9_.']*)")
    _HASKELL_TYPE_RE = re.compile(
        r"^(data|newtype|type|class)\s+(?:family\s+)?"
        r"(?:[^=\n]*?=>\s*)?([A-Z][A-Za-z0-9_']*)"
    )
    _HASKELL_SIG_RE = re.compile(r"^([a-z_][A-Za-z0-9_']*)\s*::")
    _HASKELL_EQ_RE = re.compile(
        r"^([a-z_][A-Za-z0-9_']*)(?:\s+[^=\n]+?)?\s*(?<![=!<>/])=(?!=)"
    )
    _HASKELL_KEYWORDS = frozenset({
        "module", "import", "data", "newtype", "type", "class", "instance",
        "where", "let", "in", "do", "case", "of", "if", "then", "else",
        "infix", "infixl", "infixr", "foreign", "deriving", "default",
    })

    _CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
    _LUA_COLON_CALL_RE = re.compile(r"([A-Za-z_]\w*)\s*[:.]\s*([A-Za-z_]\w*)\s*\(")
    _LUA_CHAIN_CALL_RE = re.compile(
        r"\b([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)\s*\(\s*\)\s*"
        r"((?::\s*[A-Za-z_]\w*\s*\(\s*\)\s*)+)"
    )
    _LUA_LOCAL_CTOR_RE = re.compile(
        r"\b(?:local\s+)?([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*[:.]\s*new\s*\("
    )
    _LUA_SETMETATABLE_INDEX_RE = re.compile(
        r"\b(?:local\s+)?([A-Za-z_]\w*)\s*=\s*setmetatable\s*\([^)]*__index\s*=\s*([A-Za-z_]\w*)"
    )
    _LUA_REQUIRE_RE = re.compile(
        r"\blocal\s+([A-Za-z_]\w*)\s*=\s*require\s*\(?\s*(['\"])([^'\"\n]+)\2\s*\)?"
    )
    _LUA_LOCAL_ALIAS_RE = re.compile(
        r"^\s*local\s+([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*$", re.MULTILINE
    )
    _LUA_METATABLE_CTOR_RE = re.compile(
        r"setmetatable\s*\(\s*\{([^{}]*)\}\s*,[^{}]*__index\s*=\s*([A-Za-z_]\w*)"
    )
    _LUA_TABLE_FIELD_RE = re.compile(
        r"([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*(?:[:.]\s*new\s*\(|[.(])"
    )
    FILE_SCOPE_NAME = "__file_scope__"
    _CALL_KEYWORDS = frozenset({
        "if", "for", "while", "switch", "catch", "return", "func", "function",
        "init", "def", "class", "struct", "enum", "protocol", "extension",
        "let", "var", "guard", "else", "case", "new", "super", "self", "this",
        "print", "require", "import", "data", "type", "module", "where",
        "then", "elseif", "do", "end", "repeat", "until", "local", "match",
        "with", "try", "throw", "await", "async", "sizeof", "assert",
    })

    def __init__(self, language_name: str = "unknown"):
        self.language_name = language_name

    def get_language_name(self) -> str:
        return self.language_name

    def get_supported_extensions(self) -> List[str]:
        return []  # Fallback supports any extension

    def parse_file(self, file_path: str, content: str) -> Tuple[Dict[str, SymbolInfo], FileInfo]:
        """Best-effort parsing for languages without a specialized parser."""
        symbols = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        imports: List[str] = []
        exports: List[str] = []
        lines = content.splitlines()

        syntax = None
        try:
            syntax = get_language_syntax(self.language_name)
        except Exception:
            syntax = None

        # Shell keeps its dedicated regex extractor (brace-based end_line,
        # command-aware call edges); the syntax adapter only supplies usage
        # classification for symbol resolution.
        if syntax and syntax.name == self.language_name and self.language_name != "shell":
            imports = self._extract_imports(content, syntax)
            exports = self._extract_exports(content, syntax)

            for item in syntax.find_class_declarations(content):
                class_name = item.get("name")
                if not class_name:
                    continue
                symbol_id = self._create_symbol_id(file_path, class_name)
                symbols[symbol_id] = SymbolInfo(
                    type="class",
                    file=file_path,
                    line=int(item.get("line", 1)),
                    signature=self._extract_line(lines, int(item.get("line", 1))),
                )
                classes.append(class_name)

            for item in syntax.find_function_declarations(content):
                func_name = item.get("name")
                if not func_name:
                    continue
                symbol_id = self._create_symbol_id(file_path, func_name)
                symbol_type = "function"
                if symbol_id in symbols:
                    continue
                symbols[symbol_id] = SymbolInfo(
                    type=symbol_type,
                    file=file_path,
                    line=int(item.get("line", 1)),
                    signature=self._extract_line(lines, int(item.get("line", 1))),
                )
                functions.append(func_name)

        # Fallback within fallback: the syntax adapter above falls back to
        # JavaScript for unknown languages, so languages without an adapter
        # produce no symbols and need local regex extraction.
        pending_calls: List[Tuple[str, str]] = []
        if not symbols and self.language_name in self._REGEX_LANGUAGES:
            (
                regex_symbols,
                functions,
                classes,
                methods,
                regex_imports,
                pending_calls,
            ) = self._extract_regex_symbols(file_path, content, lines)
            symbols = regex_symbols
            imports = list(dict.fromkeys(list(imports) + list(regex_imports)))

        file_info = FileInfo(
            language=self.language_name,
            line_count=len(lines),
            symbols={"functions": functions, "classes": classes, "methods": methods},
            imports=imports,
            exports=exports,
        )
        if pending_calls:
            file_info.pending_calls = pending_calls

        # For document files (e.g. .md, .txt, .json), we can add a symbol representing the file itself
        if self.language_name in ['markdown', 'text', 'json', 'yaml', 'xml', 'config', 'css', 'html']:
            filename = os.path.basename(file_path)
            symbol_id = self._create_symbol_id(file_path, f"file:{filename}")
            symbols[symbol_id] = SymbolInfo(
                type="file",
                file=file_path,
                line=1,
                end_line=len(content.splitlines()),
                    signature=f"{self.language_name} file: {filename}"
            )

        return symbols, file_info

    # ── Local regex extraction for adapter-less languages ──────────

    def _extract_regex_symbols(
        self,
        file_path: str,
        content: str,
        lines: List[str],
    ) -> Tuple[
        Dict[str, SymbolInfo],
        List[str],
        List[str],
        List[str],
        List[str],
        List[Tuple[str, str]],
    ]:
        lang = self.language_name
        pending_calls: List[Tuple[str, str]] = []
        if lang == "swift":
            code_lines = self._code_lines(lines, ("//",))
            symbols, functions, classes, methods, ranges = self._extract_swift(
                file_path, lines, code_lines
            )
            scan_lines = code_lines
        elif lang == "lua":
            scan_lines = self._code_lines(lines, ("--",), block_comments=False)
            symbols, functions, classes, methods, ranges = self._extract_lua(
                file_path, lines, scan_lines
            )
            pending_calls, top_lua = self._collect_lua_calls(scan_lines, ranges, lines)
            if top_lua:
                top_id = self._create_symbol_id(file_path, self.FILE_SCOPE_NAME)
                symbols[top_id] = SymbolInfo(
                    type="module",
                    file=file_path,
                    line=1,
                    end_line=1,
                    signature=f"<file scope {file_path}>",
                )
                pending_calls.extend((top_id, called) for called in top_lua)
        elif lang == "scala":
            code_lines = self._code_lines(lines, ("//",))
            symbols, functions, classes, methods, ranges = self._extract_scala(
                file_path, lines, code_lines
            )
            scan_lines = code_lines
            pending_calls = self._collect_scala_calls(scan_lines, ranges)
        elif lang == "shell":
            scan_lines = self._code_lines(lines, ("#",), block_comments=False)
            symbols, functions, classes, methods, ranges = self._extract_shell(
                file_path, lines, scan_lines
            )
            pending_calls = self._collect_shell_calls(scan_lines, ranges)
            top_pending, has_top = self._collect_shell_toplevel_calls(scan_lines, ranges)
            if top_pending:
                top_id = self._create_symbol_id(file_path, self.FILE_SCOPE_NAME)
                symbols[top_id] = SymbolInfo(
                    type="module",
                    file=file_path,
                    line=1,
                    end_line=1,
                    signature=f"<file scope {file_path}>",
                )
                pending_calls.extend(
                    (top_id, called) for called in top_pending
                )
        else:  # haskell
            scan_lines = self._code_lines(lines, ("--",), block_comments=False)
            symbols, functions, classes, methods, ranges = self._extract_haskell(
                file_path, lines, scan_lines
            )
            pending_calls = self._collect_haskell_calls(
                scan_lines, ranges,
                qualified_aliases=self._haskell_qualified_aliases(content),
            )

        imports = self._extract_regex_imports(content)
        if not pending_calls:
            pending_calls = self._collect_pending_calls(scan_lines, ranges)
        if lang == "swift":
            # ``func total() { helper(tier) }`` and top-level code both call
            # free functions; collect inside function bodies first.
            pending_calls = self._collect_swift_calls(scan_lines, ranges)
            top_calls = self._collect_toplevel_calls(scan_lines, ranges)
            if top_calls:
                top_id = self._create_symbol_id(file_path, self.FILE_SCOPE_NAME)
                symbols[top_id] = SymbolInfo(
                    type="module",
                    file=file_path,
                    line=1,
                    end_line=1,
                    signature=f"<file scope {file_path}>",
                )
                pending_calls.extend((top_id, called) for called in top_calls)
        return symbols, functions, classes, methods, imports, pending_calls

    _SWIFT_MEMBER_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*(?:\?|!)?\s*\.\s*([A-Za-z_]\w*)\s*\(")
    _SWIFT_PARAM_TYPE_RE = re.compile(
        r"(?:\(|,)\s*(?:_\s+)?([A-Za-z_]\w*)\s*:\s*([A-Z][A-Za-z0-9_]*)\??"
    )
    _SWIFT_TYPED_VAR_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*(?::\s*([A-Z][A-Za-z0-9_]*)\??)?\s*=\s*([A-Z][A-Za-z0-9_]*)\s*[.(]"
    )
    _SWIFT_EXPLICIT_TYPED_VAR_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*:\s*([A-Z][A-Za-z0-9_]*)\??"
    )
    _SWIFT_GUARD_LET_RE = re.compile(
        r"\b(?:guard|if)\s+let\s+([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)"
    )
    # `if let w = x as? Wallet` / `guard let w = x as! Wallet` /
    # `case let w as Wallet:` — conditional cast binding.
    _SWIFT_CAST_BIND_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*"
        r"(?:=\s*[A-Za-z_]\w*\s+|\s)(?:as\?|as!|as)\s+"
        r"([A-Z][A-Za-z0-9_]*)"
    )
    _SWIFT_PLAIN_ALIAS_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*"
        r"(?!\s*(?:[.(]|as\b))"
    )
    _SWIFT_FACTORY_CALL_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*=\s*"
        r"(?:(?:try|await)\s+)*"
        r"(?:(self|[A-Za-z_]\w*)\s*\.\s*)?"
        r"([A-Za-z_]\w*)\s*\("
    )
    _SWIFT_CALL_CHAIN_RE = re.compile(
        r"(?<![\w.])(?:(self)\s*\.\s*)?([A-Za-z_]\w*)\s*\([^()]*\)\s*"
        r"(?:\?|!)?\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SWIFT_STATIC_CHAIN_RE = re.compile(
        r"(?<![\w.])([A-Z][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_]\w*)\s*\([^()]*\)\s*"
        r"(?:\?|!)?\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SWIFT_CLOSURE_CHAIN_RE = re.compile(
        r"(?<![\w.])([A-Za-z_]\w*)\s*(?:\?|!)?\s*\([^()]*\)\s*"
        r"(?:\?|!)?\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SWIFT_STORED_PROP_RE = re.compile(
        r"(?:^|[;{}\n])\s*" + _SWIFT_MODIFIERS +
        r"(?:let|var)\s+([A-Za-z_]\w*)\s*:\s*"
        r"([A-Z][A-Za-z0-9_]*)(?![A-Za-z0-9_<.])"
    )
    _SWIFT_PROPERTY_ALIAS_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*=\s*"
        r"(?:(self|[A-Za-z_]\w*)\s*(?:\?|!)?\s*\.\s*)"
        r"([A-Za-z_]\w*)\s*(?:\?|!)?(?![\w.(])"
    )
    # Dictionary-typed parameter: ``dict: [String: Wallet]``.
    _SWIFT_DICT_PARAM_RE = re.compile(
        r"(?:\(|,)\s*(?:_\s+)?([A-Za-z_]\w*)\s*:\s*"
        r"\[[^\]]*:\s*([A-Z][A-Za-z0-9_]*)\s*\]"
    )
    # ``let w = dict["a"]`` / ``if let w = dict["a"]``.
    _SWIFT_SUBSCRIPT_BIND_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*=\s*"
        r"([A-Za-z_]\w*)\s*\[[^\]]*\]"
    )
    # ``typealias W = Wallet`` (simple same-file alias).
    _SWIFT_TYPEALIAS_RE = re.compile(
        r"\btypealias\s+([A-Za-z_]\w*)\s*=\s*([A-Z][A-Za-z0-9_]*)\b"
    )
    # ``func go<T: Wallet>(t: T)``: generic parameter bound to a class.
    _SWIFT_GENERIC_BOUND_RE = re.compile(
        r"\b(?:func|init)\s+[A-Za-z_]\w*\s*<([^>{}]*)>"
    )
    _SWIFT_TEMPLATE_PARAM_RE = re.compile(
        r"\b([A-Z][A-Za-z0-9_]*)\s*:\s*([A-Z][A-Za-z0-9_]*)"
    )
    # ``case .active(let w)`` / ``case let .active(w)`` enum case binding.
    _SWIFT_ENUM_CASE_BIND_RE = re.compile(
        r"\bcase\s+(?:let\s+)?\.([A-Za-z_]\w*)\s*\(\s*(?:let\s+|var\s+)?"
        r"([A-Za-z_]\w*)\s*[,)]"
    )
    # ``enum State { case active(Wallet) }`` associated value type.
    _SWIFT_ENUM_CASE_DECL_RE = re.compile(
        r"\bcase\s+([A-Za-z_]\w*)\s*\(\s*(?:let\s+)?([A-Z][A-Za-z0-9_]*)"
    )
    # Array-typed parameter / local: ``xs: [Wallet]``.
    _SWIFT_ARRAY_PARAM_RE = re.compile(
        r"(?:\(|,)\s*(?:_\s+)?([A-Za-z_]\w*)\s*:\s*"
        r"\[\s*([A-Z][A-Za-z0-9_]*)\??\s*\]"
    )
    _SWIFT_ARRAY_TYPED_VAR_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*:\s*"
        r"\[\s*([A-Z][A-Za-z0-9_]*)\??\s*\]"
    )
    _SWIFT_ARRAY_ALIAS_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*(?::\s*([A-Z][A-Za-z0-9_]*)\??)?"
        r"\s*=\s*([A-Za-z_]\w*)\s*(?:\.\s*(?:first|last)\b|\[)"
    )
    _SWIFT_ARRAY_ACCESSOR_CALL_RE = re.compile(
        r"\b([A-Za-z_]\w*)\s*(?:\.\s*(?:first|last)\s*(?:\?|!)?|\[[^\]]*\]\s*(?:\?|!)?)"
        r"\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SWIFT_ARRAY_FOR_RE = re.compile(
        r"\bfor\s+([A-Za-z_]\w*)\s+in\s+([A-Za-z_]\w*)(?:\s*\.\s*\w+\s*\(\s*\))?\b"
    )
    _SWIFT_ARRAY_CLOSURE_RE = re.compile(
        r"\b([A-Za-z_]\w*)\s*\.\s*(?:forEach|map|compactMap|flatMap|filter)"
        r"\s*\{\s*(?:([A-Za-z_]\w*)\s+in\b)?"
    )
    _SWIFT_DOLLAR0_CALL_RE = re.compile(
        r"\$0\s*(?:\?|!)?\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    # Typed closure literal: ``let f: (Wallet) -> Void = { w in ... }``.
    _SWIFT_TYPED_CLOSURE_RE = re.compile(
        r"\b(?:let|var)\s+([A-Za-z_]\w*)\s*:\s*"
        r"\(\s*([A-Z][A-Za-z0-9_]*)\s*(?:,[^)]*)?\)\s*"
        r"(?:async\s+)?(?:throws\s+)?->[^=]*=\s*\{\s*"
        r"([A-Za-z_]\w*)\s+(?:in\b|->)"
    )

    def _swift_header_text(
        self,
        code_lines: List[str],
        start_line: int,
        end_line: int,
    ) -> str:
        """Join a Swift ``func`` header from its start line up to ``{``."""
        idx = max(0, start_line - 1)
        limit = min(len(code_lines), max(end_line, start_line) + 1, idx + 8)
        chunks: List[str] = []
        for probe in range(idx, limit):
            line = code_lines[probe]
            if probe > idx:
                stripped = line.strip()
                if re.match(
                    r"^(?:@\w+(?:\([^)]*\))?\s+)?"
                    r"(?:(?:public|private|internal|fileprivate|open|final|"
                    r"static|class|override|mutating|nonmutating|convenience|"
                    r"required|nonisolated|lazy|weak|unowned|indirect)\s+)*"
                    r"(?:func|init|class|struct|enum|protocol|extension|"
                    r"actor|let|var|guard|return|})\b",
                    stripped,
                ):
                    break
            chunks.append(line)
            if "{" in line:
                break
        return " ".join(chunks)

    def _swift_declared_types(self, code_lines: List[str]) -> Set[str]:
        """Same-file type names with a single, non-conflicting declaration."""
        decls: Dict[str, List[str]] = {}
        for match in self._SWIFT_TYPE_RE.finditer("\n".join(code_lines)):
            kind, name = match.group(1), match.group(2)
            if kind == "extension":
                continue
            decls.setdefault(name, []).append(kind)
        return {name for name, kinds in decls.items() if len(kinds) == 1}

    def _swift_type_aliases(self, code_lines: List[str]) -> Dict[str, str]:
        """Same-file ``typealias W = Wallet`` pairs (conflicting dropped)."""
        aliases: Dict[str, str] = {}
        conflicts: Set[str] = set()
        for match in self._SWIFT_TYPEALIAS_RE.finditer("\n".join(code_lines)):
            name, target = match.group(1), match.group(2)
            if name in conflicts:
                continue
            if name in aliases and aliases[name] != target:
                aliases.pop(name, None)
                conflicts.add(name)
                continue
            aliases[name] = target
        return aliases

    @staticmethod
    def _swift_enum_payloads(text: str) -> Dict[str, str]:
        """Map ``case active(Wallet)`` -> ``active: Wallet`` (unique only)."""
        payloads: Dict[str, Optional[str]] = {}
        for match in FallbackParsingStrategy._SWIFT_ENUM_CASE_DECL_RE.finditer(text):
            case_name, payload = match.group(1), match.group(2)
            if case_name in payloads and payloads[case_name] != payload:
                payloads[case_name] = None
            else:
                payloads.setdefault(case_name, payload)
        return {k: v for k, v in payloads.items() if v}

    @staticmethod
    def _swift_header_generic_bounds(header: str) -> Dict[str, str]:
        """``func go<T: Wallet>(...)`` -> ``{"T": "Wallet"}``."""
        bounds: Dict[str, str] = {}
        match = FallbackParsingStrategy._SWIFT_GENERIC_BOUND_RE.search(header)
        if not match:
            return bounds
        for inner in FallbackParsingStrategy._SWIFT_TEMPLATE_PARAM_RE.finditer(
            match.group(1)
        ):
            bounds[inner.group(1)] = inner.group(2)
        return bounds

    def _swift_parse_stored_properties(self, body: str) -> Dict[str, str]:
        """Parse top-level ``let``/``var name: Type`` stored properties."""
        depths: List[int] = []
        depth = 0
        for char in body:
            depths.append(depth)
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
        props: Dict[str, str] = {}
        conflicts: Set[str] = set()
        for match in self._SWIFT_STORED_PROP_RE.finditer(body):
            name, prop_type = match.group(1), match.group(2)
            pos = match.start(1)
            if pos >= len(depths) or depths[pos] != 1:
                continue
            rest = body[match.end():]
            stop = len(rest)
            for index, char in enumerate(rest):
                if char in "\n;}":
                    stop = index
                    break
            tail = rest[:stop].strip()
            # Computed properties and observers open a brace after the type.
            if tail.startswith("{"):
                continue
            if name in conflicts:
                continue
            existing = props.get(name)
            if existing and existing != prop_type:
                props.pop(name, None)
                conflicts.add(name)
                continue
            props[name] = prop_type
        return props

    def _swift_stored_properties(
        self,
        code_lines: List[str],
    ) -> Tuple[Dict[str, Dict[str, str]], Set[str]]:
        """Return stored property types per Swift type and conflicting names.

        Only ``struct``/``class``/``actor`` bodies declared once in this file
        are trusted; computed properties and closure types are skipped.
        """
        cleaned = "\n".join(code_lines)
        decls: Dict[str, List[str]] = {}
        matches: List[Tuple[str, str, int]] = []
        for match in self._SWIFT_TYPE_RE.finditer(cleaned):
            kind, name = match.group(1), match.group(2)
            if kind == "extension":
                continue
            decls.setdefault(name, []).append(kind)
            line = self._pos_to_line(cleaned, match.start(2))
            matches.append((kind, name, line))
        conflicting = {
            name for name, kinds in decls.items() if len(kinds) != 1
        }
        safe_names = {
            name for name, kinds in decls.items() if len(kinds) == 1
        }
        properties: Dict[str, Dict[str, str]] = {}
        for kind, name, line in matches:
            if kind not in ("struct", "class", "actor") or name not in safe_names:
                continue
            body_line = self._find_brace_body_line(
                code_lines, line - 1, is_type=True
            )
            if body_line is None:
                continue
            end_line = self._estimate_brace_end(code_lines, body_line)
            body = "\n".join(code_lines[body_line:end_line])
            props = self._swift_parse_stored_properties(body)
            if props:
                properties[name] = props
        return properties, conflicting

    @staticmethod
    def _swift_property_type(
        properties: Dict[str, Dict[str, str]],
        conflicting: Set[str],
        owner_type: Optional[str],
        prop_name: str,
    ) -> Optional[str]:
        if not owner_type or owner_type in conflicting:
            return None
        props = properties.get(owner_type)
        if not props:
            return None
        prop_type = props.get(prop_name)
        if not prop_type or prop_type in conflicting:
            return None
        return prop_type

    @staticmethod
    def _swift_closure_return_type(type_text: str) -> Optional[str]:
        """Return the ``Wallet`` in a closure type, or None if not simple."""
        text = type_text.strip()
        while True:
            stripped = text
            while stripped.endswith(("?", "!")):
                stripped = stripped[:-1].rstrip()
            if not stripped.startswith("("):
                text = stripped
                break
            depth = 0
            end = None
            for pos, char in enumerate(stripped):
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        end = pos
                        break
            if end != len(stripped) - 1:
                text = stripped
                break
            text = stripped[1:-1].strip()
        depth = 0
        arrow = None
        for pos in range(len(text) - 1):
            char = text[pos]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "-" and text[pos + 1] == ">" and depth == 0:
                arrow = pos
                break
        if arrow is None:
            return None
        ret_part = text[arrow + 2:].strip()
        match = re.fullmatch(r"([A-Za-z_]\w*)\s*[?!]?\s*", ret_part)
        if not match:
            return None
        ret = match.group(1)
        if not ret[:1].isupper():
            return None
        return ret

    def _swift_closure_param_types(self, header: str) -> Dict[str, Optional[str]]:
        """Map closure-typed parameter names to their closure return type.

        Handles ``make: () -> Wallet``, ``@escaping`` / ``@Sendable (Int)
        async throws -> Wallet?`` and optional closures ``((Int) -> Wallet)?``.
        Names with unknown, tuple or array return types map to ``None`` so
        callers neither guess nor fall back to a same-named function.
        """
        match = re.search(r"\bfunc\s+[A-Za-z_]\w*\s*(?:<[^>{}]*>)?\s*\(", header)
        if not match:
            return {}
        start = match.end() - 1
        depth = 0
        end = None
        for pos in range(start, len(header)):
            char = header[pos]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = pos
                    break
        if end is None:
            return {}
        params_text = header[start + 1:end]
        chunks: List[str] = []
        chunk_start = 0
        depth = 0
        for pos, char in enumerate(params_text):
            if char in "([":
                depth += 1
            elif char in ")]":
                depth -= 1
            elif char == "," and depth == 0:
                chunks.append(params_text[chunk_start:pos])
                chunk_start = pos + 1
        chunks.append(params_text[chunk_start:])
        types: Dict[str, Optional[str]] = {}
        conflicts: Set[str] = set()
        for chunk in chunks:
            colon = chunk.find(":")
            if colon < 0:
                continue
            name_ids = re.findall(r"[A-Za-z_]\w*", chunk[:colon])
            if not name_ids:
                continue
            name = name_ids[-1]
            if name == "_" or name in conflicts:
                continue
            type_text = chunk[colon + 1:].split("=", 1)[0].strip()
            if "->" not in type_text:
                continue
            ret = self._swift_closure_return_type(type_text)
            if name in types and types[name] != ret:
                types.pop(name)
                conflicts.add(name)
                continue
            types[name] = ret
        return types

    def _collect_swift_return_types(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Collect same-file Swift ``func`` return types from headers.

        Returns ``(by_name, by_canonical)``: unqualified function name and
        ``Owner.name`` -> return type. Names declared with conflicting or
        non-returning signatures are dropped so callers do not guess.
        """
        by_name_sets: Dict[str, Set[Optional[str]]] = {}
        by_canonical: Dict[str, str] = {}
        for _symbol_id, start_line, end_line, short_name in ranges:
            own_name = short_name.split(".")[-1] if short_name else ""
            if not own_name or own_name == "init":
                continue
            header = self._swift_header_text(code_lines, start_line, end_line)
            ret = self._swift_header_return_type(header, own_name)
            by_name_sets.setdefault(own_name, set()).add(ret)
            if short_name not in by_canonical or by_canonical[short_name] == ret:
                by_canonical[short_name] = ret or ""
            else:
                by_canonical[short_name] = ""
        by_name: Dict[str, str] = {}
        for name, rets in by_name_sets.items():
            if len(rets) == 1:
                only = next(iter(rets))
                if only:
                    by_name[name] = only
        return (
            by_name,
            {key: value for key, value in by_canonical.items() if value},
        )

    def _swift_header_return_type(
        self,
        header: str,
        func_name: str,
    ) -> Optional[str]:
        """Extract ``-> Type`` from a ``func`` header; arrays/tuples skipped."""
        match = re.search(
            r"\bfunc\s+" + re.escape(func_name) + r"\s*(?:<[^>{}]*>)?\s*\(",
            header,
        )
        if not match:
            return None
        start = match.end() - 1
        depth = 0
        end = None
        for pos in range(start, len(header)):
            char = header[pos]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
        if end is None:
            return None
        rest = header[end:]
        if "{" in rest:
            rest = rest.split("{", 1)[0]
        if re.match(r"\s*->\s*[\[(]", rest):
            return None
        arrow = re.search(r"->\s*([A-Za-z_]\w*)\s*[?!]?", rest)
        if not arrow:
            return None
        ret = arrow.group(1)
        if not ret[:1].isupper():
            return None
        return ret

    def _swift_chain_candidate(self, callee: str) -> bool:
        """Whether an unresolved lower-case ``callee()`` may be a cross-file
        function whose return type the builder can read from its signature."""
        if not callee or callee in self._CALL_KEYWORDS or callee in _SWIFT_BUILTIN_CALLS:
            return False
        if callee[:1].isupper():
            return False
        return True

    def _swift_receiver_type(
        self,
        name: str,
        var_types: Dict[str, str],
        own_class: Optional[str],
        stored_properties: Dict[str, Dict[str, str]],
        property_conflicts: Set[str],
    ) -> Optional[str]:
        """Type of a Swift receiver name: local var, ``self`` or own stored
        property (implicit ``self.``)."""
        if name == "self":
            return own_class
        typed = var_types.get(name)
        if typed:
            return typed
        if own_class:
            return self._swift_property_type(
                stored_properties, property_conflicts, own_class, name
            )
        return None

    def _collect_swift_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> List[Tuple[str, str]]:
        """Collect calls inside Swift function/method bodies.

        Receiver-qualified calls (``p.price()``) are typed from formal
        parameters (``p: Pricer``) or initializers (``let m = Money()``) so
        they resolve to ``Pricer.price`` / ``Money.price`` instead of a bare
        member name that suffix-matches every same-named method.
        """
        pending: List[Tuple[str, str]] = []
        seen = set()
        # Class inheritance (`class Sub: Wallet`) and declared methods per
        # class for `self.m()` / `super.m()` / in-class bare calls.
        parents: Dict[str, str] = {}
        class_methods: Dict[str, Set[str]] = {}
        for line in code_lines:
            cm = re.match(r'\s*(?:final\s+)?class\s+([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)', line)
            if cm:
                parents.setdefault(cm.group(1), cm.group(2))
        for _sid, _start, _end, short_name in ranges:
            if "." in short_name:
                cls, meth = short_name.split(".", 1)
                class_methods.setdefault(cls, set()).add(meth)
        func_returns, method_returns = self._collect_swift_return_types(
            code_lines, ranges
        )
        declared_types = self._swift_declared_types(code_lines)
        type_aliases = self._swift_type_aliases(code_lines)
        enum_payloads = self._swift_enum_payloads("\n".join(code_lines))
        stored_properties, property_conflicts = self._swift_stored_properties(
            code_lines
        )
        for symbol_id, start_line, end_line, short_name in ranges:
            own_name = short_name.split(".")[-1] if short_name else ""
            own_class = short_name.split(".", 1)[0] if "." in short_name else None
            body_start = max(0, start_line - 1)
            body_end = min(len(code_lines), max(end_line, start_line))
            var_types: Dict[str, str] = {}
            for param_match in self._SWIFT_PARAM_TYPE_RE.finditer(code_lines[body_start]):
                var_types[param_match.group(1)] = param_match.group(2)
            dict_params: Dict[str, str] = {}
            for dict_match in self._SWIFT_DICT_PARAM_RE.finditer(code_lines[body_start]):
                dict_params[dict_match.group(1)] = dict_match.group(2)
            array_elements: Dict[str, str] = {}
            for arr_match in self._SWIFT_ARRAY_PARAM_RE.finditer(
                code_lines[body_start]
            ):
                array_elements[arr_match.group(1)] = arr_match.group(2)
            header = self._swift_header_text(code_lines, start_line, end_line)
            generic_bounds = self._swift_header_generic_bounds(header)
            if generic_bounds:
                for gname, bound in generic_bounds.items():
                    if bound in declared_types:
                        var_types[gname] = bound
                        for vname, vtype in list(var_types.items()):
                            if vtype == gname:
                                var_types[vname] = bound
            if type_aliases:
                for vname, vtype in list(var_types.items()):
                    if vtype in type_aliases and type_aliases[vtype] in declared_types:
                        var_types[vname] = type_aliases[vtype]
            closure_params: Dict[str, Optional[str]] = {}
            for name, ret in self._swift_closure_param_types(header).items():
                # Only bind to a type declared once in this file; unknown,
                # conflicting, tuple and array return types stay unbound.
                closure_params[name] = ret if ret in declared_types else None
            brace_depth = 0
            scoped_restore: List[Tuple[str, Optional[str], int]] = []
            array_scoped: List[str] = []
            closure_array_scoped: List[str] = []
            for index in range(body_start, body_end):
                line = code_lines[index]
                depth_before = brace_depth
                brace_depth += line.count("{") - line.count("}")
                if brace_depth < depth_before:
                    while scoped_restore and scoped_restore[-1][2] >= brace_depth:
                        name, prev, _d = scoped_restore.pop()
                        if prev is None:
                            var_types.pop(name, None)
                        else:
                            var_types[name] = prev
                for typed in self._SWIFT_EXPLICIT_TYPED_VAR_RE.finditer(line):
                    var_types[typed.group(1)] = typed.group(2)
                for arr_typed in self._SWIFT_ARRAY_TYPED_VAR_RE.finditer(line):
                    elem = arr_typed.group(2)
                    array_elements[arr_typed.group(1)] = elem
                    array_scoped.append(arr_typed.group(1))
                for arr_alias in self._SWIFT_ARRAY_ALIAS_RE.finditer(line):
                    elem = arr_alias.group(2) or array_elements.get(arr_alias.group(3))
                    if elem:
                        prev = var_types.get(arr_alias.group(1))
                        scoped_restore.append((arr_alias.group(1), prev, depth_before))
                        var_types[arr_alias.group(1)] = elem
                for arr_for in self._SWIFT_ARRAY_FOR_RE.finditer(line):
                    elem = array_elements.get(arr_for.group(2))
                    if elem:
                        prev = var_types.get(arr_for.group(1))
                        scoped_restore.append((arr_for.group(1), prev, depth_before))
                        var_types[arr_for.group(1)] = elem
                for arr_closure in self._SWIFT_ARRAY_CLOSURE_RE.finditer(line):
                    elem = array_elements.get(arr_closure.group(1))
                    if not elem:
                        continue
                    param = arr_closure.group(2)
                    if param:
                        prev = var_types.get(param)
                        scoped_restore.append((param, prev, depth_before))
                        var_types[param] = elem
                    closure_array_scoped.append((arr_closure.group(1), elem))
                for typed in self._SWIFT_TYPED_VAR_RE.finditer(line):
                    vtype = typed.group(2) or typed.group(3)
                    var_types[typed.group(1)] = vtype
                for guard in self._SWIFT_GUARD_LET_RE.finditer(line):
                    source_type = var_types.get(guard.group(2))
                    if source_type:
                        var_types[guard.group(1)] = source_type
                for cast in self._SWIFT_CAST_BIND_RE.finditer(line):
                    if cast.group(2) in declared_types:
                        var_types[cast.group(1)] = cast.group(2)
                for plain in self._SWIFT_PLAIN_ALIAS_RE.finditer(line):
                    source_type = var_types.get(plain.group(2))
                    if source_type:
                        var_types[plain.group(1)] = source_type
                for sub_bind in self._SWIFT_SUBSCRIPT_BIND_RE.finditer(line):
                    source_type = dict_params.get(sub_bind.group(2))
                    if source_type:
                        var_types[sub_bind.group(1)] = source_type
                for typed_closure in self._SWIFT_TYPED_CLOSURE_RE.finditer(line):
                    param = typed_closure.group(3)
                    ann_type = typed_closure.group(2)
                    if ann_type in declared_types:
                        var_types[param] = ann_type
                for alias in self._SWIFT_PROPERTY_ALIAS_RE.finditer(line):
                    var, recv, prop = (
                        alias.group(1),
                        alias.group(2),
                        alias.group(3),
                    )
                    recv_type = self._swift_receiver_type(
                        recv,
                        var_types,
                        own_class,
                        stored_properties,
                        property_conflicts,
                    )
                    prop_type = self._swift_property_type(
                        stored_properties,
                        property_conflicts,
                        recv_type,
                        prop,
                    )
                    if prop_type:
                        var_types[var] = prop_type
                for factory in self._SWIFT_FACTORY_CALL_RE.finditer(line):
                    var, recv, callee = (
                        factory.group(1),
                        factory.group(2),
                        factory.group(3),
                    )
                    callee_type = None
                    if recv:
                        if recv == "self" and own_class:
                            callee_type = method_returns.get(
                                f"{own_class}.{callee}"
                            )
                        else:
                            recv_type = var_types.get(recv)
                            if not recv_type and recv in declared_types:
                                # ``let w = Factory.make()``: static factory.
                                recv_type = recv
                            if recv_type:
                                callee_type = method_returns.get(
                                    f"{recv_type}.{callee}"
                                )
                    elif callee in closure_params:
                        callee_type = closure_params[callee]
                    else:
                        callee_type = func_returns.get(callee)
                        if (
                            callee_type is None
                            and callee not in closure_params
                            and self._swift_chain_candidate(callee)
                        ):
                            var_types[var] = f"__chain__:{callee}"
                            continue
                    if callee_type:
                        var_types[var] = callee_type
                if index == body_start and "func " in line:
                    line = line.split("{", 1)[1] if "{" in line else ""
                spans = []
                # ``typealias W = Wallet``: typed vars using the alias.
                if type_aliases:
                    for alias_name, target in type_aliases.items():
                        if target in declared_types and alias_name in var_types and var_types[alias_name] == alias_name:
                            var_types[alias_name] = target
                    for vname in list(var_types.keys()):
                        vtype = var_types[vname]
                        if vtype in type_aliases and type_aliases[vtype] in declared_types:
                            var_types[vname] = type_aliases[vtype]
                # ``case let .active(w)`` / ``if case .active(let w) = s``:
                # bind the associated value from the enum case declaration.
                if enum_payloads:
                    for case_bind in self._SWIFT_ENUM_CASE_BIND_RE.finditer(line):
                        payload_type = enum_payloads.get(case_bind.group(1))
                        if payload_type and payload_type in declared_types:
                            var_types[case_bind.group(2)] = payload_type
                # ``xs.first?.pay()`` / ``xs[0].pay()``: element receiver.
                for acc in self._SWIFT_ARRAY_ACCESSOR_CALL_RE.finditer(line):
                    elem = array_elements.get(acc.group(1))
                    if not elem:
                        continue
                    spans.append(acc.span())
                    key = (symbol_id, f"{elem}.{acc.group(2)}")
                    if key not in seen:
                        seen.add(key)
                        pending.append(key)
                        if len(pending) >= 500:
                            return pending
                # ``xs.forEach { $0.pay() }``: shorthand closure argument.
                for closure_recv, elem in closure_array_scoped:
                    if not re.search(
                        r"\b" + re.escape(closure_recv) + r"\s*\.\s*"
                        r"(?:forEach|map|compactMap|flatMap|filter)", line
                    ):
                        continue
                    for dollar in self._SWIFT_DOLLAR0_CALL_RE.finditer(line):
                        spans.append(dollar.span())
                        key = (symbol_id, f"{elem}.{dollar.group(1)}")
                        if key not in seen:
                            seen.add(key)
                            pending.append(key)
                            if len(pending) >= 500:
                                return pending
                for chain in self._SWIFT_CLOSURE_CHAIN_RE.finditer(line):
                    name, member = chain.group(1), chain.group(2)
                    if name not in closure_params:
                        continue
                    spans.append(chain.span())
                    closure_type = closure_params[name]
                    if not closure_type:
                        continue
                    key = (symbol_id, f"{closure_type}.{member}")
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
                for name in closure_params:
                    for call in re.finditer(
                        r"(?<![\w.])" + re.escape(name) + r"\s*(?:\?|!)?\s*\(",
                        line,
                    ):
                        spans.append(call.span())
                for call_chain in self._SWIFT_CALL_CHAIN_RE.finditer(line):
                    owner_name = call_chain.group(1)
                    callee = call_chain.group(2)
                    member = call_chain.group(3)
                    spans.append(call_chain.span())
                    callee_type = None
                    if owner_name == "self" and own_class:
                        callee_type = method_returns.get(f"{own_class}.{callee}")
                    elif owner_name:
                        owner_type = self._swift_receiver_type(
                            owner_name,
                            var_types,
                            own_class,
                            stored_properties,
                            property_conflicts,
                        )
                        if not owner_type and owner_name in declared_types:
                            # ``Factory.make().pay()``: static method on a
                            # same-file type.
                            owner_type = owner_name
                        if owner_type:
                            callee_type = method_returns.get(
                                f"{owner_type}.{callee}"
                            )
                    elif callee in closure_params:
                        callee_type = closure_params[callee]
                    else:
                        if callee not in func_returns and self._swift_chain_candidate(callee):
                            # Cross-file `make().pay()`: defer to the builder
                            # return-type chain (`__chain__:make|pay`).
                            key = (symbol_id, f"__chain__:{callee}|{member}")
                            if key not in seen:
                                seen.add(key)
                                pending.append(key)
                            continue
                        callee_type = func_returns.get(callee)
                    if not callee_type:
                        continue
                    key = (symbol_id, f"{callee_type}.{member}")
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
                for static_chain in self._SWIFT_STATIC_CHAIN_RE.finditer(line):
                    owner_name = static_chain.group(1)
                    callee = static_chain.group(2)
                    member = static_chain.group(3)
                    spans.append(static_chain.span())
                    if owner_name not in declared_types:
                        continue
                    callee_type = method_returns.get(f"{owner_name}.{callee}")
                    if not callee_type:
                        continue
                    key = (symbol_id, f"{callee_type}.{member}")
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
                for member_match in self._SWIFT_MEMBER_CALL_RE.finditer(line):
                    receiver, member = member_match.group(1), member_match.group(2)
                    spans.append(member_match.span())
                    called = None
                    # ``recv.prop.method()`` / ``a.b.c.method()``: resolve via
                    # stored property types.
                    outer = re.search(
                        r"(?<![\w.])([A-Za-z_]\w*)\s*(?:\?|!)?\s*\.\s*$",
                        line[:member_match.start()],
                    )
                    if outer:
                        recv = outer.group(1)
                        recv_type = (
                            own_class
                            if recv == "self"
                            else var_types.get(recv)
                        )
                        if not recv_type and own_class:
                            recv_type = self._swift_property_type(
                                stored_properties,
                                property_conflicts,
                                own_class,
                                recv,
                            )
                        prop_type = self._swift_property_type(
                            stored_properties,
                            property_conflicts,
                            recv_type,
                            receiver,
                        )
                        if prop_type:
                            called = f"{prop_type}.{member}"
                    if called:
                        pass
                    elif receiver == "self":
                        # self.member() resolves like a bare call; qualify to
                        # the owning class when known (or its superclass).
                        if own_class:
                            if member in class_methods.get(own_class, set()):
                                called = f"{own_class}.{member}"
                            else:
                                parent = parents.get(own_class)
                                while parent:
                                    if member in class_methods.get(parent, set()):
                                        called = f"{parent}.{member}"
                                        break
                                    parent = parents.get(parent)
                        if not called:
                            continue
                    elif receiver == "super":
                        parent = parents.get(own_class or "")
                        called = f"{parent}.{member}" if parent else None
                        if not called:
                            continue
                    else:
                        owner = var_types.get(receiver)
                        if not owner and own_class:
                            owner = self._swift_property_type(
                                stored_properties,
                                property_conflicts,
                                own_class,
                                receiver,
                            )
                        if not owner:
                            continue
                        if owner.startswith("__chain__:"):
                            callee = owner[len("__chain__:"):]
                            if callee:
                                key = (symbol_id, f"__chain__:{callee}|{member}")
                                if key not in seen:
                                    seen.add(key)
                                    pending.append(key)
                            continue
                        called = f"{owner}.{member}"
                    key = (symbol_id, called)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
                masked = list(line)
                for start, end in spans:
                    for idx in range(start, end):
                        masked[idx] = " "
                for match in self._CALL_RE.finditer("".join(masked)):
                    called = match.group(1)
                    if called == own_name or called in self._CALL_KEYWORDS:
                        continue
                    if own_class and called in class_methods.get(own_class, set()):
                        called = f"{own_class}.{called}"
                    else:
                        parent = parents.get(own_class or "")
                        while parent:
                            if called in class_methods.get(parent, set()):
                                called = f"{parent}.{called}"
                                break
                            parent = parents.get(parent)
                    key = (symbol_id, called)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
            for name in array_scoped:
                array_elements.pop(name, None)
        return pending

    def _collect_toplevel_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> List[str]:
        """Collect ``name(`` calls outside any function, e.g. Swift top-level."""
        covered = set()
        for _symbol_id, start_line, end_line, _short in ranges:
            covered.update(
                range(max(0, start_line - 1), min(len(code_lines), max(end_line, start_line)))
            )
        calls: List[str] = []
        seen = set()
        for index, line in enumerate(code_lines):
            if index in covered:
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith(("import ", "//")):
                continue
            for match in self._CALL_RE.finditer(line):
                called = match.group(1)
                if called in self._CALL_KEYWORDS or called in seen:
                    continue
                seen.add(called)
                calls.append(called)
                if len(calls) >= 200:
                    return calls
        return calls

    def _collect_lua_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
        raw_lines: Optional[List[str]] = None,
    ) -> Tuple[List[Tuple[str, str]], List[str]]:
        """Collect Lua calls: existing member-name calls plus typed ``:`` calls.

        Local constructor patterns (``local m = Money.new()``,
        ``setmetatable({}, {__index = Money})``) map the variable to its
        ``Owner.method`` target so ``m:charge(1)`` resolves to
        ``Money.charge``. ``local a = require('mod')`` registers ``a`` as a
        module alias (``a.member`` resolves via builder module lookup), and
        plain local aliases (``local m = a``) inherit the target. Unannotated
        colon calls stay typed-only: they are skipped rather than emitting a
        bare member name.
        """
        pending: List[Tuple[str, str]] = list(
            self._collect_pending_calls(code_lines, ranges)
        )
        seen = set(pending)
        var_types: Dict[str, str] = {}
        all_text = "\n".join(code_lines)
        for match in self._LUA_LOCAL_CTOR_RE.finditer(all_text):
            var_types.setdefault(match.group(1), match.group(2))
        for match in self._LUA_SETMETATABLE_INDEX_RE.finditer(all_text):
            var_types.setdefault(match.group(1), match.group(2))
        require_text = "\n".join(
            line for line in (raw_lines if raw_lines is not None else code_lines)
            if not line.lstrip().startswith("--")
        )
        for match in self._LUA_REQUIRE_RE.finditer(require_text):
            var_types.setdefault(match.group(1), match.group(3))
        # Table fields: `setmetatable({wallet = Wallet.new()}, {__index = App})`
        # or `App.wallet = Wallet.new()` -> field_types[App][wallet] = Wallet.
        field_types: Dict[str, Dict[str, str]] = {}
        for match in self._LUA_METATABLE_CTOR_RE.finditer(all_text):
            fields_text, table_owner = match.group(1), match.group(2)
            for field_match in self._LUA_TABLE_FIELD_RE.finditer(fields_text):
                field_name, ctor_type = field_match.group(1), field_match.group(2)
                if ctor_type[:1].isupper():
                    field_types.setdefault(table_owner, {}).setdefault(
                        field_name, ctor_type
                    )
        for match in re.finditer(
            r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)[:.]\s*new\s*\(",
            all_text,
        ):
            field_types.setdefault(match.group(1), {}).setdefault(
                match.group(2), match.group(3)
            )
        # Method return types: `function Box:get() return Wallet.new() end`
        # (or `return self.field`) -> method_returns[Box][get] = Wallet.
        method_returns: Dict[str, Dict[str, str]] = {}
        for _sym_id, start_line, end_line, short_name in ranges:
            if "." not in short_name:
                continue
            owner_name, method_name = short_name.split(".", 1)
            body_text = "\n".join(
                code_lines[max(0, start_line - 1):max(end_line, start_line)]
            )
            ctor = re.search(
                r"\breturn\s+([A-Za-z_]\w*)\s*[:.]\s*new\s*\(", body_text
            )
            if ctor:
                method_returns.setdefault(owner_name, {})[method_name] = ctor.group(1)
                continue
            self_field = re.search(
                r"\breturn\s+self\.([A-Za-z_]\w*)\s*(?:$|--|\n)", body_text
            )
            if self_field:
                ret = field_types.get(owner_name, {}).get(self_field.group(1))
                if ret:
                    method_returns.setdefault(owner_name, {})[method_name] = ret
        for _ in range(10):
            changed = False
            for match in self._LUA_LOCAL_ALIAS_RE.finditer(all_text):
                var, source = match.group(1), match.group(2)
                owner = var_types.get(source)
                if owner and var not in var_types:
                    var_types[var] = owner
                    changed = True
            for match in re.finditer(
                r"\blocal\s+([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*:\s*"
                r"([A-Za-z_]\w*)\s*\(",
                all_text,
            ):
                var, recv, meth = match.group(1), match.group(2), match.group(3)
                if var in var_types:
                    continue
                recv_type = var_types.get(recv)
                returned = method_returns.get(recv_type or "", {}).get(meth)
                if returned:
                    var_types[var] = returned
                    changed = True
            if not changed:
                break
        top_calls: List[str] = []
        decl_re = re.compile(
            r"^\s*(?:local\s+)?(?:function\b|[A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)?\s*=\s*function\b)"
        )
        for index, line in enumerate(code_lines):
            if decl_re.match(line):
                # Declaration line (``function Money:charge(x)``): not a call.
                continue
            caller = None
            for symbol_id, start_line, end_line, _short in ranges:
                if start_line - 1 <= index <= max(end_line, start_line) - 1:
                    caller = symbol_id
                    break
            # Chained colon calls: `b:get():pay()` walks each method's
            # declared return type (`Box.get -> Wallet`) so the final call
            # resolves to `Wallet.pay`.
            chain_spans: List[Tuple[int, int]] = []
            for chain_match in self._LUA_CHAIN_CALL_RE.finditer(line):
                base, base_owner = chain_match.group(1), None
                base_owner = var_types.get(base)
                if not base_owner and base[:1].isupper():
                    base_owner = base
                if not base_owner:
                    prefix = line[:chain_match.start()]
                    field_match = re.search(r"([A-Za-z_]\w*)\s*\.\s*$", prefix)
                    if field_match:
                        qualifier = field_match.group(1)
                        if qualifier == "self" and caller is not None:
                            qualifier = caller.split("::")[-1].rsplit(".", 1)[0]
                        qualifier_type = var_types.get(qualifier) or qualifier
                        base_owner = field_types.get(qualifier_type, {}).get(base)
                    elif base == "self" and caller is not None:
                        base_owner = caller.split("::")[-1].rsplit(".", 1)[0] or None
                if not base_owner:
                    continue
                current_owner = base_owner
                resolved_all = True
                hops: List[str] = []
                chain_members = [chain_match.group(2)] + re.findall(
                    r":\s*([A-Za-z_]\w*)", chain_match.group(3)
                )
                for member in chain_members:
                    if not member or not current_owner:
                        resolved_all = False
                        break
                    hops.append(f"{current_owner}.{member}")
                    next_owner = method_returns.get(current_owner, {}).get(member)
                    current_owner = next_owner or ""
                if not resolved_all or not hops:
                    continue
                chain_spans.append(chain_match.span())
                for called in hops:
                    if caller is not None:
                        key = (caller, called)
                        if key in seen:
                            continue
                        seen.add(key)
                        pending.append(key)
                    elif called not in top_calls:
                        top_calls.append(called)
                if caller is not None:
                    # Drop the bare member names emitted by the generic
                    # ``name(`` scan for the resolved hops (``:pay(``).
                    for called in hops:
                        bare = called.rsplit(".", 1)[-1]
                        try:
                            pending.remove((caller, bare))
                        except ValueError:
                            pass
                    if len(pending) >= 500:
                        return pending, top_calls
            for match in self._LUA_COLON_CALL_RE.finditer(line):
                if any(
                    start <= match.start() < end
                    for start, end in chain_spans
                ):
                    continue
                receiver, member = match.group(1), match.group(2)
                owner = var_types.get(receiver)
                if not owner and receiver[:1].isupper():
                    owner = receiver
                prefix = line[:match.start()]
                field_match = re.search(r"([A-Za-z_]\w*)\s*\.\s*$", prefix)
                if not owner and field_match:
                    # `self.field:member()` / `obj.field:member()`: resolve the
                    # field type from the owning table's declared fields.
                    field_name = receiver
                    qualifier = field_match.group(1)
                    if qualifier == "self" and caller is not None:
                        qualifier = caller.split("::")[-1].rsplit(".", 1)[0]
                    qualifier_type = var_types.get(qualifier) or qualifier
                    owner = field_types.get(qualifier_type, {}).get(field_name)
                if not owner:
                    if field_match:
                        continue
                    if receiver == "self" and caller is not None:
                        owner = caller.split("::")[-1].rsplit(".", 1)[0] or None
                if not owner:
                    continue
                called = f"{owner}.{member}"
                if caller is not None:
                    key = (caller, called)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending, top_calls
                elif called not in top_calls:
                    top_calls.append(called)
        return pending, top_calls

    def _collect_shell_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> List[Tuple[str, str]]:
        """Collect shell commands invoked inside function bodies.

        Shell calls are command names (``helper arg`` or ``helper`` on their
        own line) rather than ``name(...)``, so this scans the first word of
        each command line and the command position after ``;``/``&&``/``||``/
        ``|``.
        """
        pending: List[Tuple[str, str]] = []
        seen = set()
        shell_keywords = {
            "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
            "done", "case", "esac", "in", "function", "return", "exit", "local",
            "export", "readonly", "declare", "typeset", "unset", "shift",
            "echo", "printf", "read", "test", "true", "false", "cd", "pwd",
            "set", "source", "eval", "exec", "trap", "wait", "break", "continue",
        }
        command_re = re.compile(
            r"(?:^|[;|&]\s*|\b(?:then|do|else)\s+)\s*([A-Za-z_][\w-]*)"
        )
        for symbol_id, start_line, end_line, short_name in ranges:
            body_start = max(0, start_line - 1)
            body_end = min(len(code_lines), max(end_line, start_line))
            for index in range(body_start, body_end):
                line = code_lines[index]
                # Skip the function declaration line itself.
                if index == body_start and "{" in line:
                    line = line.split("{", 1)[1]
                for match in command_re.finditer(line):
                    called = match.group(1)
                    if called == short_name or called in shell_keywords:
                        continue
                    key = (symbol_id, called)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
        return pending

    def _collect_shell_toplevel_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> Tuple[List[str], bool]:
        """Collect shell commands invoked outside any function body.

        Top-level lines in a sourced script run on load, so ``charge 5`` in
        ``main.sh`` calls ``charge`` from ``lib.sh``. Calls inside function
        bodies belong to those functions and are skipped here.
        """
        calls: List[str] = []
        seen = set()
        covered = set()
        for _symbol_id, start_line, end_line, _short in ranges:
            for index in range(max(0, start_line - 1), min(len(code_lines), max(end_line, start_line))):
                covered.add(index)
        shell_keywords = {
            "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
            "done", "case", "esac", "in", "function", "return", "exit", "local",
            "export", "readonly", "declare", "typeset", "unset", "shift",
            "echo", "printf", "read", "test", "true", "false", "cd", "pwd",
            "set", "source", "eval", "exec", "trap", "wait", "break", "continue",
        }
        command_re = re.compile(
            r"(?:^|[;|&]\s*|\b(?:then|do|else)\s+)\s*([A-Za-z_][\w-]*)"
        )
        for index, line in enumerate(code_lines):
            if index in covered:
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#!"):
                continue
            for match in command_re.finditer(line):
                called = match.group(1)
                if called in shell_keywords:
                    continue
                if called in seen:
                    continue
                seen.add(called)
                calls.append(called)
                if len(calls) >= 200:
                    return calls, True
        return calls, bool(calls)

    def _extract_swift(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
    ):
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        ranges: List[Tuple[str, int, int, str]] = []
        scopes: List[Dict[str, object]] = []
        cleaned = "\n".join(code_lines)

        for match in self._SWIFT_TYPE_RE.finditer(cleaned):
            kind = match.group(1)
            name = match.group(2)
            line = self._pos_to_line(cleaned, match.start(2))
            body_line = self._find_brace_body_line(code_lines, line - 1, is_type=True)
            end_line = (
                self._estimate_brace_end(code_lines, body_line)
                if body_line is not None
                else line
            )
            scopes.append({"name": name, "start": line, "end": end_line})
            symbol_id = self._create_symbol_id(file_path, name)
            if symbol_id in symbols:
                continue
            symbols[symbol_id] = SymbolInfo(
                type=self._SWIFT_TYPE_MAP.get(kind, "class"),
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            classes.append(name)

        for match in self._SWIFT_FUNC_RE.finditer(cleaned):
            name = match.group(1)
            line = self._pos_to_line(cleaned, match.start(1))
            owner = self._find_owner(scopes, line)
            canonical = f"{owner}.{name}" if owner else name
            symbol_id = self._create_symbol_id(file_path, canonical)
            if symbol_id in symbols:
                continue
            body_line = self._find_brace_body_line(code_lines, line - 1)
            end_line = (
                self._estimate_brace_end(code_lines, body_line)
                if body_line is not None
                else line
            )
            symbols[symbol_id] = SymbolInfo(
                type="method" if owner else "function",
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            if owner:
                methods.append(canonical)
            else:
                functions.append(name)
            ranges.append((symbol_id, line, end_line, canonical))

        for match in self._SWIFT_INIT_RE.finditer(cleaned):
            line = self._pos_to_line(cleaned, match.start(1))
            owner = self._find_owner(scopes, line)
            if not owner:
                continue
            canonical = f"{owner}.init"
            symbol_id = self._create_symbol_id(file_path, canonical)
            if symbol_id in symbols:
                continue
            body_line = self._find_brace_body_line(code_lines, line - 1)
            end_line = (
                self._estimate_brace_end(code_lines, body_line)
                if body_line is not None
                else line
            )
            symbols[symbol_id] = SymbolInfo(
                type="constructor",
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            methods.append(canonical)
            ranges.append((symbol_id, line, end_line, canonical))

        return symbols, functions, classes, methods, ranges

    def _extract_shell(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
    ):
        """Extract bash/sh/zsh functions: ``name() {`` and ``function name``.

        Function bodies end at the matching closing brace (string literals
        and comments are blanked in ``code_lines``), so end_line covers the
        whole function. Calls inside bodies feed pending_calls.
        """
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        ranges: List[Tuple[str, int, int, str]] = []

        for index, code_line in enumerate(code_lines):
            match = self._SHELL_FUNC_RE.match(code_line) or self._SHELL_FUNC_KEYWORD_RE.match(code_line)
            if not match:
                continue
            name = match.group(1)
            if not name or name.startswith("-"):
                continue
            if not self._shell_function_has_body(code_line, name):
                continue
            line = index + 1
            symbol_id = self._create_symbol_id(file_path, name)
            if symbol_id in symbols:
                continue
            end_line = self._estimate_brace_end(code_lines, index)
            symbols[symbol_id] = SymbolInfo(
                type="function",
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            functions.append(name)
            ranges.append((symbol_id, line, end_line, name))

        return symbols, functions, classes, methods, ranges

    @staticmethod
    def _shell_function_has_body(code_line: str, name: str) -> bool:
        """Require an opening brace (same line or later) for a real function.

        Avoids matching a bare call like ``say()`` or a ``function`` word in
        prose. The regex already anchors ``{`` for the paren form; for
        ``function name`` allow either ``{`` on the same line or a later one.
        """
        stripped = code_line.strip()
        if stripped.endswith("{"):
            return True
        return stripped.startswith("function ")

    def _extract_lua(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
    ):
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        ranges: List[Tuple[str, int, int, str]] = []

        for index, code_line in enumerate(code_lines):
            if "function" not in code_line:
                continue
            match = self._LUA_FUNC_RE.match(code_line)
            canonical = None
            owner = None
            if match:
                full_name = re.sub(r"\s+", "", match.group(1))
                if "." in full_name or ":" in full_name:
                    owner = re.split(r"[.:]", full_name)[0]
                    # Lua ``function M:charge(x)`` is sugar for
                    # ``M.charge(self, x)``; normalize to ``M.charge`` so the
                    # symbol is a clean, suffix-matchable name.
                    canonical = full_name.replace(":", ".")
                else:
                    canonical = full_name
            else:
                assign = self._LUA_ASSIGN_FUNC_RE.match(code_line)
                if assign:
                    base, sep, member = assign.group(1), assign.group(2), assign.group(3)
                    if sep and member:
                        owner = base
                        canonical = f"{base}.{member}"
                    else:
                        canonical = base
            if not canonical:
                continue
            line = index + 1
            symbol_id = self._create_symbol_id(file_path, canonical)
            if symbol_id in symbols:
                continue
            end_line = self._estimate_lua_end(code_lines, index)
            is_method = owner is not None
            symbols[symbol_id] = SymbolInfo(
                type="method" if is_method else "function",
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            if is_method:
                methods.append(canonical)
            else:
                functions.append(canonical)
            ranges.append((symbol_id, line, end_line, canonical))

        return symbols, functions, classes, methods, ranges

    def _extract_scala(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
    ):
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        ranges: List[Tuple[str, int, int, str]] = []
        scopes: List[Dict[str, object]] = []
        cleaned = "\n".join(code_lines)

        for match in self._SCALA_TYPE_RE.finditer(cleaned):
            kind = match.group(1)
            name = match.group(2)
            line = self._pos_to_line(cleaned, match.start(2))
            body_line = self._find_brace_body_line(code_lines, line - 1, is_type=True)
            end_line = (
                self._estimate_brace_end(code_lines, body_line)
                if body_line is not None
                else line
            )
            scopes.append({"name": name, "start": line, "end": end_line})
            symbol_id = self._create_symbol_id(file_path, name)
            if symbol_id in symbols:
                continue
            symbols[symbol_id] = SymbolInfo(
                type=self._SCALA_TYPE_MAP.get(kind, "class"),
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            classes.append(name)

        for match in self._SCALA_DEF_RE.finditer(cleaned):
            name = match.group(1)
            line = self._pos_to_line(cleaned, match.start(1))
            owner = self._find_owner(scopes, line)
            canonical = f"{owner}.{name}" if owner else name
            symbol_id = self._create_symbol_id(file_path, canonical)
            if symbol_id in symbols:
                continue
            body_line = self._find_brace_body_line(code_lines, line - 1)
            end_line = (
                self._estimate_brace_end(code_lines, body_line)
                if body_line is not None
                else line
            )
            symbols[symbol_id] = SymbolInfo(
                type="method" if owner else "function",
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            if owner:
                methods.append(canonical)
            else:
                functions.append(name)
            ranges.append((symbol_id, line, end_line, canonical))

        return symbols, functions, classes, methods, ranges

    def _extract_haskell(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
    ):
        symbols: Dict[str, SymbolInfo] = {}
        functions: List[str] = []
        classes: List[str] = []
        methods: List[str] = []
        ranges: List[Tuple[str, int, int, str]] = []

        for index, code_line in enumerate(code_lines):
            raw_line = lines[index] if index < len(lines) else code_line
            if raw_line[:1] in (" ", "\t"):
                continue
            stripped = code_line.strip()
            if not stripped:
                continue
            line = index + 1

            module_match = self._HASKELL_MODULE_RE.match(stripped)
            if module_match:
                name = module_match.group(1)
                symbol_id = self._create_symbol_id(file_path, name)
                if symbol_id not in symbols:
                    symbols[symbol_id] = SymbolInfo(
                        type="module",
                        file=file_path,
                        line=line,
                        end_line=self._estimate_layout_end(lines, index),
                        signature=self._extract_line(lines, line),
                    )
                    classes.append(name)
                continue

            if stripped.startswith("import "):
                continue

            type_match = self._HASKELL_TYPE_RE.match(stripped)
            if type_match:
                kind = type_match.group(1)
                name = type_match.group(2)
                symbol_id = self._create_symbol_id(file_path, name)
                if symbol_id not in symbols:
                    symbols[symbol_id] = SymbolInfo(
                        type="class",
                        file=file_path,
                        line=line,
                        end_line=self._estimate_layout_end(lines, index),
                        signature=self._extract_line(lines, line),
                    )
                    classes.append(name)
                if kind == "class" and re.search(r"\bwhere\b", stripped):
                    self._extract_haskell_class_members(
                        file_path, lines, code_lines, name, index,
                        symbols, methods, ranges,
                    )
                elif stripped.startswith(("data ", "newtype ")):
                    # Record record fields (`data Box = Box { wallet :: Wallet }`)
                    # as `Class.field` method symbols so `wallet b` resolves to
                    # `Box.wallet` instead of being dropped as a bare name.
                    self._extract_haskell_record_fields(
                        file_path, lines, code_lines, name, index,
                        symbols, methods, ranges,
                    )
                continue

            sig_match = self._HASKELL_SIG_RE.match(stripped)
            if sig_match:
                name = sig_match.group(1)
                if name in self._HASKELL_KEYWORDS:
                    continue
                symbol_id = self._create_symbol_id(file_path, name)
                if symbol_id not in symbols:
                    end_line = self._estimate_layout_end(lines, index)
                    symbols[symbol_id] = SymbolInfo(
                        type="function",
                        file=file_path,
                        line=line,
                        end_line=end_line,
                        signature=self._extract_line(lines, line),
                    )
                    functions.append(name)
                    ranges.append((symbol_id, line, end_line, name))
                continue

            eq_match = self._HASKELL_EQ_RE.match(stripped)
            if eq_match:
                name = eq_match.group(1)
                if name in self._HASKELL_KEYWORDS:
                    continue
                end_line = self._estimate_layout_end(lines, index)
                symbol_id = self._create_symbol_id(file_path, name)
                if symbol_id in symbols:
                    existing = symbols[symbol_id]
                    if existing.end_line is None or end_line > existing.end_line:
                        existing.end_line = end_line
                    for range_index, entry in enumerate(ranges):
                        if entry[0] == symbol_id and end_line > entry[2]:
                            ranges[range_index] = (entry[0], entry[1], end_line, entry[3])
                else:
                    symbols[symbol_id] = SymbolInfo(
                        type="function",
                        file=file_path,
                        line=line,
                        end_line=end_line,
                        signature=self._extract_line(lines, line),
                    )
                    functions.append(name)
                    ranges.append((symbol_id, line, end_line, name))

        return symbols, functions, classes, methods, ranges

    def _extract_haskell_class_members(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
        class_name: str,
        class_index: int,
        symbols: Dict[str, SymbolInfo],
        methods: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> None:
        """Index indented method signatures/implementations in a Haskell
        ``class ... where`` block as ``ClassName.method`` symbols.

        The block ends at the first non-blank line whose indentation is no
        deeper than the ``class`` header (layout rule). Instance bodies are
        intentionally not indexed so a bare ``pay`` call suffix-matches the
        single ``Payable.pay`` method instead of becoming ambiguous with
        ``Money.pay``.
        """
        header_raw = lines[class_index] if class_index < len(lines) else code_lines[class_index]
        base_indent = len(header_raw) - len(header_raw.lstrip())
        for index in range(class_index + 1, len(code_lines)):
            stripped = code_lines[index].strip()
            if not stripped:
                continue
            raw_line = lines[index] if index < len(lines) else code_lines[index]
            indent = len(raw_line) - len(raw_line.lstrip())
            if indent <= base_indent:
                break
            line = index + 1
            match = (
                self._HASKELL_SIG_RE.match(stripped)
                or self._HASKELL_EQ_RE.match(stripped)
            )
            if not match:
                continue
            name = match.group(1)
            if name in self._HASKELL_KEYWORDS:
                continue
            canonical = f"{class_name}.{name}"
            symbol_id = self._create_symbol_id(file_path, canonical)
            end_line = self._estimate_layout_end(lines, index)
            if symbol_id in symbols:
                existing = symbols[symbol_id]
                if existing.end_line is None or end_line > existing.end_line:
                    existing.end_line = end_line
                for range_index, entry in enumerate(ranges):
                    if entry[0] == symbol_id and end_line > entry[2]:
                        ranges[range_index] = (entry[0], entry[1], end_line, entry[3])
                continue
            symbols[symbol_id] = SymbolInfo(
                type="method",
                file=file_path,
                line=line,
                end_line=end_line,
                signature=self._extract_line(lines, line),
            )
            methods.append(canonical)
            ranges.append((symbol_id, line, end_line, canonical))

    def _extract_haskell_record_fields(
        self,
        file_path: str,
        lines: List[str],
        code_lines: List[str],
        type_name: str,
        type_index: int,
        symbols: Dict[str, SymbolInfo],
        methods: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> None:
        """Index record fields of a ``data``/``newtype`` declaration as
        ``Type.field`` symbols.

        Handles single-line ``data Box = Box { wallet :: Wallet }`` and
        multi-line record blocks (fields indented under the opened brace)
        until the matching ``}``.
        """
        body_lines: List[str] = [code_lines[type_index]]
        start_line = type_index + 1
        depth = code_lines[type_index].count("{") - code_lines[type_index].count("}")
        closed = "{" in code_lines[type_index] and depth <= 0
        for index in range(type_index + 1, len(code_lines)):
            if closed:
                break
            raw_line = lines[index] if index < len(lines) else code_lines[index]
            if not raw_line.strip():
                continue
            if "{" not in "".join(body_lines):
                if not raw_line[:1] in (" ", "\t"):
                    break
            else:
                header_indent = len(lines[type_index]) - len(lines[type_index].lstrip())
                indent = len(raw_line) - len(raw_line.lstrip())
                if indent <= header_indent and "}" not in raw_line:
                    break
            body_lines.append(code_lines[index])
            depth += code_lines[index].count("{") - code_lines[index].count("}")
            if "{" in "".join(body_lines) and depth <= 0:
                closed = True
        body = "\n".join(body_lines)
        brace_start = body.find("{")
        brace_end = body.rfind("}")
        if brace_start < 0 or brace_end <= brace_start:
            return
        fields_text = body[brace_start + 1:brace_end]
        for field_match in re.finditer(
            r"([a-z_][A-Za-z0-9_']*)\s*::", fields_text
        ):
            field_name = field_match.group(1)
            if field_name in self._HASKELL_KEYWORDS:
                continue
            canonical = f"{type_name}.{field_name}"
            symbol_id = self._create_symbol_id(file_path, canonical)
            line = start_line + body[:brace_start + 1 + field_match.start()].count("\n")
            if symbol_id in symbols:
                continue
            symbols[symbol_id] = SymbolInfo(
                type="method",
                file=file_path,
                line=line,
                end_line=line,
                signature=self._extract_line(lines, min(line, len(lines))),
            )
            methods.append(canonical)
            ranges.append((symbol_id, line, line, canonical))

    _HASKELL_CALL_KEYWORDS = frozenset({
        "module", "import", "data", "newtype", "type", "class", "instance",
        "where", "let", "in", "do", "case", "of", "if", "then", "else",
        "infix", "infixl", "infixr", "foreign", "deriving", "default",
    })
    _HASKELL_CALL_RE = re.compile(r"(?<![\w'])([a-z_][A-Za-z0-9_']*)")
    _HASKELL_QUALIFIED_CALL_RE = re.compile(
        r"(?<![\w'])([A-Z][A-Za-z0-9_']*(?:\.[A-Z][A-Za-z0-9_']*)*)\.([a-z_][A-Za-z0-9_']*)"
    )
    _SCALA_QUALIFIED_CALL_RE = re.compile(
        r"\b([A-Z][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SCALA_MEMBER_CALL_RE = re.compile(
        r"\b([A-Za-z_]\w*|this|super)\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SCALA_TYPE_HEAD_RE = re.compile(
        r"\b(?:class|object|trait)\s+([A-Z]\w*)"
    )
    _SCALA_TYPE_DECL_RE = re.compile(
        r"\b(?:class|object|trait)\s+([A-Z]\w*)\s*\(([^)]*)\)\s*(?:extends\s+([A-Z][\w.]*))?"
    )
    _SCALA_EXTENDS_RE = re.compile(
        r"\b(?:class|object|trait)\s+([A-Z]\w*)[^{]*?\bextends\s+([A-Z][\w.]*)"
    )
    _SCALA_TYPE_PATTERN = r"([A-Z]\w*(?:\s*\[(?:[^\[\]]|\[[^\[\]]*\])*\])?)"
    _SCALA_PARAM_RE = re.compile(
        r"([A-Za-z_]\w*)\s*:\s*" + _SCALA_TYPE_PATTERN
    )
    _SCALA_VAL_RE = re.compile(
        r"\b(?:val|var)\s+([A-Za-z_]\w*)\s*(?::\s*"
        + _SCALA_TYPE_PATTERN
        + r")?\s*=\s*(?:new\s+)?"
        + _SCALA_TYPE_PATTERN
        + r"\s*\("
    )
    _SCALA_VAL_NOINIT_RE = re.compile(
        r"\b(?:val|var)\s+([A-Za-z_]\w*)\s*:\s*" + _SCALA_TYPE_PATTERN
    )
    _SCALA_DEF_RET_RE = re.compile(
        r"\bdef\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*(?:\([^)]*\))?\s*:\s*"
        + _SCALA_TYPE_PATTERN
    )
    _SCALA_DEF_SIG_RE = re.compile(
        r"\bdef\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*"
        r"(?:\(([^)]*)\))?\s*(?::\s*"
        + _SCALA_TYPE_PATTERN
        + r")?"
    )
    _SCALA_LAMBDA_METHODS = (
        "map|flatMap|foreach|filter|filterNot|exists|forall|collect|"
        "withFilter|count|takeWhile|dropWhile"
    )
    _SCALA_ELEMENT_CONTAINERS = frozenset({
        "Option", "Some", "List", "Seq", "Vector", "IndexedSeq", "Iterable",
        "Set", "Array", "Stream", "LazyList", "Queue",
    })
    _SCALA_LAMBDA_BIND_RE = re.compile(
        r"\b([A-Za-z_]\w*)\s*\.\s*(?:" + _SCALA_LAMBDA_METHODS + r")\s*"
        r"[({\[]\s*\(?\s*([A-Za-z_]\w*)\s*(?::\s*[^)=]+)?\)?\s*=>"
    )
    _SCALA_PLACEHOLDER_CALL_RE = re.compile(
        r"\b([A-Za-z_]\w*)\s*\.\s*(?:" + _SCALA_LAMBDA_METHODS + r")\s*"
        r"[({\[]\s*_\s*\.\s*([A-Za-z_]\w*)\s*\("
    )
    _SCALA_FOR_CLAUSE_RE = re.compile(r"\bfor\s*[({]([^)}]*)[)}]")
    _SCALA_FOR_GEN_RE = re.compile(
        r"([A-Za-z_]\w*)\s*<-\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)"
    )
    _SCALA_APPLY_CALL_RE = re.compile(
        r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\([^()]*\)\s*\.\s*"
        r"([A-Za-z_]\w*)\s*\("
    )
    _SCALA_FIELD_CHAIN_CALL_RE = re.compile(
        r"\b((?:this|super|[A-Za-z_]\w*)(?:[ \t]*\.[ \t]*[A-Za-z_]\w*)+)"
        r"[ \t]*\.[ \t]*([A-Za-z_]\w*)[ \t]*\("
    )
    _SCALA_FIELD_ALIAS_RE = re.compile(
        r"\b(?:val|var)\s+([A-Za-z_]\w*)\s*(?::\s*"
        + _SCALA_TYPE_PATTERN
        + r")?\s*=\s*"
        r"((?:this|super|[A-Za-z_]\w*)(?:[ \t]*\.[ \t]*[A-Za-z_]\w*)+)"
        r"(?=[ \t]*(?:;|}|\n|$))"
    )

    @staticmethod
    def _scala_type_parts(type_str: Optional[str]) -> Tuple[str, List[str]]:
        """Split ``Option[Wallet]`` into ``("Option", ["Wallet"])``."""
        if not type_str:
            return "", []
        compact = re.sub(r"\s+", "", type_str)
        if "[" not in compact:
            return compact, []
        base, _, rest = compact.partition("[")
        inner = rest[:-1] if rest.endswith("]") else rest
        args: List[str] = []
        depth = 0
        start = 0
        for idx, char in enumerate(inner):
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
            elif char == "," and depth == 0:
                args.append(inner[start:idx])
                start = idx + 1
        if inner:
            args.append(inner[start:])
        return base, args

    @staticmethod
    def _scala_type_base(type_str: Optional[str]) -> Optional[str]:
        base, _ = FallbackParsingStrategy._scala_type_parts(type_str)
        return base or None

    @staticmethod
    def _scala_collection_element(type_str: Optional[str]) -> Optional[str]:
        base, args = FallbackParsingStrategy._scala_type_parts(type_str)
        if not args:
            return None
        if base in FallbackParsingStrategy._SCALA_ELEMENT_CONTAINERS:
            return args[0]
        if base == "Map" and len(args) == 2:
            return args[1]
        return None

    @staticmethod
    def _scala_member_type(type_str: Optional[str], member: str) -> Optional[str]:
        """Type of ``option.get`` / ``list.head`` / ``map.apply`` results."""
        base, args = FallbackParsingStrategy._scala_type_parts(type_str)
        if not base or not args:
            return None
        element = args[-1] if base == "Map" and len(args) == 2 else args[0]
        if base == "Map" and len(args) == 2:
            if member == "values":
                return "Iterable[%s]" % args[1]
            if member == "keys":
                return "Iterable[%s]" % args[0]
            return None
        if base in ("Option", "Some"):
            if member in ("get", "orNull", "head", "last"):
                return element
            if member in ("headOption", "lastOption"):
                return "Option[%s]" % element
            return None
        if base in FallbackParsingStrategy._SCALA_ELEMENT_CONTAINERS:
            if member in ("head", "last", "apply"):
                return element
            if member in ("headOption", "lastOption"):
                return "Option[%s]" % element
            return None
        return None

    @staticmethod
    def _scala_resolve_chain_type(
        parts: List[str],
        var_types: Dict[str, str],
        own_class: Optional[str],
        parent: Optional[str],
        class_vars: Dict[str, Dict[str, str]],
        parents: Dict[str, str],
    ) -> Optional[str]:
        """Resolve a Scala field chain (``h.wallet``, ``this.h.wallet``) to a type."""
        if not parts:
            return None
        first = parts[0]
        if first == "this":
            current: Optional[str] = own_class
        elif first == "super":
            current = parent
        else:
            current = var_types.get(first)
        for segment in parts[1:]:
            if not current:
                return None
            base = FallbackParsingStrategy._scala_type_base(current) or current
            next_type = class_vars.get(base, {}).get(segment)
            inherited = parents.get(base)
            visited = {base}
            while not next_type and inherited and inherited not in visited:
                visited.add(inherited)
                next_type = class_vars.get(inherited, {}).get(segment)
                inherited = parents.get(inherited)
            if not next_type:
                next_type = FallbackParsingStrategy._scala_member_type(
                    current, segment
                )
            if not next_type:
                return None
            current = next_type
        return current

    @staticmethod
    def _scala_chain_parts(chain: str) -> List[str]:
        return [part.strip() for part in chain.split(".") if part.strip()]

    @staticmethod
    def _scala_type_scopes(all_text: str) -> List[Tuple[str, int, int, int]]:
        """Return ``(name, start, end, body_open)`` for braced Scala types."""
        scopes: List[Tuple[str, int, int, int]] = []
        for match in FallbackParsingStrategy._SCALA_TYPE_RE.finditer(all_text):
            name = match.group(2)
            index = match.end(2)
            paren = 0
            brace = -1
            length = len(all_text)
            while index < length:
                char = all_text[index]
                if char == "(":
                    paren += 1
                elif char == ")":
                    paren = max(0, paren - 1)
                elif char == "{" and paren == 0:
                    brace = index
                    break
                elif char == "}" and paren == 0:
                    break
                elif char == "\n" and paren == 0:
                    lookahead = index + 1
                    while lookahead < length and all_text[lookahead] in " \t":
                        lookahead += 1
                    if lookahead >= length or all_text[lookahead] not in "{ew":
                        break
                    tail = all_text[lookahead:lookahead + 10]
                    if not tail.startswith(("{", "extends", "with")):
                        break
                index += 1
            if brace == -1:
                continue
            depth = 0
            end = length
            for pos in range(brace, length):
                if all_text[pos] == "{":
                    depth += 1
                elif all_text[pos] == "}":
                    depth -= 1
                    if depth <= 0:
                        end = pos + 1
                        break
            scopes.append((name, match.start(2), end, brace))
        return scopes

    @staticmethod
    def _scala_owner_at(
        scopes: List[Tuple[str, int, int, int]], position: int
    ) -> Tuple[Optional[str], int]:
        owner: Optional[str] = None
        body_open = -1
        for name, start, end, open_pos in scopes:
            if start <= position < end:
                owner = name
                body_open = open_pos
        return owner, body_open

    @staticmethod
    def _scala_depth_from(all_text: str, open_pos: int, position: int) -> int:
        depth = 0
        for pos in range(open_pos, min(position, len(all_text))):
            if all_text[pos] == "{":
                depth += 1
            elif all_text[pos] == "}":
                depth -= 1
        return depth

    def _collect_scala_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> List[Tuple[str, str]]:
        """Collect Scala calls, qualifying receivers where the type is known.

        ``Billing.charge(1)`` inside ``Main.run`` emits ``Billing.charge`` so
        only that object's method matches instead of suffix-matching every
        ``charge`` in the project. ``val w: Wallet`` / ``new Wallet()``
        locals, constructor params, class fields and method return types
        type lowercase receivers; ``this.m()``/``super.m()`` and in-class
        bare calls qualify to the owning class / superclass.
        """
        pending: List[Tuple[str, str]] = []
        seen = set()
        alias_map: Dict[str, str] = {}
        for line in code_lines:
            stripped = line.strip()
            if not stripped.startswith("import "):
                continue
            body = stripped[len("import "):].strip()
            if "{" in body:
                continue
            parts = body.split()
            if len(parts) >= 3 and parts[1] == "as":
                alias_map[parts[2]] = parts[0].rsplit(".", 1)[-1]
            elif len(parts) == 1 and "." in parts[0]:
                alias_map[parts[0].rsplit(".", 1)[-1]] = parts[0].rsplit(".", 1)[-1]

        all_text = "\n".join(code_lines)
        # Class-level metadata: parents, constructor params and vals.
        parents: Dict[str, str] = {}
        for pm in self._SCALA_EXTENDS_RE.finditer(all_text):
            parents.setdefault(pm.group(1), pm.group(2).rsplit(".", 1)[-1])
        class_vars: Dict[str, Dict[str, str]] = {}
        for tm in self._SCALA_TYPE_DECL_RE.finditer(all_text):
            cls = tm.group(1)
            fields = class_vars.setdefault(cls, {})
            if tm.group(3):
                parents.setdefault(cls, tm.group(3).rsplit(".", 1)[-1])
            for pmatch in self._SCALA_PARAM_RE.finditer(tm.group(2) or ""):
                fields.setdefault(pmatch.group(1), pmatch.group(2))
        scopes = self._scala_type_scopes(all_text)
        for name, _start, _end, _open in scopes:
            class_vars.setdefault(name, {})
        # Class fields are vals/vars declared directly in a type body (depth 1).
        for vm in self._SCALA_VAL_RE.finditer(all_text):
            owner, open_pos = self._scala_owner_at(scopes, vm.start())
            if owner and open_pos != -1 and self._scala_depth_from(
                all_text, open_pos, vm.start()
            ) == 1:
                class_vars.setdefault(owner, {}).setdefault(
                    vm.group(1), vm.group(2) or vm.group(3)
                )
        for vm in self._SCALA_VAL_NOINIT_RE.finditer(all_text):
            owner, open_pos = self._scala_owner_at(scopes, vm.start())
            if owner and open_pos != -1 and self._scala_depth_from(
                all_text, open_pos, vm.start()
            ) == 1:
                class_vars.setdefault(owner, {}).setdefault(vm.group(1), vm.group(2))

        class_methods: Dict[str, Set[str]] = {}
        for _sid, _s, _e, short in ranges:
            if "." in short:
                cls, meth = short.split(".", 1)
                class_methods.setdefault(cls, set()).add(meth)
        # Method signatures: parameter types and explicit return types,
        # matched to the method's own `def name` on its declaration line.
        def_params: Dict[str, str] = {}
        return_types: Dict[str, str] = {}
        unqualified_returns: Dict[str, Set[str]] = {}
        for sid, start, _end, short in ranges:
            if start - 1 >= len(code_lines):
                continue
            own_name = short.split(".")[-1]
            line = code_lines[start - 1]
            chosen = None
            for dm in self._SCALA_DEF_SIG_RE.finditer(line):
                if dm.group(1) == own_name:
                    chosen = dm
                    break
            if not chosen:
                continue
            def_params[sid] = chosen.group(2) or ""
            ret = chosen.group(3)
            if ret:
                return_types[short] = ret
                unqualified_returns.setdefault(own_name, set()).add(ret)

        def _resolve_return(callee_expr: str, var_types: Dict[str, str],
                            own_class: Optional[str], parent: Optional[str]) -> Optional[str]:
            parts = self._scala_chain_parts(callee_expr)
            if not parts:
                return None
            method = parts[-1]
            if len(parts) == 1:
                rets = unqualified_returns.get(method)
                if rets and len(rets) == 1:
                    return next(iter(rets))
                return return_types.get(method)
            receiver_parts = parts[:-1]
            recv_type = self._scala_resolve_chain_type(
                receiver_parts, var_types, own_class, parent, class_vars, parents
            )
            if not recv_type and len(receiver_parts) == 1:
                head = receiver_parts[0]
                if head[:1].isupper():
                    recv_type = head
            if not recv_type:
                return None
            recv_base = self._scala_type_base(recv_type) or recv_type
            return return_types.get(f"{recv_base}.{method}")

        for symbol_id, start_line, end_line, short_name in ranges:
            own_name = short_name.split(".")[-1] if short_name else ""
            own_class = short_name.split(".", 1)[0] if "." in short_name else None
            parent = parents.get(own_class or "")
            body_start = max(0, start_line - 1)
            body_end = min(len(code_lines), max(end_line, start_line))
            var_types: Dict[str, str] = {}
            line_param_types: Dict[str, str] = {}
            for pmatch in self._SCALA_PARAM_RE.finditer(
                def_params.get(symbol_id, "") or ""
            ):
                line_param_types[pmatch.group(1)] = pmatch.group(2)
            if own_class:
                var_types.update(class_vars.get(own_class, {}))
            var_types.update(line_param_types)
            brace_depth = 0
            scoped_bindings: List[Tuple[str, Optional[str], int]] = []
            for index in range(body_start, body_end):
                line = code_lines[index]
                depth_before = brace_depth
                brace_depth += line.count("{") - line.count("}")
                def _add_call(called: Optional[str]) -> None:
                    if not called:
                        return
                    key = (symbol_id, called)
                    if key not in seen:
                        seen.add(key)
                        pending.append(key)
                for vm in self._SCALA_VAL_RE.finditer(line):
                    var_types[vm.group(1)] = vm.group(2) or vm.group(3)
                for vm in self._SCALA_VAL_NOINIT_RE.finditer(line):
                    var_types.setdefault(vm.group(1), vm.group(2))
                # `val x = h.wallet` / `val x = this.wallet`: field alias type.
                for am in self._SCALA_FIELD_ALIAS_RE.finditer(line):
                    alias_name, explicit, chain = am.group(1), am.group(2), am.group(3)
                    alias_type = explicit or self._scala_resolve_chain_type(
                        self._scala_chain_parts(chain),
                        var_types, own_class, parent, class_vars, parents,
                    )
                    if alias_type:
                        var_types[alias_name] = alias_type
                # `val x = make()` where `def make(): ReturnType`.
                for cm in re.finditer(
                    r"\b(?:val|var)\s+([A-Za-z_]\w*)\s*=\s*([a-zA-Z_]\w*)\s*\(",
                    line,
                ):
                    ret = return_types.get(cm.group(2))
                    if ret:
                        var_types[cm.group(1)] = ret
                # `xs.map(w => w.pay())` / `o.foreach(w => ...)`: type the
                # lambda parameter from the collection element type.
                for lm in self._SCALA_LAMBDA_BIND_RE.finditer(line):
                    recv = lm.group(1)
                    param = lm.group(2)
                    element = self._scala_collection_element(var_types.get(recv))
                    if not element:
                        continue
                    scoped_bindings.append((param, var_types.get(param), depth_before))
                    var_types[param] = element
                # `for (w <- xs)`: type generator bindings from the element.
                for fm in self._SCALA_FOR_CLAUSE_RE.finditer(line):
                    for gm in self._SCALA_FOR_GEN_RE.finditer(fm.group(1)):
                        gname, source = gm.group(1), gm.group(2)
                        if "." in source:
                            src_type = self._scala_resolve_chain_type(
                                self._scala_chain_parts(source),
                                var_types, own_class, parent, class_vars, parents,
                            )
                        else:
                            src_type = var_types.get(source)
                        element = self._scala_collection_element(src_type)
                        if not element:
                            continue
                        scoped_bindings.append((gname, var_types.get(gname), depth_before))
                        var_types[gname] = element
                spans = []
                # `xs.map(_.pay())` / `xs.foreach(_.pay())`: placeholder lambda.
                for pm in self._SCALA_PLACEHOLDER_CALL_RE.finditer(line):
                    recv = pm.group(1)
                    element = self._scala_collection_element(var_types.get(recv))
                    if element:
                        spans.append(pm.span())
                        _add_call(
                            f"{self._scala_type_base(element) or element}.{pm.group(2)}"
                        )
                # `xs(0).pay()`: apply-sugar element access on a collection var.
                for am in self._SCALA_APPLY_CALL_RE.finditer(line):
                    recv_type = self._scala_resolve_chain_type(
                        self._scala_chain_parts(am.group(1)),
                        var_types, own_class, parent, class_vars, parents,
                    )
                    element = self._scala_collection_element(recv_type)
                    if element:
                        spans.append(am.span())
                        _add_call(
                            f"{self._scala_type_base(element) or element}.{am.group(2)}"
                        )
                # `recv.prop.member(...)` / `this.h.wallet.pay()`: resolve the
                # receiver field chain to a type and qualify the member.
                for fm in self._SCALA_FIELD_CHAIN_CALL_RE.finditer(line):
                    chain, member = fm.group(1), fm.group(2)
                    spans.append(fm.span())
                    recv_type = self._scala_resolve_chain_type(
                        self._scala_chain_parts(chain),
                        var_types, own_class, parent, class_vars, parents,
                    )
                    if recv_type:
                        _add_call(
                            f"{self._scala_type_base(recv_type) or recv_type}.{member}"
                        )
                for qmatch in self._SCALA_QUALIFIED_CALL_RE.finditer(line):
                    owner, member = qmatch.group(1), qmatch.group(2)
                    if member == own_name and owner == short_name:
                        spans.append(qmatch.span())
                        continue
                    mapped = alias_map.get(owner, owner)
                    called = f"{mapped}.{member}"
                    spans.append(qmatch.span())
                    _add_call(called)
                for qmatch in self._SCALA_MEMBER_CALL_RE.finditer(line):
                    receiver, member = qmatch.group(1), qmatch.group(2)
                    spans.append(qmatch.span())
                    called = None
                    if receiver == "this":
                        if own_class:
                            if member in class_methods.get(own_class, set()):
                                called = f"{own_class}.{member}"
                            elif parent and member in class_methods.get(parent, set()):
                                called = f"{parent}.{member}"
                    elif receiver == "super":
                        if parent:
                            called = f"{parent}.{member}"
                    else:
                        recv_type = var_types.get(receiver) or line_param_types.get(receiver)
                        if recv_type:
                            recv_base = self._scala_type_base(recv_type) or recv_type
                            called = f"{recv_base}.{member}"
                    _add_call(called)
                # Chained `make().pay()` / `w.selfRef().pay()`: resolve the
                # callee's return type and qualify the chained member.
                for chained in re.finditer(
                    r"\b([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*)\s*\(\s*\)\s*\.\s*"
                    r"((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)\s*\(",
                    line,
                ):
                    spans.append(chained.span())
                    callee = chained.group(1)
                    segments = self._scala_chain_parts(chained.group(2))
                    ret = _resolve_return(callee, var_types, own_class, parent)
                    for seg in segments[:-1]:
                        if not ret:
                            break
                        base = self._scala_type_base(ret) or ret
                        nxt = class_vars.get(base, {}).get(seg)
                        if not nxt:
                            nxt = self._scala_member_type(ret, seg)
                        ret = nxt
                    if ret:
                        ret_base = self._scala_type_base(ret) or ret
                        _add_call(f"{ret_base}.{segments[-1]}")
                masked = list(line)
                for start, end in spans:
                    for idx in range(start, end):
                        masked[idx] = " "
                for match in self._CALL_RE.finditer("".join(masked)):
                    called = match.group(1)
                    if called == own_name or called in self._CALL_KEYWORDS:
                        continue
                    if own_class and called in class_methods.get(own_class, set()):
                        called = f"{own_class}.{called}"
                    elif parent and called in class_methods.get(parent, set()):
                        called = f"{parent}.{called}"
                    key = (symbol_id, called)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
                if brace_depth <= depth_before:
                    while scoped_bindings and scoped_bindings[-1][2] >= brace_depth:
                        name, prev, _expire = scoped_bindings.pop()
                        if prev is None:
                            var_types.pop(name, None)
                        else:
                            var_types[name] = prev
        return pending

    def _haskell_qualified_aliases(self, content: str) -> Dict[str, str]:
        """Map ``import qualified A as B`` / ``import A as B`` aliases to the
        module's simple name so ``B.charge`` resolves to ``A.charge``."""
        aliases: Dict[str, str] = {}
        import_re = re.compile(
            r"^\s*import\s+(?:qualified\s+)?([A-Z][\w.]*)(?:\s+as\s+([A-Z][\w.]*))?"
        )
        for line in content.splitlines():
            match = import_re.match(line)
            if not match:
                continue
            module = match.group(1)
            alias = match.group(2)
            if not alias:
                continue
            module_simple = module.rsplit(".", 1)[-1]
            aliases[alias] = module_simple
        return aliases

    def _collect_haskell_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
        qualified_aliases: Optional[Dict[str, str]] = None,
    ) -> List[Tuple[str, str]]:
        """Collect free function applications inside Haskell symbol bodies.

        Haskell applies functions by juxtaposition (``rate 1``, ``map rate
        xs``) rather than ``name(...)``, so lowercase identifiers in the
        body are candidates. Skip the symbol's own name, signature lines
        (``::``), the definition line's left-hand side (``name args =``),
        and keywords. ``import qualified A as B`` aliases map ``B.x`` onto
        ``A.x`` so the qualifier matches the imported module.
        """
        qualified_aliases = qualified_aliases or {}
        pending: List[Tuple[str, str]] = []
        seen = set()
        # Record fields (`data Box = Box { wallet :: Wallet }`) as
        # `owner.field`: map bare field name -> owning type names so a bare
        # field application `wallet b` qualifies to `Box.wallet`.
        record_fields: Dict[str, Set[str]] = {}
        declared_functions: Set[str] = set()
        for _sid, start_line, end_line, short_name in ranges:
            if "." not in short_name:
                declared_functions.add(short_name)
                continue
            owner, field = short_name.split(".", 1)
            if "::" not in self._extract_line(
                code_lines, min(start_line, len(code_lines))
            ):
                continue
            # Only record declarations (`field :: Type` inside a data block),
            # not class methods (`pay :: a -> Int` in `class ... where`).
            header = self._extract_line(code_lines, min(start_line, len(code_lines)))
            if header.lstrip().startswith(("data ", "newtype ")):
                record_fields.setdefault(field, set()).add(owner)
        for name in declared_functions:
            # A top-level function with the same name shadows the field
            # selector (`amount :: Wallet -> Int; amount _ = 1`).
            record_fields.pop(name, None)
        for symbol_id, start_line, end_line, short_name in ranges:
            own_name = short_name.split(".")[-1] if short_name else ""
            body_start = max(0, start_line - 1)
            body_end = min(len(code_lines), max(end_line, start_line))
            for index in range(body_start, body_end):
                line = code_lines[index]
                stripped = line.strip()
                if not stripped or "::" in stripped:
                    continue
                if re.match(
                    rf"^{re.escape(own_name)}(?![\w']).*=(?!=)", stripped
                ):
                    # Definition line: skip the left-hand side, scan the body.
                    line = stripped.split("=", 1)[1]
                qualified_spans = []
                for qmatch in self._HASKELL_QUALIFIED_CALL_RE.finditer(line):
                    owner, member = qmatch.group(1), qmatch.group(2)
                    mapped = qualified_aliases.get(owner, owner)
                    called = f"{mapped}.{member}"
                    if called in seen:
                        continue
                    seen.add(called)
                    pending.append((symbol_id, called))
                    qualified_spans.append(qmatch.span())
                    if len(pending) >= 500:
                        return pending
                # Scan the line for unqualified calls, skipping the qualified
                # spans already handled above.
                masked = list(line)
                for start, end in qualified_spans:
                    for idx in range(start, end):
                        masked[idx] = " "
                for match in self._HASKELL_CALL_RE.finditer("".join(masked)):
                    called = match.group(1)
                    if called == own_name or called in self._HASKELL_CALL_KEYWORDS:
                        continue
                    target = called
                    if record_fields:
                        # `wallet b`: the bare call names a record field, so
                        # qualify it with its unique owning type.
                        owners = record_fields.get(called)
                        if owners:
                            if len(owners) > 1:
                                continue
                            target = f"{next(iter(owners))}.{called}"
                    key = (symbol_id, target)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
        return pending

    def _collect_pending_calls(
        self,
        code_lines: List[str],
        ranges: List[Tuple[str, int, int, str]],
    ) -> List[Tuple[str, str]]:
        """Collect free-call names inside known symbol bodies."""
        pending: List[Tuple[str, str]] = []
        seen = set()
        for symbol_id, start_line, end_line, short_name in ranges:
            own_name = short_name.split(".")[-1] if short_name else ""
            body_start = max(0, start_line - 1)
            body_end = min(len(code_lines), max(end_line, start_line))
            for index in range(body_start, body_end):
                for match in self._CALL_RE.finditer(code_lines[index]):
                    called = match.group(1)
                    if called == own_name or called in self._CALL_KEYWORDS:
                        continue
                    key = (symbol_id, called)
                    if key in seen:
                        continue
                    seen.add(key)
                    pending.append(key)
                    if len(pending) >= 500:
                        return pending
        return pending

    # ── Local regex extraction helpers ─────────────────────────────

    def _pos_to_line(self, content: str, position: int) -> int:
        return content[:position].count("\n") + 1

    def _find_owner(self, scopes: List[Dict[str, object]], line: int) -> str:
        owner = None
        owner_start = -1
        for scope in scopes:
            start = int(scope["start"])
            end = int(scope["end"])
            if start <= line <= end and start >= owner_start:
                owner = str(scope["name"])
                owner_start = start
        return owner

    def _strip_line_code(self, line: str, comment_prefixes: Tuple[str, ...]) -> str:
        """Blank out string literals and strip trailing line comments."""
        out: List[str] = []
        index = 0
        quote = None
        length = len(line)
        while index < length:
            char = line[index]
            if quote:
                if char == "\\":
                    index += 2
                    continue
                if char == quote:
                    quote = None
                index += 1
                continue
            if char in ('"', "'"):
                quote = char
                out.append(" ")
                index += 1
                continue
            if any(line.startswith(prefix, index) for prefix in comment_prefixes):
                break
            out.append(char)
            index += 1
        return "".join(out)

    def _strip_block_comment_lines(self, lines: List[str]) -> List[str]:
        result: List[str] = []
        in_block = False
        for line in lines:
            out: List[str] = []
            index = 0
            length = len(line)
            while index < length:
                if in_block:
                    end = line.find("*/", index)
                    if end == -1:
                        index = length
                        break
                    in_block = False
                    index = end + 2
                else:
                    start = line.find("/*", index)
                    if start == -1:
                        out.append(line[index:])
                        break
                    out.append(line[index:start])
                    in_block = True
                    index = start + 2
            result.append("".join(out))
        return result

    def _code_lines(
        self,
        lines: List[str],
        comment_prefixes: Tuple[str, ...] = ("//",),
        block_comments: bool = True,
    ) -> List[str]:
        base = self._strip_block_comment_lines(lines) if block_comments else lines
        return [self._strip_line_code(line, comment_prefixes) for line in base]

    def _looks_like_continuation(self, stripped: str) -> bool:
        if not stripped:
            return False
        if stripped.endswith(("(", ",", "=", "=>", "->", ":", "<", "[")):
            return True
        return (
            stripped.count("(") > stripped.count(")")
            or stripped.count("[") > stripped.count("]")
        )

    def _find_brace_body_line(
        self,
        code_lines: List[str],
        start_index: int,
        is_type: bool = False,
    ):
        if start_index < 0 or start_index >= len(code_lines):
            return None
        if "{" in code_lines[start_index]:
            return start_index
        continuation = self._looks_like_continuation(code_lines[start_index].strip())
        if not (continuation or is_type):
            return None
        for index in range(start_index + 1, min(len(code_lines), start_index + 8)):
            stripped = code_lines[index].strip()
            if not stripped:
                continue
            if stripped.startswith("{"):
                return index
            if not continuation:
                return None
            if "{" in code_lines[index]:
                return index
            if stripped.endswith(";") or stripped.startswith("}"):
                return None
        return None

    def _estimate_brace_end(self, code_lines: List[str], body_start: int) -> int:
        depth = 0
        for index in range(body_start, len(code_lines)):
            line = code_lines[index]
            depth += line.count("{") - line.count("}")
            if depth <= 0:
                return index + 1
        return len(code_lines)

    def _estimate_lua_end(self, code_lines: List[str], start_index: int) -> int:
        depth = 0
        pending_do = False
        for index in range(start_index, len(code_lines)):
            for token in self._LUA_BLOCK_TOKEN_RE.findall(code_lines[index]):
                if token in ("function", "if", "for", "while", "repeat"):
                    depth += 1
                    if token in ("for", "while"):
                        pending_do = True
                elif token == "do":
                    if pending_do:
                        pending_do = False
                    else:
                        depth += 1
                elif token in ("end", "until"):
                    depth -= 1
            if depth <= 0:
                return index + 1
        return len(code_lines)

    def _estimate_layout_end(self, lines: List[str], start_index: int) -> int:
        base_indent = len(lines[start_index]) - len(lines[start_index].lstrip())
        end_index = start_index
        for index in range(start_index + 1, len(lines)):
            stripped = lines[index].strip()
            if not stripped or stripped.startswith("--"):
                continue
            indent = len(lines[index]) - len(lines[index].lstrip())
            if indent <= base_indent:
                break
            end_index = index
        return end_index + 1

    def _extract_regex_imports(self, content: str) -> List[str]:
        imports: List[str] = []
        seen = set()
        patterns = (
            re.compile(r"^\s*(?:@testable\s+)?import\s+(?:qualified\s+)?([A-Za-z_][\w.*]*)"),
            re.compile(r"\brequire\s*\(?\s*[\"']([^\"']+)[\"']"),
            re.compile(r"^\s*#include\s*[<\"]([^>\"]+)[>\"]"),
            re.compile(r"^\s*using\s+(?:namespace\s+)?([A-Za-z_][\w:.]*)\s*;?"),
        )
        if self.language_name == "shell":
            # `source ./lib.sh` and POSIX `. ./lib.sh` both load another
            # script; capture the path so the snapshot import graph sees it.
            patterns = patterns + (
                re.compile(r"^\s*(?:source|\.)\s+[\"']?([^\s\"';]+)"),
            )
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(("//", "--", "/*", "*")) or stripped.startswith("#!",):
                continue
            for pattern in patterns:
                for match in pattern.finditer(line):
                    value = match.group(1).strip()
                    if not value or value in seen:
                        continue
                    seen.add(value)
                    imports.append(value)
                    if len(imports) >= 50:
                        return imports
        return imports

    def _extract_imports(self, content: str, syntax) -> List[str]:
        pattern = getattr(syntax, "import_pattern", None)
        if not pattern:
            return []
        imports: List[str] = []
        for match in re.finditer(pattern, content, re.MULTILINE):
            for value in match.groups():
                if value:
                    imports.append(value.strip())
                    break
        return imports[:50]

    def _extract_exports(self, content: str, syntax) -> List[str]:
        if syntax.name not in {"javascript", "typescript", "dart"}:
            return []

        exports: List[str] = []
        for line in content.splitlines():
            stripped = line.strip()
            if syntax.name in {"javascript", "typescript"}:
                match = re.match(
                    r"export\s+(?:default\s+)?(?:class|function|const|let|var|interface|type)?\s*(\w+)?",
                    stripped,
                )
                if match and match.group(1):
                    exports.append(match.group(1))
            elif syntax.name == "dart":
                match = re.match(r"(?:class|enum|mixin)\s+(\w+)", stripped)
                if match:
                    exports.append(match.group(1))
        return exports[:50]

    def _extract_line(self, lines: List[str], line_number: int) -> str:
        if line_number <= 0 or line_number > len(lines):
            return ""
        return lines[line_number - 1].strip()
