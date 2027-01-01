import json
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import flow_eval as ev
import flow_report as report
import learner
import pressure
import stats_bot


def quote(t, bid, ask, qty=100):
    return (t, bid, ask, json.dumps([[[bid, qty]], [[ask, qty]]]))


def sample(t, bid=65, buy=65, price=101, count=10):
    return dict(book_t=t, mid=price, depth=[bid, 100-bid], buy=buy, sell=100-buy,
                count=count, walls=[[99, bid], [101, 100-bid]])


class PublicFeeds(unittest.TestCase):
    def setUp(self):
        self.m = pressure.Market()
        self.m.ready = 0
        self.sides = [[(100-i, i+1) for i in range(10)], [(101+i, 1) for i in range(10)]]
        self.m.book(31, self.sides)

    def test_taker_maker_inversion_duplicates_window_and_gap(self):
        def event(k, maker, qty, t=31):
            self.m.binance(dict(stream="btcusdt@aggTrade", data=dict(
                s="BTCUSDT", a=k, T=t*1000, m=maker, q=qty)), t)
        event(1, True, 3, 1)
        event(2, True, 4)
        event(2, False, 6)
        event(3, False, 5)
        s = self.m.sample(31)
        self.assertEqual((s["buy"], s["sell"], s["count"]), (5, 4, 2))
        self.assertEqual(s["depth"], [55, 10])
        self.assertEqual(s["walls"][0], [91, 10])
        event(5, False, 6)
        self.assertIsNone(self.m.sample(32))
        self.assertEqual(len(self.m.tape), 1)

    def test_stale_warmup_and_reset(self):
        self.assertIsNone(self.m.sample(22))
        self.assertIsNone(self.m.sample(36))
        with self.assertRaises(ValueError):
            self.m.trade(40, 30, 2, True, 1)
        self.m.reset()
        self.assertIsNone(self.m.sample(41))

    def test_depth_quality(self):
        for bad in ([(101, 10)]*10, self.sides[0][:-1], [(105, 5)]+self.sides[0][1:]):
            with self.assertRaises(ValueError):
                self.m.book(33, [bad, self.sides[1]])
        d = dict(lastUpdateId=5, bids=self.sides[0], asks=self.sides[1])
        self.m.binance(dict(stream="btcusdt@depth10", data=d), 40)
        self.m.binance(dict(stream="btcusdt@depth10", data=d), 46)
        self.assertIsNone(self.m.sample(46))

    def test_kraken_snapshot_level_removal_and_bad_checksum(self):
        from zlib import crc32
        self.assertEqual(pressure.checksum([[(Decimal("2.10"), Decimal("0.00120"))],
                                            [(Decimal("2.20"), Decimal("0.00900"))]]),
                         crc32(b"220900210120"))
        row = dict(symbol="BTC/USD", checksum=pressure.checksum(self.sides),
                   timestamp="1970-01-01T00:00:31.000000Z")
        for key, levels in zip(("bids","asks"), self.sides):
            row[key] = [dict(price=p, qty=q) for p,q in levels]
        self.m.kraken(dict(channel="book", type="snapshot", data=[row]), 31)
        changed = [self.sides[0][1:]+[(90,2)], self.sides[1]]
        row.update(asks=[], bids=[dict(price=100, qty=0),dict(price=90,qty=2)],
                   checksum=pressure.checksum(changed))
        self.m.kraken(dict(channel="book", type="update", data=[row]), 31)
        self.assertEqual(self.m.levels, changed)
        row["checksum"] += 1
        with self.assertRaises(ValueError):
            self.m.kraken(dict(channel="book", type="update", data=[row]), 31)
        event = dict(symbol="BTC/USD", timestamp=row["timestamp"], side="buy", trade_id=5, qty=.05)
        self.m.kraken(dict(channel="trade", type="update", data=[event,event]), 31)
        self.assertEqual(self.m.sample(31)["buy"], .05)


class Paired(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)/"flow.db"
        self.uri = path.as_uri()+"?mode=ro"
        self.db = sqlite3.connect(path)
        self.paper = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.addCleanup(self.paper.close)
        ev.init(self.db, 50)
        self.paper.executescript("""CREATE TABLE quotes(t REAL PRIMARY KEY,bid,ask,depth);
            CREATE TABLE trades(name, signal, start, end, side, reason);""")
        self.path = [quote(t, 100, 100.02) for t in range(102, 117, 2)]
        self.path[3] = quote(108, 99.93, 99.98)
        self.path[-1] = quote(116, 100.01, 100.03)
        self.paper.executemany("INSERT INTO quotes VALUES (?,?,?,?)",
                               [quote(70,100,100.02), quote(100,100,100.02), *self.path])
        self.paper.execute("INSERT INTO trades VALUES (?,?,?,?,?,?)",
                           (learner.LEAD,100,102,116,1,"target"))
        self.add(70, price=100)
        self.add(95, bid=55)
        self.add(100)
        self.add(101, bid=0)
        self.db.commit()

    def add(self, t, **kw):
        self.db.execute("INSERT INTO samples VALUES(?,?)", (t,json.dumps([sample(t,**kw)]*2)))

    def test_only_asof_and_fresh(self):
        f = ev.features(self.db, self.paper, 100, 1)
        self.assertEqual(ev.gates(f), (1,1,1,0,1,1))
        self.assertAlmostEqual(f["change5"][1]["share"], .1)
        self.assertIsNone(ev.frame(self.db, 104))
        self.assertIsNone(ev.frame(self.db, 69))
        self.assertEqual(ev.gates(ev.features(self.db, self.paper, 100, -1)), (0,)*6)
        self.assertEqual(ev.directional(sample(100,20,10), -1), (.8,.9))
        f.update(books=(.85,.56), lag=0)
        self.assertEqual(ev.gates(f), (1,0,0,0,1,0))
        f.update(books=(.8,.8), flows=(None,.8))
        self.assertEqual(ev.gates(f), (1,1,1,1,0,0))
        f.update(flows=(.8,.8))
        self.assertEqual(ev.gates(f)[-1],0)

    def test_exit_needs_two_fresh_updates_then_next_quote(self):
        f = ev.features(self.db, self.paper, 100, 1)
        self.add(104, bid=25, buy=15)
        self.assertEqual(ev.pressure_exit(self.db,self.path,1,f)[1],"base")
        self.add(106, bid=20, buy=10)
        ev.advance(self.db,self.paper)
        row = self.db.execute("SELECT exit_t,trigger FROM trials").fetchone()
        self.assertEqual(row,(108,"reversal"))
        self.assertEqual(ev.advance(self.db,self.paper),0)
        ev.init(self.db,150)
        self.assertEqual(self.db.execute("SELECT cut FROM meta").fetchone()[0],50)
        self.assertEqual(self.db.execute("SELECT count(*) FROM trials").fetchone()[0],1)

    def test_market_mirror_both_lose(self):
        ev.advance(self.db,self.paper)
        raw, a, b = self.db.execute("SELECT gross,base,mirror FROM pairs").fetchone()
        self.assertGreater(raw,0)
        self.assertLess(max(a,b),0)
        self.assertEqual(raw,-ev.result(self.path[0],self.path[-1],-1)[0])
        self.assertIn("оба в минусе в 1", report.read("/limits",self.uri,120))
        self.assertIn("Стакан 65% · 1/1", report.read("/flow",self.uri,103))
        self.assertIn("Стакан 70% · 0/1", report.read("/flow",self.uri,103))

    def test_touch_cross_timeout_and_no_exit_fill(self):
        for side, touch, through in ((1,quote(105,99,100),quote(106,98,99)),
                                     (-1,quote(105,101,102),quote(106,102,103))):
            a = quote(102,100,101)
            t = ev.limits([a,touch,through],side)
            self.assertIsNotNone(t[0])
            self.assertIsNone(t[1])
            b = ev.limits([a,touch,through,quote(122,100,101)],side)
            self.assertIsNotNone(b[1])
            self.assertEqual(b[0],b[1])
            self.assertEqual(ev.limits([a,(113,*through[1:]),quote(122,100,101)],side),(None,None))

    def test_no_historical_external_backfill_and_gaps(self):
        self.db.execute("UPDATE meta SET cut=101")
        self.paper.execute("INSERT INTO trades VALUES(?,?,?,?,?,?)",(learner.LEAD,120,121,190,1,"gap"))
        ev.advance(self.db,self.paper)
        self.assertEqual(self.db.execute("SELECT count(*) FROM trials").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM pairs").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT reason FROM missed").fetchone()[0],"clock")
        self.assertIn("Архив до запуска · 1 пар", report.read("/limits",self.uri,135))

    def test_missing_data(self):
        self.db.execute("DELETE FROM samples")
        ev.advance(self.db,self.paper)
        self.assertEqual(self.db.execute("SELECT reason FROM missed").fetchone()[0],"external")
        self.assertIn("Синхронизация",report.read("/flow",self.uri,120))
        self.assertIn("недоступен",report.read("/flow","file:/nonexistent/flow.db?mode=ro"))

    def test_private_commands(self):
        ev.advance(self.db,self.paper)
        for text,cmd in report.COMMANDS.items():
            message = dict(chat=dict(id=7,type="private"),text=text)
            message["from"]={"id":7}
            self.assertTrue(stats_bot.requested(dict(message=message),7))
            self.assertFalse(stats_bot.requested(dict(message=message),9))
            self.assertEqual(stats_bot.detail_for(text),cmd)
            value = report.read(cmd,self.uri,120)
            self.assertLess(len(value),4000)
            with patch.object(report,"read",return_value=value):
                self.assertEqual(stats_bot.render(cmd),value)


class VenueStatus(unittest.TestCase):
    def test_scoped_status_and_closed_session(self):
        import venue_status
        from unittest.mock import Mock
        api = Mock(HOST="test")
        api.market.return_value = {"instruments":[{"uid":"x","ticker":"BTCUSDperpA"}]}
        api.request.return_value = {"tradingStatus":"SECURITY_TRADING_STATUS_SESSION_CLOSE",
                                    "limitOrderAvailableFlag":False, "apiTradeAvailableFlag":True,
                                    "extra":"discard"}
        value=venue_status.collect(api, "dummy")
        api.request.assert_called_once_with("test", venue_status.METHOD, {"instrumentId":"x"}, "dummy")
        self.assertEqual(set(value), {"t","api","limit","state"})
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"s.json"
            venue_status.write(value, file)
            s = report.venue(value["t"]+1, ":memory:", file)
            self.assertIn("сессия закрыта", s)
            self.assertIn("заявки · нет", s)
            self.assertIn("API · да", s)
            self.assertIn("Нет свежего статуса", report.venue(value["t"]+260, ":memory:",file))

    def test_stale_local_quotes_and_missing_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"price.db"
            db = sqlite3.connect(file)
            db.executescript("create table quotes(t);insert into quotes values(500)")
            db.close()
            s=report.venue(521,file.as_uri()+"?mode=ro",file.with_suffix(".json"))
            self.assertIn("Нет свежей цены", s)
            self.assertIn("Нет свежего статуса", s)
