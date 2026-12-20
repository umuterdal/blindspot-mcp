"""Regression tests for Go channel receive receiver typing.

``func go(ch chan *Wallet) { w := <-ch; w.Pay() }`` / ``<-chan`` /
``chan Wallet`` (value) / ``ch := make(chan *Wallet)`` / ``var ch chan
*Wallet`` / ``w, ok := <-ch`` must type the received variable as the
channel's element type so ``w.Pay()`` resolves. Unknown, interface, ``any``
and generic channel elements must not guess.
"""

import os
import sqlite3
import tempfile
import unittest


def _build(files):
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
            edges = {
                (r[0], r[1])
                for r in conn.execute(
                    """
                    SELECT s_caller.short_name, s_called.short_name
                    FROM refs r
                    JOIN symbols s_caller ON s_caller.symbol_id = r.caller_symbol_id
                    JOIN symbols s_called ON s_called.symbol_id = r.called_symbol_id
                    """
                ).fetchall()
            }
        return edges
    finally:
        tmp.cleanup()


_BASE = """package main

type Wallet struct{}
func (w *Wallet) Pay() {}
"""


class GoChannelReceiverTests(unittest.TestCase):
    def test_chan_pointer_parameter(self):
        edges = _build({
            "go/a.go": _BASE + """
func go1(ch chan *Wallet) { w := <-ch; w.Pay() }
""",
        })
        self.assertIn(("go1", "Wallet.Pay"), edges)

    def test_receive_only_chan_parameter(self):
        edges = _build({
            "go/a.go": _BASE + """
func go2(ch <-chan *Wallet) { w := <-ch; w.Pay() }
""",
        })
        self.assertIn(("go2", "Wallet.Pay"), edges)

    def test_local_make_chan(self):
        edges = _build({
            "go/a.go": _BASE + """
func go3() {
    ch := make(chan *Wallet)
    w := <-ch
    w.Pay()
}
""",
        })
        self.assertIn(("go3", "Wallet.Pay"), edges)

    def test_chan_value_parameter(self):
        edges = _build({
            "go/a.go": _BASE + """
func go4(ch chan Wallet) { w := <-ch; w.Pay() }
""",
        })
        self.assertIn(("go4", "Wallet.Pay"), edges)

    def test_local_var_chan(self):
        edges = _build({
            "go/a.go": _BASE + """
func go5() {
    var ch chan *Wallet
    w := <-ch
    w.Pay()
}
""",
        })
        self.assertIn(("go5", "Wallet.Pay"), edges)

    def test_comma_ok_receive(self):
        edges = _build({
            "go/a.go": _BASE + """
func go6(ch chan *Wallet) {
    w, ok := <-ch
    ok()
    w.Pay()
}
""",
        })
        self.assertIn(("go6", "Wallet.Pay"), edges)

    def test_unknown_generic_interface_elements_do_not_guess(self):
        edges = _build({
            "go/a.go": _BASE + """
func go7(ch chan *Missing) { w := <-ch; w.Pay() }
func go8(ch chan interface{}) { w := <-ch; w.Pay() }
func go9(ch chan any) { w := <-ch; w.Pay() }
func go10(ch chan []*Wallet) { w := <-ch; w.Pay() }
func go11[T any](ch chan T) { w := <-ch; w.Pay() }
""",
        })
        for caller in ("go7", "go8", "go9", "go10", "go11"):
            self.assertNotIn((caller, "Wallet.Pay"), edges)

    def test_named_channel_type_package_scope(self):
        edges = _build({
            "go/a.go": _BASE + """
type Ch chan *Wallet
func go12(ch Ch) { w := <-ch; w.Pay() }
""",
        })
        self.assertIn(("go12", "Wallet.Pay"), edges)

    def test_named_channel_type_grouped_and_local(self):
        edges = _build({
            "go/a.go": _BASE + """
type (
    SendCh chan<- *Wallet
    RecvCh <-chan *Wallet
)
func go13() {
    ch := make(RecvCh)
    w := <-ch
    w.Pay()
}
type Holder struct { W Ch }
type Ch chan *Wallet
func go14(h *Holder) { w := <-h.W; w.Pay() }
""",
        })
        self.assertIn(("go13", "Wallet.Pay"), edges)
        self.assertIn(("go14", "Wallet.Pay"), edges)

    def test_unknown_named_channel_type_does_not_guess(self):
        edges = _build({
            "go/a.go": _BASE + """
type BadCh chan any
type BadCh2 chan interface{}
type BadCh3 chan []*Wallet
func go15(ch UnknownCh) { w := <-ch; w.Pay() }
func go16(ch BadCh) { w := <-ch; w.Pay() }
func go17(ch BadCh2) { w := <-ch; w.Pay() }
func go18(ch BadCh3) { w := <-ch; w.Pay() }
""",
        })
        for caller in ("go15", "go16", "go17", "go18"):
            self.assertNotIn((caller, "Wallet.Pay"), edges)

    def test_struct_channel_field_receive(self):
        edges = _build({
            "go/a.go": _BASE + """
type Holder struct { Ch chan *Wallet }
func go19(h *Holder) { w := <-h.Ch; w.Pay() }
""",
        })
        self.assertIn(("go19", "Wallet.Pay"), edges)

    def test_unknown_struct_channel_field_does_not_guess(self):
        edges = _build({
            "go/a.go": _BASE + """
type Holder struct { Ch chan *Missing }
type Holder2 struct { Ch chan any }
type Holder3 struct { Ch Ch2 }
type Ch2 chan interface{}
func go20(h *Holder) { w := <-h.Ch; w.Pay() }
func go21(h *Holder2) { w := <-h.Ch; w.Pay() }
func go22(h *Holder3) { w := <-h.Ch; w.Pay() }
""",
        })
        for caller in ("go20", "go21", "go22"):
            self.assertNotIn((caller, "Wallet.Pay"), edges)
            self.assertNotIn((caller, "Missing.Pay"), edges)

    def test_range_over_typed_channel(self):
        edges = _build({
            "go/a.go": _BASE + """
func go23(ch chan *Wallet) { for w := range ch { w.Pay() } }
func go24(ch chan *Wallet) { for _, w := range ch { w.Pay() } }
func go25(h *Holder) { for w := range h.Ch { w.Pay() } }
type Holder struct { Ch chan *Wallet }
""",
        })
        for caller in ("go23", "go24", "go25"):
            self.assertIn((caller, "Wallet.Pay"), edges)


if __name__ == "__main__":
    unittest.main()
