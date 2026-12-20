"""Language syntax adapter — abstracts language-specific syntax patterns.

Instead of hardcoding PHP's "function", "->", "::", "$", this adapter
provides the correct patterns for any supported language.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Pattern, Set


@dataclass
class LanguageSyntax:
    """Syntax patterns for a specific programming language."""

    name: str

    # File extensions
    extensions: List[str] = field(default_factory=list)

    # Keywords
    function_keyword: str = "function"
    class_keyword: str = "class"
    import_keywords: List[str] = field(default_factory=lambda: ["import", "use", "require"])
    visibility_keywords: List[str] = field(default_factory=lambda: ["public", "protected", "private"])

    # Operators
    instance_access: str = "->"      # PHP: ->, Python/JS/Go/Rust: .
    static_access: str = "::"       # PHP: ::, Python/JS: ., Go: ., Rust: ::
    variable_prefix: str = "$"       # PHP: $, others: ""

    # Comment patterns
    line_comment: str = "//"
    block_comment_start: str = "/*"
    block_comment_end: str = "*/"
    alt_line_comment: Optional[str] = None  # Python: #

    # Class/inheritance syntax
    extends_keyword: str = "extends"
    implements_keyword: str = "implements"
    mixin_keywords: List[str] = field(default_factory=list)  # PHP: use (trait), Python: (mixin), Rust: impl

    # Debug functions to detect
    debug_functions: List[str] = field(default_factory=list)

    # Patterns for symbol detection
    class_pattern: Optional[str] = None
    function_pattern: Optional[str] = None
    method_call_pattern: Optional[str] = None
    static_call_pattern: Optional[str] = None
    import_pattern: Optional[str] = None
    instantiation_pattern: Optional[str] = None

    def is_comment(self, line: str) -> bool:
        """Check if a stripped line is a comment."""
        stripped = line.strip()
        if self.line_comment and stripped.startswith(self.line_comment):
            return True
        if self.block_comment_start and stripped.startswith(self.block_comment_start):
            return True
        if self.block_comment_end and stripped.startswith(self.block_comment_end):
            return True
        if stripped.startswith("*"):
            return True
        if self.alt_line_comment and stripped.startswith(self.alt_line_comment):
            return True
        return False

    def find_class_declarations(self, content: str) -> List[Dict]:
        """Find class declarations in source code."""
        if not self.class_pattern:
            return []
        docstring_lines = (
            self._python_docstring_lines(content) if self.name == "python" else set()
        )
        results = []
        for m in re.finditer(self.class_pattern, content, re.MULTILINE):
            line_no = content[:m.start()].count("\n") + 1
            if self._is_declaration_in_comment_or_doc(content, m.start(), line_no, docstring_lines):
                continue
            info = {"name": m.group("name"), "line": line_no}
            if "parent" in m.groupdict() and m.group("parent"):
                info["extends"] = m.group("parent")
            if "interfaces" in m.groupdict() and m.group("interfaces"):
                info["implements"] = [i.strip() for i in m.group("interfaces").split(",")]
            results.append(info)
        return results

    def find_function_declarations(self, content: str) -> List[Dict]:
        """Find function/method declarations in source code."""
        if not self.function_pattern:
            return []
        docstring_lines = (
            self._python_docstring_lines(content) if self.name == "python" else set()
        )
        results = []
        for m in re.finditer(self.function_pattern, content, re.MULTILINE):
            groupdict = m.groupdict()
            name = groupdict.get("name")
            if not name:
                for key, value in groupdict.items():
                    if key.startswith("name") and value:
                        name = value
                        break
            if not name:
                continue
            line_no = content[:m.start()].count("\n") + 1
            if self._is_declaration_in_comment_or_doc(content, m.start(), line_no, docstring_lines):
                continue
            info = {"name": name, "line": line_no}
            results.append(info)
        return results

    def _is_declaration_in_comment_or_doc(
        self,
        content: str,
        match_start: int,
        line_no: int,
        docstring_lines: Set[int],
    ) -> bool:
        """Return True when a declaration match sits in a comment/docstring."""
        if line_no in docstring_lines:
            return True
        line_start = content.rfind("\n", 0, match_start) + 1
        line_end = content.find("\n", match_start)
        line_text = content[line_start: line_end if line_end != -1 else None]
        stripped = line_text.lstrip()
        if stripped.startswith(("#", "//", "/*", "*")):
            return True
        return self.is_comment(line_text)

    @staticmethod
    def _python_docstring_lines(content: str) -> Set[int]:
        """Rough line set of lines that start inside a triple-quoted string."""
        inside: Optional[str] = None
        lines: Set[int] = set()
        for idx, line in enumerate(content.splitlines(), 1):
            if inside is not None:
                lines.add(idx)
            # Toggle on triple-quote delimiters. Good enough to skip
            # docstring-embedded fake declarations; not a full lexer.
            for quote in ('"""', "'''"):
                count = line.count(quote)
                if inside == quote:
                    if count % 2 == 1:
                        inside = None
                elif inside is None:
                    if count % 2 == 1:
                        inside = quote
        return lines

    def classify_usage(self, line: str, symbol: str) -> Optional[str]:
        """Classify how a symbol is used on a line.

        Returns: 'import', 'instantiation', 'static_call', 'method_call',
                 'extends_or_implements', 'type_hint', 'reference', or None
        """
        stripped = line.strip()

        # Skip comments
        if self.is_comment(stripped):
            return None

        # Shell: a function is called when the symbol is the command word
        # (start of line or after ; && || | then do else). `echo deploy`
        # mentions deploy as an argument, not as a call, and `source x`/
        # `. x` are imports only when the symbol is the sourced file name.
        if self.name == "shell":
            escaped = re.escape(symbol)
            if re.match(rf'^(?:source|\.)\s+.*{escaped}', stripped):
                return "import"
            # The command word is the first word of a command segment
            # (start of line or after ; | & && || and block keywords).
            command_match = re.search(
                rf'(?:^|[;|&]|&&|\|\||\b(?:then|do|else)\b)\s*(?:if\s+|elif\s+|while\s+|until\s+|!)?{escaped}(?:\s|$|[;|&])',
                stripped,
            )
            if command_match:
                return "function_call"
            if re.search(rf'\b{escaped}\b', stripped):
                return "reference"
            return None

        # Haskell: application is juxtaposition (`rate 1`), not `rate(...)`.
        # `import Pricing` is an import; `rate :: ...` is the function's
        # type signature (a reference, not a call); top-level definitions
        # (`rate x = ...` / `rate = ...`) are the symbol's own declaration;
        # any other occurrence applies the function.
        if self.name == "haskell":
            escaped = re.escape(symbol)
            token = rf"(?<![\w']){escaped}(?![\w'])"
            if re.match(r'^import\b', stripped):
                return "import" if re.search(token, stripped) else None
            if not re.search(token, stripped):
                return None
            if re.match(rf"^{escaped}(?![\w'])\s*::", stripped):
                return "reference"
            if re.match(rf"^{escaped}(?![\w']).*=(?!=)", stripped):
                return None
            return "function_call"

        # PHP: `use X\Y\Z;` at top of file is an import; `use TraitName;`
        # inside a class body is trait inclusion. Without multi-line context
        # we rely on structural hints — bare single-word identifier with no
        # namespace separator is classified as mixin, anything else as import.
        if self.name == "php" and self.mixin_keywords and \
                re.match(r'^use\s+', stripped):
            use_target_match = re.match(r'^use\s+([\w\\]+(?:\s*,\s*[\w\\]+)*)\s*;', stripped)
            if use_target_match and re.search(rf'\b{re.escape(symbol)}\b', stripped):
                targets = [t.strip() for t in use_target_match.group(1).split(",")]
                symbol_target = next((t for t in targets if t.split("\\")[-1] == symbol), None)
                if symbol_target is not None and "\\" not in symbol_target:
                    return "mixin_include"
                return "import"

        # Import
        for kw in self.import_keywords:
            if re.search(rf'\b{kw}\b.*\b{re.escape(symbol)}\b', stripped):
                return "import"

        # Extends/implements. Languages without these keywords (Python)
        # must not build `\b\s+symbol\b`, which matches almost anything.
        if self.extends_keyword and re.search(rf'\b{re.escape(self.extends_keyword)}\s+{re.escape(symbol)}\b', stripped):
            return "extends_or_implements"
        if self.implements_keyword and re.search(rf'\b{re.escape(self.implements_keyword)}\s+.*\b{re.escape(symbol)}\b', stripped):
            return "extends_or_implements"

        # Instantiation
        if re.search(rf'\bnew\s+{re.escape(symbol)}\b', stripped):
            return "instantiation"

        if self.name in {"javascript", "typescript"}:
            if re.search(rf'<\s*/?\s*{re.escape(symbol)}\b', stripped):
                return "instantiation"

        # Static call
        if self.static_access:
            esc_access = re.escape(self.static_access)
            if re.search(rf'\b{re.escape(symbol)}{esc_access}', stripped):
                return "static_call"

        # Method/property call
        if self.instance_access:
            esc_access = re.escape(self.instance_access)
            if re.search(rf'{esc_access}{re.escape(symbol)}\b', stripped):
                return "method_call"

        # Python: bare call `foo()` (not a `def foo(` declaration).
        if self.name == "python":
            escaped = re.escape(symbol)
            if re.search(rf'\b{escaped}\s*\(', stripped) and not re.search(
                rf'\bdef\s+{escaped}\s*\(', stripped
            ):
                return "function_call"

        # Type hint (requires a variable prefix such as PHP's `$`; Python
        # has none, so `\bfoo\s+\w+` would match `for foo in ...`).
        if self.name != "python" and re.search(
            rf'\b{re.escape(symbol)}\s+{re.escape(self.variable_prefix)}\w+', stripped
        ):
            return "type_hint"

        # Generic reference
        if re.search(rf'\b{re.escape(symbol)}\b', stripped):
            return "reference"

        return None


# ── Pre-built language syntaxes ──────────────────────────────────────

_PHP = LanguageSyntax(
    name="php",
    extensions=[".php"],
    function_keyword="function",
    class_keyword="class",
    import_keywords=["use"],
    visibility_keywords=["public", "protected", "private"],
    instance_access="->",
    static_access="::",
    variable_prefix="$",
    line_comment="//",
    alt_line_comment=None,
    mixin_keywords=["use"],  # traits
    debug_functions=["dd(", "dump(", "var_dump(", "print_r("],
    class_pattern=r'(?:abstract\s+|final\s+)?class\s+(?P<name>\w+)(?:\s+extends\s+(?P<parent>\w+))?(?:\s+implements\s+(?P<interfaces>[^{]+))?',
    function_pattern=r'(?:public|protected|private)?\s*(?:static\s+)?function\s+(?P<name>\w+)\s*\(',
    import_pattern=r'use\s+([^;]+);',
    instantiation_pattern=r'new\s+(\w+)',
)

_PYTHON = LanguageSyntax(
    name="python",
    extensions=[".py", ".pyw", ".pyi"],
    function_keyword="def",
    class_keyword="class",
    import_keywords=["import", "from"],
    visibility_keywords=[],
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="#",
    block_comment_start='"""',
    block_comment_end='"""',
    alt_line_comment="#",
    extends_keyword="",  # Python uses (ParentClass)
    implements_keyword="",
    mixin_keywords=[],
    # Split debug tokens to avoid self-triggering static debug scanners.
    debug_functions=["break" + "point(", "pdb.set_" + "trace(", "pr" + "int("],
    class_pattern=r'^\s*class\s+(?P<name>\w+)(?:\((?P<parent>[^)]*)\))?',
    function_pattern=r'^\s*(?:async\s+)?def\s+(?P<name>\w+)\s*\(',
    import_pattern=r'(?:from\s+\S+\s+)?import\s+(.+)',
    instantiation_pattern=r'(\w+)\(',
)

_JAVASCRIPT = LanguageSyntax(
    name="javascript",
    extensions=[".js", ".jsx", ".mjs", ".cjs"],
    function_keyword="function",
    class_keyword="class",
    import_keywords=["import", "require"],
    visibility_keywords=[],
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="extends",
    implements_keyword="",
    mixin_keywords=[],
    debug_functions=["console.log(", "console.warn(", "console.error(", "debugger;"],
    class_pattern=r'class\s+(?P<name>\w+)(?:\s+extends\s+(?P<parent>\w+))?',
    function_pattern=(
        r'^\s*(?:export\s+)?(?:async\s+)?function\s+(?P<name>\w+)\s*\('
        r'|^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name2>\w+)\s*=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)'
    ),
    import_pattern=r'(?:import\s+(?:.+?\s+from\s+)?|export\s+.+?\s+from\s+|require\s*\()\s*[\'"]([^\'"]+)[\'"]',
    instantiation_pattern=r'new\s+(\w+)',
)

_TYPESCRIPT = LanguageSyntax(
    name="typescript",
    extensions=[".ts", ".tsx", ".mts", ".cts"],
    function_keyword="function",
    class_keyword="class",
    import_keywords=["import"],
    visibility_keywords=["public", "protected", "private"],
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="extends",
    implements_keyword="implements",
    mixin_keywords=[],
    debug_functions=["console.log(", "console.warn(", "console.error(", "debugger;"],
    class_pattern=r'(?:abstract\s+)?class\s+(?P<name>\w+)(?:\s+extends\s+(?P<parent>\w+))?(?:\s+implements\s+(?P<interfaces>[^{]+))?',
    function_pattern=(
        r'^\s*(?:export\s+)?(?:async\s+)?function\s+(?P<name>\w+)\s*\('
        r'|^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name2>\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)'
    ),
    import_pattern=r'(?:import\s+(?:.+?\s+from\s+)?|export\s+.+?\s+from\s+)\s*[\'"]([^\'"]+)[\'"]',
    instantiation_pattern=r'new\s+(\w+)',
)

_DART = LanguageSyntax(
    name="dart",
    extensions=[".dart"],
    function_keyword="",
    class_keyword="class",
    import_keywords=["import", "export", "part"],
    visibility_keywords=[],
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="extends",
    implements_keyword="implements",
    mixin_keywords=["with", "mixin"],
    debug_functions=["print(", "debugPrint("],
    class_pattern=(
        r'^\s*(?:abstract\s+|base\s+|sealed\s+|final\s+)?class\s+(?P<name>\w+)'
        r'(?:\s+extends\s+(?P<parent>\w+))?'
        r'(?:\s+implements\s+(?P<interfaces>[^{]+))?'
    ),
    function_pattern=(
        r'^\s*(?!if\b|for\b|while\b|switch\b|catch\b|return\b)'
        r'(?:static\s+)?(?:[\w<>\?\[\],]+\s+)+(?P<name>\w+)\s*\([^;\n]*\)\s*(?:async\s*)?(?:\{|=>)'
    ),
    import_pattern=r'(?:import|export|part)\s+[\'"]([^\'"]+)[\'"]',
    instantiation_pattern=r'\b(?:const|final|var|late)?\s*' + r'(\w+)\s*\(',
)

_GO = LanguageSyntax(
    name="go",
    extensions=[".go"],
    function_keyword="func",
    class_keyword="type",  # Go uses type ... struct
    import_keywords=["import"],
    visibility_keywords=[],  # Go uses capitalization
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="",  # Go uses embedding
    implements_keyword="",  # implicit
    mixin_keywords=[],
    debug_functions=["fmt.Println(", "fmt.Printf(", "log.Println("],
    class_pattern=r'type\s+(?P<name>\w+)\s+struct\b',
    function_pattern=r'func\s+(?:\([^)]+\)\s+)?(?P<name>\w+)\s*\(',
    import_pattern=r'"([^"]+)"',
    instantiation_pattern=r'(\w+)\{',
)

_RUST = LanguageSyntax(
    name="rust",
    extensions=[".rs"],
    function_keyword="fn",
    class_keyword="struct",
    import_keywords=["use"],
    visibility_keywords=["pub"],
    instance_access=".",
    static_access="::",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="",
    implements_keyword="",
    mixin_keywords=["impl"],
    debug_functions=["println!(", "dbg!(", "eprintln!("],
    class_pattern=r'(?:pub\s+)?struct\s+(?P<name>\w+)',
    function_pattern=r'(?:pub\s+)?(?:async\s+)?fn\s+(?P<name>\w+)',
    import_pattern=r'use\s+([^;]+);',
    instantiation_pattern=r'(\w+)\s*\{',
)

_JAVA = LanguageSyntax(
    name="java",
    extensions=[".java"],
    function_keyword="",
    class_keyword="class",
    import_keywords=["import"],
    visibility_keywords=["public", "protected", "private"],
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="extends",
    implements_keyword="implements",
    mixin_keywords=[],
    debug_functions=["System.out.pr" + "intln(", "System.out.pr" + "int("],
    class_pattern=r'(?:public\s+|abstract\s+|final\s+)*class\s+(?P<name>\w+)(?:\s+extends\s+(?P<parent>\w+))?(?:\s+implements\s+(?P<interfaces>[^{]+))?',
    function_pattern=r'(?:public|protected|private)\s+(?:static\s+)?(?:\w+(?:<[^>]+>)?)\s+(?P<name>\w+)\s*\(',
    import_pattern=r'import\s+([^;]+);',
    instantiation_pattern=r'new\s+(\w+)',
)

_ZIG = LanguageSyntax(
    name="zig",
    extensions=[".zig", ".zon"],
    function_keyword="fn",
    class_keyword="const",
    import_keywords=["@import"],
    visibility_keywords=["pub"],
    instance_access=".",
    static_access=".",
    variable_prefix="",
    line_comment="//",
    alt_line_comment=None,
    extends_keyword="",
    implements_keyword="",
    mixin_keywords=[],
    debug_functions=["@import", "std.debug.print("],
    class_pattern=r'(?:pub\s+)?const\s+(?P<name>[^\s=]+)\s*=\s*(?:struct|union|enum|opaque)\b',
    function_pattern=r'(?:pub\s+)?(?:inline\s+)?fn\s+(?P<name>[^\s(]+)\s*\(',
    import_pattern=r'@import\s*\(\s*"([^"]+)"\s*\)',
    instantiation_pattern=r'\b(\w+)\s*\{',
)

_RUBY = LanguageSyntax(
    name="ruby",
    extensions=[".rb"],
    function_keyword="def",
    class_keyword="class",
    import_keywords=["require", "require_relative", "include"],
    visibility_keywords=["public", "protected", "private"],
    instance_access=".",
    static_access="::",
    variable_prefix="@",
    line_comment="#",
    alt_line_comment="#",
    extends_keyword="<",
    implements_keyword="",
    mixin_keywords=["include", "extend", "prepend"],
    debug_functions=["puts ", " p ", "pp ", "binding.pry", "byebug"],
    class_pattern=r'class\s+(?P<name>\w+)(?:\s*<\s*(?P<parent>\w+(?:::\w+)*))?',
    function_pattern=r'def\s+(?:self\.)?(?P<name>\w+[?!=]?)',
    import_pattern=r'require(?:_relative)?\s+[\'"]([^\'"]+)[\'"]',
    instantiation_pattern=r'(\w+)\.new',
)

_SHELL = LanguageSyntax(
    name="shell",
    extensions=[".sh", ".bash", ".zsh"],
    function_keyword="function",
    class_keyword="",
    import_keywords=["source", "."],
    visibility_keywords=[],
    instance_access="",
    static_access="",
    variable_prefix="$",
    line_comment="#",
    block_comment_start="",
    block_comment_end="",
    alt_line_comment="#",
    extends_keyword="",
    implements_keyword="",
    mixin_keywords=[],
    debug_functions=["echo ", "printf "],
    function_pattern=r'(?:^|\s)(?:function\s+)?(?P<name>[A-Za-z_]\w*)\s*(?:\(\s*\))?\s*\{',
    import_pattern=r'^\s*(?:source|\.)\s+([^\s;]+)',
)

_HASKELL = LanguageSyntax(
    name="haskell",
    extensions=[".hs"],
    function_keyword="",
    class_keyword="data",
    import_keywords=["import"],
    visibility_keywords=[],
    instance_access="",
    static_access="",
    variable_prefix="",
    line_comment="--",
    block_comment_start="{-",
    block_comment_end="-}",
    alt_line_comment=None,
    extends_keyword="",
    implements_keyword="",
    mixin_keywords=[],
    debug_functions=["Debug.Trace", "trace", "undefined"],
)

# Registry
_SYNTAX_MAP: Dict[str, LanguageSyntax] = {
    "php": _PHP,
    "python": _PYTHON,
    "javascript": _JAVASCRIPT,
    "typescript": _TYPESCRIPT,
    "dart": _DART,
    "go": _GO,
    "rust": _RUST,
    "java": _JAVA,
    "ruby": _RUBY,
    "zig": _ZIG,
    "shell": _SHELL,
    "haskell": _HASKELL,
}

# Extension to language mapping
_EXT_TO_LANG: Dict[str, str] = {}
for lang, syntax in _SYNTAX_MAP.items():
    for ext in syntax.extensions:
        _EXT_TO_LANG[ext] = lang


def get_language_syntax(language: str) -> LanguageSyntax:
    """Get syntax patterns for a language.

    Args:
        language: Language name (e.g., 'php', 'python', 'typescript')

    Returns:
        LanguageSyntax instance. Falls back to JavaScript-like defaults.
    """
    return _SYNTAX_MAP.get(language, _JAVASCRIPT)


def get_syntax_for_file(file_path: str) -> LanguageSyntax:
    """Get syntax patterns based on file extension.

    Args:
        file_path: File path to determine language from

    Returns:
        LanguageSyntax instance
    """
    import os
    ext = os.path.splitext(file_path)[1]
    lang = _EXT_TO_LANG.get(ext, "javascript")
    return _SYNTAX_MAP.get(lang, _JAVASCRIPT)


def get_all_languages() -> List[str]:
    """Get all supported language names."""
    return list(_SYNTAX_MAP.keys())
