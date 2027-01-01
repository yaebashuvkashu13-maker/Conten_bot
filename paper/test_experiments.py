import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import experiment_report as reports
import experiments as exp
import flow_eval
import pressure
import stats_bot
from test_pressure import quote, sample


def one_market(t, bid, trade_buy, price=100, n=5):
    v = sample(t,bid,trade_buy,price)
    v["fast"] = [trade_buy/2,(100-trade_buy)/2,n]
    return v


class Comparisons(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)/"results.db"
        self.uri = path.as_uri()+"?mode=ro"
        self.db = sqlite3.connect(path)
        self.paper = sqlite3.connect(":memory:")
        self.flow = sqlite3.connect(":memory:")
        for db in (self.db,self.paper,self.flow):
            self.addCleanup(db.close)
        exp.init(self.db, 900)
        flow_eval.init(self.flow, 900)
        self.paper.executescript("""
            CREATE TABLE quotes(t REAL PRIMARY KEY,bid,ask,depth);
            CREATE TABLE trades(name, signal, start, end, side, reason);
            CREATE TABLE refs(t,venue,mid,local);
        """)
        self.paper.executemany("INSERT INTO quotes VALUES (?,?,?,?)",[
            quote(t,100+max(0,t-1002)*.003,100.01+max(0,t-1002)*.003)
            for t in range(500,1250,2)])
        for venue in ("Binance","Kraken"):
            self.paper.executemany("INSERT INTO refs VALUES(?,?,?,?)",
                                   [(970,venue,100,100),(1002,venue,100.12,100)])
        self.books()
        for name in reports.NAMES:
            self.trade(name)

    def books(self,bid=65,trade_buy=70):
        for t in range(995,1001):
            self.point(t,one_market(t,bid,trade_buy))

    def point(self,t,v,w=None):
        self.flow.execute("INSERT OR REPLACE INTO samples VALUES(?,?)",(t,json.dumps([v,w or v])))

    def trade(self,name,signal=1000,side=1,reason="timeout"):
        end = signal+(34 if name in exp.SHORT else 184)
        self.paper.execute("INSERT INTO trades VALUES (?,?,?,?,?,?)",
                           (name,signal,signal+2,end,side,reason))

    def test_receipt_window_and_direction(self):
        m=pressure.Market()
        m.ready=0
        m.book(40,[[(100-i,2) for i in range(10)],[(101+i,2) for i in range(10)]])
        for k,t in enumerate((34,35,36,39)):
            m.trade(t,t,k,k%2==0,k+1)
        s=m.sample(40)
        self.assertEqual(s["fast"],[3,4,2])
        self.assertEqual((s["buy"],s["sell"]),(4,6))

    def test_both_venues_stable_no_future(self):
        self.point(1000.1,one_market(1000.1,5,10,101))
        self.assertEqual(exp.recent_books(self.flow,1000,1),(True,False))
        self.point(998,one_market(998,65,70),one_market(998,59,70))
        self.assertEqual(exp.recent_books(self.flow,1000,1),(False,False))
        self.books(30,25)
        self.assertEqual(exp.recent_books(self.flow,1000,-1),(True,False))
        self.point(1000,one_market(1000,30,25,99.9))
        self.assertEqual(exp.recent_books(self.flow,1000,-1),(True,True))

    def test_absorption_requires_meaningful_flow_both_markets(self):
        v=one_market(1000,70,80)
        w=dict(v,fast=[.1,0,4])
        self.point(1000,v,w)
        self.assertEqual(exp.recent_books(self.flow,1000,1),(True,True))
        self.point(1000,v,dict(v,mid=101))
        self.assertEqual(exp.recent_books(self.flow,1000,1),(True,True))
        self.point(1000,v,sample(1000,70,80))
        self.assertEqual(exp.recent_books(self.flow,1000,1),(True,None))

    def test_no_fake_confirmation_when_book_frozen_or_disconnected(self):
        for t in range(996,1001):
            self.point(t,one_market(996,70,75))
        self.assertIsNone(exp.recent_books(self.flow,1000,1)[0])
        self.flow.execute("DELETE FROM samples WHERE t=998")
        self.assertEqual(exp.recent_books(self.flow,1000,1),(None,None))
        self.assertEqual(exp.recent_books(self.flow,1010,1),(None,None))

    def test_lag_and_execution_delay(self):
        old=exp.q_at(self.paper,970)
        q=exp.q_at(self.paper,1002)
        self.assertTrue(exp.still_behind(self.paper,old,q,1))
        self.paper.execute("UPDATE refs SET mid=100.01 WHERE t=1002")
        self.paper.execute("INSERT INTO refs VALUES(1003,'Binance',200,100)")
        self.assertFalse(exp.still_behind(self.paper,old,q,1))
        exp.advance(self.db,self.paper,self.flow,1500)
        ctrl,trial,first,delay=self.db.execute(
            "SELECT ctrl,trial,original,details FROM comparisons WHERE rule=? AND id=1",(exp.LATE,)).fetchone()
        self.assertIsNone(trial)
        self.assertEqual(float(delay),2)
        self.assertLess(ctrl,first)
        self.paper.execute("DELETE FROM refs WHERE venue='Kraken'")
        self.assertIsNone(exp.still_behind(self.paper,old,q,1))

    def test_decay_direction_and_boundaries(self):
        prev=[930,1,.002]
        self.assertTrue(exp.fading(prev,1000,1,.001,90))
        self.assertFalse(exp.fading(prev,1000,1,.003,90))
        self.assertFalse(exp.fading(prev,1000,-1,.0005,90))
        self.assertFalse(exp.fading(prev,1021,1,.0005,90))
        self.assertFalse(exp.fading([930,1,-.002],1000,1,-.003,90))

    def test_range_uses_only_past_and_clamps(self):
        self.assertEqual(exp.target_at(self.paper,1000,30,.001),.0005)
        self.paper.execute("UPDATE quotes SET bid=101,ask=101.01 WHERE t=980")
        self.assertEqual(exp.target_at(self.paper,1000,30,.001),.0015)
        self.paper.execute("DELETE FROM quotes WHERE t BETWEEN 955 AND 970")
        self.assertIsNone(exp.target_at(self.paper,1000,30,.001))

    def test_next_tick_profit_and_stop_both_directions(self):
        path=[quote(0,99.99,100),quote(2,100.06,100.07),quote(4,100.01,100.02),
              quote(6,99.8,99.81),quote(8,99.9,99.91)]
        fixed,adjusted=exp.targets(path,1,30,.001,.001,.0005)
        self.assertEqual((fixed[0],adjusted[0]),(8,4))
        self.assertAlmostEqual(adjusted[1][1],1)
        negative=[quote(t,200-a,200-b) for t,b,a,_ in path]
        self.assertEqual(exp.targets(negative,-1,30,.001,.001,.0005)[0][0],8)
        self.assertIsNone(exp.targets(path[:2]+[quote(22,99.98,99.99)],1,30,.001,.001,.0005))

    def test_all_25_pairs_and_forward_cut_survive_restart(self):
        exp.advance(self.db,self.paper,self.flow,1500,batch=2)
        exp.init(self.db,2000)
        exp.advance(self.db,self.paper,self.flow,1500)
        exp.advance(self.db,self.paper,self.flow,1500)
        counts, groups = reports.aggregate(self.db,900,1501)
        self.assertEqual(self.db.execute("SELECT cut FROM progress").fetchone()[0],900)
        self.assertEqual(len(counts),5)
        self.assertEqual(len(groups),25)
        for name in reports.NAMES:
            self.assertEqual(counts[name],(1,1))
            self.assertEqual(groups[name,exp.ABSORB][1],0)
            self.assertEqual(groups[name,exp.ABSORB][8:10],[1,0])
            self.assertEqual(groups[name,exp.STABLE][1],1)

    def test_no_archival_book_reconstruction_or_gap_fill(self):
        self.db.execute("UPDATE progress SET cut=1200")
        self.trade(reports.NAMES[0],1210,reason="gap")
        exp.advance(self.db,self.paper,self.flow,1500)
        self.assertEqual(self.db.execute("SELECT count(*) FROM comparisons").fetchone()[0],15)
        self.assertFalse(self.db.execute("SELECT 1 FROM comparisons WHERE rule<2").fetchone())
        self.assertIn("пригодно 0/1",reports.read("/tests",self.uri,1500))
        self.assertNotIn("Перевес",reports.read("/testpast",self.uri,1500))

    def test_backlog_and_time_guard(self):
        exp.advance(self.db,self.paper,self.flow,1040)
        self.assertEqual(self.db.execute("SELECT cursor FROM progress").fetchone()[0],0)
        exp.advance(self.db,self.paper,self.flow,1080)
        self.assertEqual(self.db.execute("SELECT cursor FROM progress").fetchone()[0],2)
        exp.advance(self.db,self.paper,self.flow,1500)
        self.assertEqual(self.db.execute("SELECT cursor FROM progress").fetchone()[0],5)

    def test_private_telegram_and_message_lengths(self):
        exp.advance(self.db,self.paper,self.flow,1500)
        for label,cmd in reports.COMMANDS.items():
            msg={"from":{"id":8},"chat":{"id":8,"type":"private"},"text":label}
            self.assertTrue(stats_bot.requested({"message":msg},8))
            self.assertFalse(stats_bot.requested({"message":msg},9))
            msg["chat"]["type"]="group"
            self.assertFalse(stats_bot.requested({"message":msg},8))
            self.assertEqual(stats_bot.detail_for(label),cmd)
            text=reports.read(cmd,self.uri,1500)
            self.assertLess(len(text),4000)
            self.assertIn("Гипотезы",text)
            with patch.object(reports,"read",return_value=text):
                self.assertEqual(stats_bot.render(cmd),text)
        self.assertIn("недоступны",reports.read("/tests","file:/no/missing?mode=ro"))

    def test_persistent_vs_single_control(self):
        self.point(997,one_market(997,45,75))
        exp.advance(self.db,self.paper,self.flow,1500)
        _,g=reports.aggregate(self.db,0,1800)
        r=g[reports.NAMES[0],exp.STABLE]
        self.assertEqual(r[1],0)
        self.assertEqual(r[-1],r[4])
        self.assertIn("к одному снимку",reports.read("/tests1",self.uri,1500))

    def test_no_outcome_contamination_across_cut(self):
        self.db.execute("UPDATE progress SET cut=1010")
        exp.advance(self.db,self.paper,self.flow,1500)
        self.assertFalse(self.db.execute("SELECT id FROM comparisons").fetchone())

    def test_second_same_direction_after_slowdown(self):
        self.paper.execute("UPDATE quotes SET bid=99.5,ask=99.51 WHERE t=970")
        self.trade(reports.NAMES[0],1060)
        exp.advance(self.db,self.paper,self.flow,1500)
        keep=self.db.execute("SELECT trial FROM comparisons WHERE id=6 AND rule=?",(exp.REPEAT,)).fetchone()
        self.assertEqual(keep,(None,))
        self.assertIsNotNone(self.db.execute("SELECT trial FROM comparisons WHERE id=1 AND rule=?",
                                             (exp.REPEAT,)).fetchone()[0])
