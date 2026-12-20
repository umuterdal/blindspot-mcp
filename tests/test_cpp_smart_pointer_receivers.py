"""Regression tests for C++ smart-pointer receiver typing.

``std::unique_ptr<Wallet>`` / ``std::shared_ptr<Wallet>`` /
``std::weak_ptr<Wallet>`` parameters and locals, plus ``auto w =
std::make_unique<Wallet>()`` / ``make_shared<Wallet>()`` locals, resolve
``w->pay()`` to ``Wallet.pay``. Unknown or template-parameter inner types
must not be guessed into another class, and smart-pointer factory calls
must not leak as pending calls of their own.
"""

import os
import sqlite3
import tempfile
import unittest

from blindspot.indexing.strategies.cpp_strategy import CParsingStrategy


def _pending(content, path="cpp/sample.cpp"):
    strategy = CParsingStrategy()
    _symbols, file_info = strategy.parse_file(path, content.lstrip("\n"))
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content.lstrip("\n"))
        mgr = SQLiteIndexManager()
        mgr.set_project_path(tmp.name)
        if not mgr.build_index(force_rebuild=True):
            raise AssertionError("build_index failed")
        with sqlite3.connect(mgr.index_path) as conn:
            rows = conn.execute(
                """
                SELECT sc.path, s_caller.short_name,
                       cl.path, s_called.short_name
                FROM refs r
                JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                JOIN files sc ON sc.id = s_caller.file_id
                JOIN files cl ON cl.id = s_called.file_id
                """
            ).fetchall()
        return {(r[0], r[1], r[2], r[3]) for r in rows}
    finally:
        tmp.cleanup()


_WALLET = """
#include <memory>
class Wallet { public: void pay(); };
void Wallet::pay() {}
"""


class CppSmartPointerReceiverTests(unittest.TestCase):
    def test_unique_ptr_parameter_resolves(self):
        pending = _pending(_WALLET + """
void run(std::unique_ptr<Wallet> w) { w->pay(); }
void runRef(std::unique_ptr<Wallet>& w) { w->pay(); }
void runShort(unique_ptr<Wallet> w) { w->pay(); }
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertIn(("runRef", "Wallet.pay"), pending)
        self.assertIn(("runShort", "Wallet.pay"), pending)
        self.assertNotIn(("run", "std.unique_ptr<Wallet>.pay"), pending)

    def test_shared_ptr_parameter_resolves(self):
        pending = _pending(_WALLET + """
void run2(std::shared_ptr<Wallet> w) { w->pay(); }
void runConst(const std::shared_ptr<Wallet>& w) { w->pay(); }
void runWeak(std::weak_ptr<Wallet> w) { w->pay(); }
""")
        self.assertIn(("run2", "Wallet.pay"), pending)
        self.assertIn(("runConst", "Wallet.pay"), pending)
        self.assertIn(("runWeak", "Wallet.pay"), pending)
        self.assertNotIn(("run2", "std.shared_ptr<Wallet>.pay"), pending)

    def test_make_unique_auto_local_resolves_and_factory_not_pending(self):
        pending = _pending(_WALLET + """
void run3() { auto w = std::make_unique<Wallet>(); w->pay(); }
void runArgs() { auto w = std::make_unique<Wallet>(1); w->pay(); }
""")
        self.assertIn(("run3", "Wallet.pay"), pending)
        self.assertIn(("runArgs", "Wallet.pay"), pending)
        for caller, called in pending:
            self.assertNotIn("make_unique", called)
        self.assertNotIn(("run3", "pay"), pending)

    def test_make_shared_auto_local_resolves(self):
        pending = _pending(_WALLET + """
void run4() { auto w = std::make_shared<Wallet>(); w->pay(); }
void run4b() { auto w = make_shared<Wallet>(); w->pay(); }
""")
        self.assertIn(("run4", "Wallet.pay"), pending)
        self.assertIn(("run4b", "Wallet.pay"), pending)
        for caller, called in pending:
            self.assertNotIn("make_shared", called)

    def test_unknown_and_template_parameter_not_guessed(self):
        pending = _pending(_WALLET + """
template <typename T>
void runT(std::unique_ptr<T> w) { w->pay(); }
void runUnknown(std::unique_ptr<Unknown> w) { w->pay(); }
""")
        self.assertNotIn(("runT", "Wallet.pay"), pending)
        self.assertNotIn(("runUnknown", "Wallet.pay"), pending)

    def test_cross_file_smart_pointer_refs(self):
        edges = _build_edges({
            "cpp/a.hpp": "class Wallet { public: void pay(); };\n",
            "cpp/a.cpp": "#include \"a.hpp\"\nvoid Wallet::pay() {}\n",
            "cpp/b.cpp": (
                "#include <memory>\n"
                "#include \"a.hpp\"\n"
                "void run(std::unique_ptr<Wallet> w) { w->pay(); }\n"
                "void run2(std::shared_ptr<Wallet> w) { w->pay(); }\n"
                "void run3() { auto w = std::make_unique<Wallet>(); w->pay(); }\n"
                "void run4() { auto w = std::make_shared<Wallet>(); w->pay(); }\n"
                "void runT(std::unique_ptr<T> w) { w->pay(); }\n"
            ),
        })
        for caller in ("run", "run2", "run3", "run4"):
            self.assertIn(("cpp/b.cpp", caller, "cpp/a.cpp", "Wallet.pay"), edges)
        self.assertNotIn(("cpp/b.cpp", "runT", "cpp/a.cpp", "Wallet.pay"), edges)

    def test_get_and_deref_receivers_resolve_pointee(self):
        pending = _pending(_WALLET + """
void run(std::unique_ptr<Wallet> w) { w.get()->pay(); }
void run2(std::shared_ptr<Wallet> w) { (*w).pay(); }
void run3(Wallet* w) { w->pay(); }
void runUnknown(Wallet* w) { w->unknown(); }
""")
        self.assertIn(("run", "Wallet.pay"), pending)
        self.assertIn(("run2", "Wallet.pay"), pending)
        self.assertIn(("run3", "Wallet.pay"), pending)
        self.assertIn(("runUnknown", "Wallet.unknown"), pending)


if __name__ == "__main__":
    unittest.main()
