import sqlite3
import unittest
from unittest.mock import patch
import neo_tape as n
import stats_bot


class Tape(unittest.TestCase):
    def test_grid(self):
        step=100000000
        x=n.proposals(100*step,120*step,step,1)
        self.assertEqual(x[0],(101*step,119*step))
        self.assertEqual(x[1],(105*step,115*step))
        self.assertEqual(x[2],(109*step,111*step))
        self.assertEqual(x[3],(105*step,119*step))
        self.assertFalse(n.proposals(100,102,1,None))
        self.assertNotIn(1,n.proposals(100*step,120*step,2*step,0))

    def test_timing_and_mark(self):
        r=n.Round(1,{0:(100,110)})
        for t,price in ((1.1,100),(2,101),(12,99)):
            r.trade(t,t,1,price)
        self.assertFalse(r.fills)
        r.trade(3,3,1,100)
        r.observe(4,101,103)
        r.observe(11.5,99,102)
        s=n.fresh()
        r.settle(s)
        g=s["arms"][0]
        self.assertEqual(g["net"],-100)
        self.assertEqual(g["marks"]["1"],[1,200])
        self.assertEqual(g["both"],0)

    def test_two_sided_and_gap(self):
        r=n.Round(1,{0:(100,110)})
        r.trade(3,3,-1,111)
        r.trade(4,4,1,99)
        s=n.fresh()
        r.settle(s)
        self.assertEqual(s["bad"],1)
        r.observe(12,90,93)
        r.settle(s)
        self.assertEqual(s["arms"][0]["both"],1)
        self.assertEqual(s["arms"][0]["net"],1000)

    def test_stream(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table tape(t,stamp,direction,price,qty,source)")
        s=n.fresh()
        c=n.Collector(db,None,'x',10**8,s)
        msg=dict(time="1970-01-01T00:01:40Z",instrumentUid="x",isConsistent=True,
                 bids=[{"price":{"units":100}}],asks=[{"price":{"units":101}}])
        with patch.object(n,"permitted",return_value=True),patch.object(n,"pressure_at",return_value=0):
            c.event({"orderbook":msg},100)
        c.event({"trade":dict(instrumentUid="x",time="1970-01-01T00:01:41Z",
                              quantity="2",price={"units":"100"},direction="TRADE_DIRECTION_SELL")},101)
        self.assertIn((0,1),c.round.fills)
        self.assertEqual(db.execute("select direction,qty from tape").fetchone(),(-1,2))
        c.event({"orderbook":dict(msg,isConsistent=False)},101)
        self.assertIsNone(c.round)
        self.assertEqual(s['bad'],1)

    def test_auth(self):
        for label in ('/tape',stats_bot.TAPE):
            u={"message":{"chat":{"type":"private","id":9},"from":{"id":9},"text":label}}
            self.assertTrue(stats_bot.requested(u,9))
            self.assertFalse(stats_bot.requested(u,12))
            self.assertEqual(stats_bot.detail_for(label),"/tape")
