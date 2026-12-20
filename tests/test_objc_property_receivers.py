"""Objective-C receiver chain resolution tests.

Covers property/ivar field types and dot-chain message send receivers:
``[self.inner pay]`` / ``[x.inner pay]`` resolving to ``Wallet.pay``.
"""

import os
import sqlite3
import tempfile
import textwrap
import unittest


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


WALLET_H = """
#import <Foundation/Foundation.h>
@interface Wallet : NSObject
@property (nonatomic, strong) Wallet *inner;
- (void)pay;
@end
"""

WALLET_M = """
#import "W.h"
@implementation Wallet
- (void)pay {}
@end
"""


class ObjCPropertyReceiverTests(unittest.TestCase):
    def test_self_property_same_file(self):
        edges = _build_edges({
            "objc/Wallet.m": """
                #import <Foundation/Foundation.h>
                @interface Wallet : NSObject
                @property (nonatomic, strong) Wallet *inner;
                - (void)pay;
                @end
                @implementation Wallet
                - (void)pay {}
                - (void)go {
                    [self.inner pay];
                }
                @end
            """,
        })
        self.assertIn(
            ("objc/Wallet.m", "Wallet.go", "objc/Wallet.m", "Wallet.pay"),
            edges,
        )

    def test_self_property_cross_file(self):
        edges = _build_edges({
            "objc/W.h": WALLET_H,
            "objc/W.m": WALLET_M,
            "objc/Holder.h": """
                #import "W.h"
                @interface Holder : NSObject
                @property (nonatomic, strong) Wallet *inner;
                @end
            """,
            "objc/Holder.m": """
                #import "Holder.h"
                @implementation Holder
                - (void)go {
                    [self.inner pay];
                }
                @end
            """,
        })
        self.assertIn(
            ("objc/Holder.m", "Holder.go", "objc/W.m", "Wallet.pay"),
            edges,
        )

    def test_local_variable_chain(self):
        edges = _build_edges({
            "objc/W.h": WALLET_H,
            "objc/W.m": WALLET_M,
            "objc/Use.m": """
                #import "W.h"
                void run(Wallet *w) {
                    Wallet *x = w;
                    [x.inner pay];
                }
            """,
        })
        self.assertIn(("objc/Use.m", "run", "objc/W.m", "Wallet.pay"), edges)

    def test_ivar_chain(self):
        edges = _build_edges({
            "objc/W.h": WALLET_H,
            "objc/W.m": WALLET_M,
            "objc/Holder.m": """
                #import "W.h"
                @implementation Holder {
                    Wallet *_inner;
                }
                - (void)go {
                    [self.inner pay];
                }
                @end
            """,
        })
        self.assertIn(
            ("objc/Holder.m", "Holder.go", "objc/W.m", "Wallet.pay"),
            edges,
        )

    def test_unknown_property_emits_no_edge(self):
        edges = _build_edges({
            "objc/W.h": WALLET_H,
            "objc/W.m": WALLET_M,
            "objc/Holder.m": """
                #import "W.h"
                @implementation Holder
                - (void)go {
                    [self.unknown pay];
                }
                @end
            """,
        })
        called = {edge[3] for edge in edges if edge[0] == "objc/Holder.m"}
        self.assertNotIn("Wallet.pay", called)
        self.assertEqual(called, set())

    def test_plain_receiver_regression(self):
        edges = _build_edges({
            "objc/W.h": WALLET_H,
            "objc/W.m": WALLET_M,
            "objc/Use.m": """
                #import "W.h"
                void run(Wallet *w) { [w pay]; }
            """,
        })
        self.assertIn(("objc/Use.m", "run", "objc/W.m", "Wallet.pay"), edges)


if __name__ == "__main__":
    unittest.main()
