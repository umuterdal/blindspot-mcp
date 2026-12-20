import os
import sqlite3
import tempfile
import unittest


class DartConstructorAndAccessorTests(unittest.TestCase):
    """Const/named-factory constructors, getters, enums and extension `on`."""

    def test_dart_constructors_getters_and_enum(self):
        from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

        strategy = DartParsingStrategy()
        content = (
            "enum Tier { basic, vip }\n"
            "class Screen extends StatefulWidget {\n"
            "  final String title;\n"
            "  const Screen({Key? key, required this.title}) : super(key: key);\n"
            "  factory Screen.fromJson(Map<String, dynamic> json) {\n"
            "    return Screen(title: json['t']);\n"
            "  }\n"
            "  String get label => title;\n"
            "  set label(String v) { title = v; }\n"
            "  Screen copyWith({String? title}) => Screen(title: title ?? this.title);\n"
            "  Widget build(BuildContext context) {\n"
            "    return Text(label);\n"
            "  }\n"
            "}\n"
        )
        symbols, file_info = strategy.parse_file("lib/screen.dart", content)
        by_name = {k.split("::")[-1]: v for k, v in symbols.items()}

        self.assertEqual(by_name["Tier"].type, "enum")
        self.assertEqual(by_name["Screen.Screen"].type, "constructor")
        self.assertEqual(by_name["Screen.Screen"].line, 4)
        self.assertEqual(by_name["Screen.fromJson"].type, "constructor")
        self.assertEqual(by_name["Screen.fromJson"].end_line, 7)
        self.assertEqual(by_name["Screen.label"].type, "method")
        self.assertEqual(by_name["Screen.label"].line, 8)
        # `Screen copyWith(...)` must stay a regular method, not a ctor.
        self.assertEqual(by_name["Screen.copyWith"].type, "method")
        self.assertNotIn("Screen.Screen", by_name.get("Screen.Screen", by_name["Screen.Screen"]).signature)
        self.assertEqual(file_info.symbols["methods"].count("Screen.label"), 1)

    def test_dart_extension_on_is_not_named_class(self):
        from blindspot.indexing.strategies.dart_strategy import DartParsingStrategy

        symbols, _ = DartParsingStrategy().parse_file(
            "lib/ext.dart",
            "extension StringExt on String {\n"
            "  bool isBlank() => trim().isEmpty;\n"
            "}\n",
        )
        names = {k.split("::")[-1] for k in symbols}
        self.assertIn("StringExt", names)
        self.assertIn("StringExt.isBlank", names)
        self.assertNotIn("on", names)

    def test_dart_constructor_call_resolves_to_class(self):
        from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".blindspot.yaml"), "w", encoding="utf-8") as f:
                f.write("language: dart\n")
            with open(os.path.join(tmp, "screen.dart"), "w", encoding="utf-8") as f:
                f.write(
                    "class Screen {\n"
                    "  const Screen();\n"
                    "  factory Screen.fromJson(Map<String, dynamic> json) {\n"
                    "    return Screen();\n"
                    "  }\n"
                    "}\n"
                )
            mgr = SQLiteIndexManager()
            mgr.set_project_path(tmp)
            self.assertTrue(mgr.build_index(force_rebuild=True))
            with sqlite3.connect(mgr.index_path) as conn:
                refs = conn.execute(
                    "SELECT caller_symbol_id, called_symbol_id FROM refs"
                ).fetchall()
        pairs = {(r[0].split("::")[-1], r[1].split("::")[-1]) for r in refs}
        self.assertIn(("Screen.fromJson", "Screen"), pairs)


if __name__ == "__main__":
    unittest.main()
