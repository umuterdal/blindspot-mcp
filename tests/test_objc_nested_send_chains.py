"""Objective-C nested message-send return-type chain tests.

``[[w self2] pay]`` where ``w`` is a ``Wallet *`` and ``Wallet`` declares
``- (Wallet *)self2;`` resolves the outer send to ``Wallet.pay``. Same-file
``[self makeWallet]`` chains resolve similarly; unknown selectors or unknown
receivers must not guess. Method declarations (``- (void)pay;``) must not
leak calls from following implementations.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


NESTED_WALLET = """
@interface Wallet : NSObject
- (void)pay;
- (Wallet *)self2;
@end
@implementation App
- (void)go {
    Wallet *w = [Wallet new];
    [[w self2] pay];
}
@end
"""

SELF_FACTORY = """
@interface Wallet : NSObject
- (void)pay;
@end
@implementation Wallet
- (void)pay {}
@end
@interface App : NSObject
- (Wallet *)makeWallet;
@end
@implementation App
- (Wallet *)makeWallet { return [Wallet new]; }
- (void)go {
    [[self makeWallet] pay];
}
@end
"""


def _build_edges(files):
    from blindspot.indexing.sqlite_index_manager import SQLiteIndexManager

    tmp = tempfile.TemporaryDirectory()
    try:
        for rel, content in files.items():
            path = os.path.join(tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(textwrap.dedent(content).lstrip("\n"))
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


def _pending(content, path="objc/A.m"):
    from blindspot.indexing.strategies.objective_c_strategy import (
        ObjectiveCParsingStrategy,
    )

    _, file_info = ObjectiveCParsingStrategy().parse_file(path, content)
    return {
        (caller.split("::")[-1], called)
        for caller, called in (getattr(file_info, "pending_calls", None) or [])
    }


class ObjCNestedSendChainTests(unittest.TestCase):
    def test_probe_nested_send_refs(self):
        edges = _build_edges({"objc/A.m": NESTED_WALLET})
        self.assertIn(
            ("objc/A.m", "App.go", "objc/A.m", "Wallet.pay"),
            edges,
        )

    def test_probe_nested_send_pending_has_no_spurious_edges(self):
        pending = _pending(NESTED_WALLET)
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertIn(("App.go", "Wallet.self2"), pending)
        self.assertNotIn(("App.go", "pay"), pending)
        # Interface declarations must not scan the following implementation.
        self.assertFalse(
            [item for item in pending if item[0] in ("Wallet.pay", "Wallet.self2")],
            f"declaration leaked calls: {pending}",
        )

    def test_self_factory_chain_same_file(self):
        pending = _pending(SELF_FACTORY)
        self.assertIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "pay"), pending)
        edges = _build_edges({"objc/A.m": SELF_FACTORY})
        self.assertIn(
            ("objc/A.m", "App.go", "objc/A.m", "Wallet.pay"),
            edges,
        )

    def test_nested_property_chain(self):
        content = """
            @interface Wallet : NSObject
            - (void)pay;
            - (Wallet *)self2;
            @end
            @interface Holder : NSObject
            @property (nonatomic, strong) Wallet *inner;
            @end
            @implementation Holder
            - (void)go {
                [[self.inner self2] pay];
            }
            @end
        """
        pending = _pending(content)
        self.assertIn(("Holder.go", "Wallet.pay"), pending)

    def test_unknown_inner_selector_does_not_guess(self):
        content = """
            @interface Wallet : NSObject
            - (void)pay;
            @end
            @implementation App
            - (void)go {
                Wallet *w = [Wallet new];
                [[w unknownSend] pay];
            }
            @end
        """
        pending = _pending(content)
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        edges = _build_edges({"objc/A.m": content})
        self.assertNotIn(
            ("objc/A.m", "App.go", "objc/A.m", "Wallet.pay"),
            edges,
        )

    def test_unknown_inner_receiver_does_not_guess(self):
        content = """
            @interface Wallet : NSObject
            - (void)pay;
            - (Wallet *)self2;
            @end
            @implementation App
            - (void)go {
                [[x self2] pay];
            }
            @end
        """
        pending = _pending(content)
        self.assertNotIn(("App.go", "Wallet.pay"), pending)
        self.assertNotIn(("App.go", "pay"), pending)
        edges = _build_edges({"objc/A.m": content})
        self.assertNotIn(
            ("objc/A.m", "App.go", "objc/A.m", "Wallet.pay"),
            edges,
        )

    def test_unknown_return_type_does_not_guess(self):
        content = """
            @interface Wallet : NSObject
            - (void)pay;
            - (id)self2;
            @end
            @implementation App
            - (void)go {
                Wallet *w = [Wallet new];
                [[w self2] pay];
            }
            @end
        """
        pending = _pending(content)
        self.assertNotIn(("App.go", "Wallet.pay"), pending)

    def test_plain_receiver_regression(self):
        content = """
            @interface Wallet : NSObject
            - (void)pay;
            @end
            @implementation App
            - (void)go {
                Wallet *w = [Wallet new];
                [w pay];
            }
            @end
        """
        pending = _pending(content)
        self.assertIn(("App.go", "Wallet.pay"), pending)


if __name__ == "__main__":
    unittest.main()
