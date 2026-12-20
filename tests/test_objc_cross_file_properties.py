"""Cross-file Objective-C property receiver typing tests.

Properties declared in an imported header (``Holder.h``) must type the
receiver of message sends in another file (``App.m``) for both dot access
(``[h.wallet pay]``) and nested sends (``[[h wallet] pay]`` /
``[[self wallet] pay]``), including generic collection properties. Missing
headers or ``id``/unknown property types must not guess.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


WALLET_H = """
@interface Wallet : NSObject
- (void)pay;
@end
"""

WALLET_M = """
#import "Wallet.h"
@implementation Wallet
- (void)pay {}
@end
"""

HOLDER_H = """
#import "Wallet.h"
@interface Holder : NSObject
@property (nonatomic, strong) Wallet *wallet;
@end
"""

APP_DOT = """
#import "Holder.h"
void go(Holder *h) {
    [h.wallet pay];
}
"""

APP_BRACKET_NESTED = """
#import "Holder.h"
void go(Holder *h) {
    [[h wallet] pay];
}
"""

APP_TOP_DOT = """
#import "Holder.h"
@objc @implementation App
+ (void)go {
    Holder *h = [Holder new];
    [h.wallet pay];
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


def _base_files():
    return {
        "Wallet.h": WALLET_H,
        "Wallet.m": WALLET_M,
        "Holder.h": HOLDER_H,
    }


class ObjCCrossFilePropertiesTests(unittest.TestCase):
    def test_cross_file_property_dot_access(self):
        files = _base_files()
        files["App.m"] = APP_DOT
        edges = _build_edges(files)
        self.assertIn(
            ("App.m", "go", "Wallet.m", "Wallet.pay"),
            edges,
        )

    def test_cross_file_property_nested_send(self):
        files = _base_files()
        files["App.m"] = APP_BRACKET_NESTED
        edges = _build_edges(files)
        self.assertIn(
            ("App.m", "go", "Wallet.m", "Wallet.pay"),
            edges,
        )

    def test_cross_file_self_property_nested_send(self):
        files = _base_files()
        files["Holder.m"] = """
            #import "Holder.h"
            @implementation Holder
            - (void)go {
                [[self wallet] pay];
            }
            @end
        """
        edges = _build_edges(files)
        self.assertIn(
            ("Holder.m", "Holder.go", "Wallet.m", "Wallet.pay"),
            edges,
        )

    def test_cross_file_generic_collection_for_loop(self):
        files = {
            "Wallet.h": WALLET_H,
            "Wallet.m": WALLET_M,
            "Holder.h": """
                #import "Wallet.h"
                @interface Holder : NSObject
                @property (nonatomic, strong) NSArray<Wallet *> *wallets;
                @end
            """,
            "App.m": """
                #import "Holder.h"
                void go(Holder *h) {
                    for (Wallet *w in h.wallets) {
                        [w pay];
                    }
                }
            """,
        }
        edges = _build_edges(files)
        self.assertIn(("App.m", "go", "Wallet.m", "Wallet.pay"), edges)

    def test_cross_file_generic_collection_first_object(self):
        files = {
            "Wallet.h": WALLET_H,
            "Wallet.m": WALLET_M,
            "Holder.h": """
                #import "Wallet.h"
                @interface Holder : NSObject
                @property (nonatomic, copy) NSArray<Wallet *> *wallets;
                @end
            """,
            "App.m": """
                #import "Holder.h"
                void go(Holder *h) {
                    [[h.wallets firstObject] pay];
                }
            """,
        }
        edges = _build_edges(files)
        self.assertIn(("App.m", "go", "Wallet.m", "Wallet.pay"), edges)

    def test_missing_header_does_not_guess(self):
        files = {
            "Wallet.h": WALLET_H,
            "Wallet.m": WALLET_M,
            "App.m": """
                #import "Holder.h"
                void go(Holder *h) {
                    [h.wallet pay];
                    [[h wallet] pay];
                }
            """,
        }
        edges = _build_edges(files)
        called = {edge[3] for edge in edges if edge[0] == "App.m"}
        self.assertNotIn("Wallet.pay", called)
        self.assertNotIn("pay", called)

    def test_id_property_does_not_guess(self):
        files = {
            "Wallet.h": WALLET_H,
            "Wallet.m": WALLET_M,
            "Holder.h": """
                #import "Wallet.h"
                @interface Holder : NSObject
                @property (nonatomic, strong) id wallet;
                @end
            """,
            "App.m": """
                #import "Holder.h"
                void go(Holder *h) {
                    [h.wallet pay];
                    [[h wallet] pay];
                }
            """,
        }
        edges = _build_edges(files)
        called = {edge[3] for edge in edges if edge[0] == "App.m"}
        self.assertNotIn("Wallet.pay", called)
        self.assertNotIn("pay", called)

    def test_same_file_property_still_works(self):
        files = {
            "Wallet.m": WALLET_M,
            "App.m": """
                #import "Wallet.h"
                @interface LocalHolder : NSObject
                @property (nonatomic, strong) Wallet *wallet;
                @end
                @implementation LocalHolder
                - (void)go {
                    [self.wallet pay];
                    [[self wallet] pay];
                }
                @end
            """,
        }
        edges = _build_edges(files)
        self.assertIn(
            ("App.m", "LocalHolder.go", "Wallet.m", "Wallet.pay"),
            edges,
        )


if __name__ == "__main__":
    unittest.main()
