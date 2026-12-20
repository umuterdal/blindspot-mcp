"""Precision regression tests for SymbolResolver caller/reference edges.

Covers false-positive guards (comments/strings, declaration lines in other
files, substring matches, owner-scoped scan context) and path-consistency
guards between the deep-index lookup and the text-scan fallback.
"""

import os
import tempfile
import unittest


def _write(tmp, files):
    for rel, content in files.items():
        path = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)


def _resolver(tmp, files, language="python", build_index=False, framework=None):
    from blindspot.adapters.project_structure import get_project_structure
    from blindspot.adapters.symbol_resolver import SymbolResolver

    _write(tmp, files)
    yaml = f"language: {language}\n"
    if framework:
        yaml += f"framework: {framework}\n"
    with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as handle:
        handle.write(yaml)
    manager = None
    if build_index:
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        manager = SQLiteIndexManager()
        manager.set_project_path(tmp)
        if not manager.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
    return SymbolResolver(tmp, get_project_structure(tmp), index_manager=manager)


def _files(refs):
    return {item["file"] for item in refs.get("references", [])}


def _usages(refs):
    return [
        (item["file"], usage["line"], usage["type"])
        for item in refs.get("references", [])
        for usage in item.get("usages", [])
    ]


class CommentAndStringPrecisionTests(unittest.TestCase):
    """Mentions inside comments, docstrings and string literals are not edges."""

    def test_scan_ignores_python_comments_docstrings_and_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(tmp, {
                "app/models.py": "class User:\n    def save(self):\n        return 1\n",
                "app/comment_only.py": "def f():\n    # call save()\n    return 0\n",
                "app/inline_comment.py": "def h(x):\n    return x  # save() was removed\n",
                "app/string_only.py": "def g():\n    label = 'save'\n    log('save()')\n    return label\n",
                "app/docstring.py": (
                    'def d():\n'
                    '    """\n'
                    '    Calls save() on the user.\n'
                    '    """\n'
                    '    return 0\n'
                ),
                "app/real.py": (
                    "from app.models import User\n"
                    "def r(u: User):\n"
                    "    return u.save()\n"
                ),
            })
            refs = resolver.find_references("save", definition_file="app/models.py")
        self.assertEqual(_files(refs), {"app/real.py"})

    def test_blade_and_html_comments_are_not_scan_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(
                tmp,
                {
                    "app/A.php": "<?php\nclass A {\n    public function save() {}\n}\n",
                    "resources/views/card.blade.php": (
                        "{{-- call save() --}}\n"
                        "<!-- save() -->\n"
                        "{{ $user->save() }}\n"
                    ),
                },
                language="php",
                framework="laravel",
            )
            refs = resolver.find_references("save", definition_file="app/A.php")
        self.assertEqual(_files(refs), {"resources/views/card.blade.php"})
        usages = _usages(refs)
        self.assertEqual(len(usages), 1)
        self.assertEqual(usages[0][1], 3)

    def test_non_python_comment_styles_are_ignored(self):
        cases = (
            ("java", ".java", "class A { public void save() {} }\n",
             "class B { void run() {\n // save();\n /* save(); */\n String s = \"save()\";\n} }\n"),
            ("kotlin", ".kt", "class A {\n    fun save() {}\n}\n",
             "class B {\n fun run() {\n  // save()\n  val s = \"save()\"\n }\n}\n"),
            ("javascript", ".js", "class A { save() {} }\n",
             "class B {\n run() {\n  // this.save()\n  const s = `this.save()`;\n }\n}\n"),
            ("go", ".go", "package p\ntype A struct{}\nfunc (a *A) save() {}\n",
             "package p\nfunc run() {\n // save()\n s := `save()`\n _ = s\n}\n"),
            ("swift", ".swift", "class A {\n    func save() {}\n}\n",
             "class B {\n func run() {\n  // save()\n  let s = \"save()\"\n }\n}\n"),
        )
        for language, ext, definition, caller in cases:
            with self.subTest(language=language):
                with tempfile.TemporaryDirectory() as tmp:
                    resolver = _resolver(
                        tmp,
                        {"def" + ext: definition, "caller" + ext: caller},
                        language=language,
                    )
                    # Only caller files are scanned for comments; the
                    # definition file's own declaration is excluded by the
                    # declaration guard.
                    refs = resolver.find_references("save", definition_file="def" + ext)
                    self.assertNotIn("caller" + ext, _files(refs), refs)


class DeclarationLinePrecisionTests(unittest.TestCase):
    """Declaration lines in other files must not count as references."""

    def test_sibling_method_declarations_are_not_references_across_languages(self):
        cases = (
            ("python", ".py", "class User:\n    def save(self):\n        return 1\n",
             "class Order:\n    def save(self):\n        return 2\n", "save"),
            ("php", ".php", "<?php\nclass A {\n    public function save() {}\n}\n",
             "<?php\nclass B {\n    public function save() {}\n}\n", "save"),
            ("javascript", ".js", "class A {\n  save() {}\n}\n",
             "class B {\n  save() {}\n}\n", "save"),
            ("typescript", ".ts", "class A {\n  save(): void {}\n}\n",
             "class B {\n  save(): void {}\n}\n", "save"),
            ("java", ".java", "class A {\n    public void save() {}\n}\n",
             "class B {\n    public void save() {}\n}\n", "save"),
            ("csharp", ".cs", "public class A {\n    public void Save() {}\n}\n",
             "public class B {\n    public void Save() {}\n}\n", "Save"),
            ("kotlin", ".kt", "class A {\n    fun save() {}\n}\n",
             "class B {\n    fun save() {}\n}\n", "save"),
            ("swift", ".swift", "class A {\n    func save() {}\n}\n",
             "class B {\n    func save() {}\n}\n", "save"),
            ("go", ".go", "package p\ntype A struct{}\nfunc (a *A) save() {}\n",
             "package p\ntype B struct{}\nfunc (b *B) save() {}\n", "save"),
            ("ruby", ".rb", "class A\n  def save; end\nend\n",
             "class B\n  def save; end\nend\n", "save"),
            ("cpp", ".cpp", "class A {\npublic:\n    void save() {}\n};\n",
             "class B {\npublic:\n    void save() {}\n};\n", "save"),
        )
        for language, ext, definition, sibling, symbol in cases:
            with self.subTest(language=language):
                with tempfile.TemporaryDirectory() as tmp:
                    resolver = _resolver(
                        tmp,
                        {"def" + ext: definition, "sibling" + ext: sibling},
                        language=language,
                    )
                    refs = resolver.find_references(symbol, definition_file="def" + ext)
                    self.assertEqual(_files(refs), set(), refs)

    def test_call_statements_are_not_mistaken_for_declarations(self):
        from blindspot.adapters.symbol_resolver import SymbolResolver

        calls = (
            "return u.save()",
            "u.save()",
            "this.save()",
            "x = save()",
            "if (save()) {",
            "await save()",
            "$this->save();",
            "self.save()",
            "x = await save()",
        )
        for line in calls:
            with self.subTest(line=line):
                self.assertFalse(
                    SymbolResolver._is_symbol_declaration_line(line, "save"), line
                )

    def test_owner_lookup_excludes_sibling_class_scan_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(tmp, {
                "app/models.py": (
                    "class User:\n    def save(self):\n        return 1\n\n"
                    "class Order:\n    def save(self):\n        return 2\n"
                ),
                "app/user_service.py": (
                    "from app.models import User\n"
                    "def register(u: User):\n    return u.save()\n"
                ),
                "app/order_service.py": (
                    "from app.models import Order\n"
                    "def place(o: Order):\n    return o.save()\n"
                ),
            })
            user_refs = resolver.find_references(
                "save", definition_file="app/models.py", owner="User",
            )
            unqualified = resolver.find_references(
                "save", definition_file="app/models.py",
            )
        self.assertEqual(_files(user_refs), {"app/user_service.py"})
        # Unqualified lookup must still flag genuine ambiguous callers.
        self.assertEqual(
            _files(unqualified),
            {"app/order_service.py", "app/user_service.py"},
        )

    def test_owner_scan_context_ignores_import_of_sibling_and_owner_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(tmp, {
                "app/models.py": (
                    "class User:\n    def save(self):\n        return 1\n\n"
                    "class Order:\n    def save(self):\n        return 2\n"
                ),
                "app/order_service.py": (
                    "from app.models import User, Order\n"
                    "def place(o: Order):\n"
                    "    return o.save()\n"
                ),
                "app/user_service.py": (
                    "from app.models import User, Order\n"
                    "def register(u: User):\n"
                    "    return u.save()\n"
                ),
                "app/flags.py": (
                    "from app.models import UserService\n"
                    "def flag(s: UserService):\n"
                    "    return s.save()\n"
                ),
            })
            refs = resolver.find_references(
                "save", definition_file="app/models.py", owner="User",
            )
        self.assertEqual(_files(refs), {"app/user_service.py"})


    def test_owner_qualified_lookup_keeps_template_callers(self):
        """Owner-qualified lookup must not drop template callers.

        Blade templates call PHP models through receiver variables
        (``{{ $pricing->rateFor(1) }}``); the owner class name does not
        appear on the line, so a strict owner-context check would silently
        drop the template caller.
        """
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(
                tmp,
                {
                    "app/Services/PricingService.php": (
                        "<?php\nclass PricingService {\n"
                        "    public function rateFor($tier) { return 1; }\n}\n"
                    ),
                    "app/Http/Controllers/CheckoutController.php": (
                        "<?php\nclass CheckoutController {\n"
                        "    public function show(PricingService $pricing) {\n"
                        "        return $pricing->rateFor(1);\n"
                        "    }\n}\n"
                    ),
                    "resources/views/checkout.blade.php": (
                        "{{-- owner-qualified blade reference --}}\n"
                        "{{ $pricing->rateFor(1) }}\n"
                    ),
                },
                language="php",
                framework="laravel",
            )
            owner_refs = resolver.find_references(
                "rateFor",
                definition_file="app/Services/PricingService.php",
                owner="PricingService",
            )
        files = _files(owner_refs)
        self.assertIn("resources/views/checkout.blade.php", files, owner_refs)
        self.assertIn("app/Http/Controllers/CheckoutController.php", files, owner_refs)


class SubstringPrecisionTests(unittest.TestCase):
    """`save` must not match `save_all`, `unsaved` or `saveas`."""

    def test_scan_does_not_match_substrings(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(tmp, {
                "app/models.py": "class User:\n    def save(self):\n        return 1\n",
                "app/substrings.py": (
                    "def s():\n"
                    "    save_all()\n"
                    "    print('unsaved')\n"
                    "    saveas()\n"
                    "    u.save_all()\n"
                    "    return 0\n"
                ),
            })
            refs = resolver.find_references("save", definition_file="app/models.py")
        self.assertEqual(_files(refs), set(), refs)

    def test_index_call_site_skips_comments_strings_and_substrings(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(
                tmp,
                {
                    "app/models.py": "class User:\n    def save(self):\n        return 1\n",
                    "app/svc.py": (
                        "from app.models import User\n"
                        "def run(u: User):\n"
                        "    # u.save() old comment\n"
                        "    msg = 'u.save()'\n"
                        "    u.save_all()\n"
                        "    return u.save()\n"
                    ),
                },
                build_index=True,
            )
            refs = resolver.find_references("save", definition_file="app/models.py")
        usages = _usages(refs)
        self.assertEqual(len(usages), 1, refs)
        self.assertEqual(usages[0], ("app/svc.py", 6, "method_call"))


class SameFileAndAssignmentTests(unittest.TestCase):
    """Same-file callers stay excluded in both paths; assignment != call."""

    def _project(self):
        return {
            "app/core.py": (
                "def foo():\n"
                "    return 1\n\n"
                "def holder():\n"
                "    ref = foo\n"
                "    return ref\n\n"
                "def caller():\n"
                "    return foo()\n"
            ),
            "app/other.py": (
                "from app.core import foo\n\n"
                "def use():\n"
                "    return foo()\n"
            ),
        }

    def test_same_file_callers_excluded_consistently_between_paths(self):
        outcomes = []
        for build_index in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                resolver = _resolver(
                    tmp, self._project(), build_index=build_index,
                )
                refs = resolver.find_references("foo", definition_file="app/core.py")
                change = resolver.get_symbol_change_context("app/core.py", "foo")
                outcomes.append((
                    sorted(_files(refs)),
                    [item["file"] for item in change["direct_callers"]],
                ))
        scan_outcome, index_outcome = outcomes
        self.assertEqual(scan_outcome[1], ["app/other.py"])
        self.assertEqual(index_outcome[1], ["app/other.py"])
        # Both paths include the definition file in raw refs only if the
        # index has a self-edge; direct_callers must stay external in both.
        self.assertNotIn("app/core.py", index_outcome[1])

    def test_assignment_is_distinct_from_call_in_scan_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolver = _resolver(tmp, {
                "app/core.py": "def foo():\n    return 1\n",
                "app/ref_only.py": (
                    "from app.core import foo\n"
                    "def use_ref():\n"
                    "    fn = foo\n"
                    "    return fn\n"
                ),
                "app/call_only.py": (
                    "from app.core import foo\n"
                    "def use_call():\n"
                    "    return foo()\n"
                ),
            })
            refs = resolver.find_references("foo", definition_file="app/core.py")
        by_file = {
            item["file"]: {usage["type"] for usage in item["usages"]}
            for item in refs["references"]
        }
        self.assertIn("reference", by_file["app/ref_only.py"])
        self.assertNotIn("function_call", by_file["app/ref_only.py"])
        self.assertIn("function_call", by_file["app/call_only.py"])


if __name__ == "__main__":
    unittest.main()
