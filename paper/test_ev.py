import sqlite3, json, unittest, email.utils
from unittest.mock import patch
import paper, expectancy as ev, market_news as news, stats_bot


class EV(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        paper.init(self.db)

    def add(self, t, p):
        self.db.execute(
            "INSERT INTO quotes VALUES (?,?,?,?,?)",
            (t, t, p, p + 0.01, json.dumps([[[p, 100]], [[p + 0.01, 100]]])),
        )

    def test_live(self):
        for i in range(3):
            self.db.execute(
                "insert into bars(t,c) values(?,?)",
                (1000 - 90 + i * 30, 99.8 + i * 0.1),
            )
        for k in (0, 2, 4, 6):
            b = 100 if k < 4 else 101
            paper.step(self.db, 1000 + k, 1000 + k, [(b, 100)], [(b + 0.01, 100)])
            if k == 0:
                self.assertEqual(
                    self.db.execute(
                        "select state from ev1 where name='Тренд'"
                    ).fetchone()[0],
                    "pending",
                )
                self.assertEqual(
                    self.db.execute("select count(*) from trades").fetchone()[0], 0
                )
        self.assertEqual(
            self.db.execute("select state from ev1 where name='Тренд'").fetchone()[0],
            "done",
        )

    def test_causal(self):
        for i in range(51):
            t = i * 10
            self.add(t, 100)
            self.add(t + 2, 100)
            self.add(t + 6, 100.005 if i < 50 else 120)
            self.db.execute(
                "insert into trades(name,signal,start,end,side,reason) values('A',?,?,?,1,'timeout')",
                (t, t + 2, t + 6),
            )
        ev.record(self.db, "A", 500, 1, 100, 100.01)
        f = json.loads(self.db.execute("select forecast from ev1").fetchone()[0])
        self.assertEqual(f["n"], 50)
        self.assertGreater(f["arms"][0]["ev"], 0)
        self.assertLess(f["arms"][1]["ev"], 0)
        self.assertLess(f["arms"][4]["ev"], 0)
        ev.finish(self.db, "A", 500, 502, 506, 1, False)
        text = ev.report(self.db)
        self.assertIn("Без затрат · 1/1", text)
        self.assertIn("Стакан 25 · 0/0", text)
        self.assertIn("неполные данные", ev.news_report(self.db, 1000))

    def test_gap(self):
        ev.record(self.db, "A", 10, 1, 100, 101)
        ev.finish(self.db, "A", 10, 11, 30, 1, True)
        self.assertIn("исключено 1", ev.report(self.db))

    def test_book(self):
        q = (1, 100, 101, "[[[100,10],[99,30]],[[101,10],[102,30]]]")
        v = ev.returns(q, q, 1)
        for i in (0, 3):
            self.assertEqual(v[i], 0)
            self.assertLess(v[i + 2], v[i + 1])
        self.assertIsNone(ev.returns(q, (2, 100, 101, "[[],[]]"), -1))

    def test_event(self):
        t = 1700000000
        data = f"<rss><channel><item><title>Bitcoin ETF flows</title><pubDate>{email.utils.formatdate(t)}</pubDate></item></channel></rss>".encode()
        s = dict(events=[], ok={})
        news.poll(s, "CoinDesk", news.parse("CoinDesk", data, t), t)
        news.poll(s, "CoinDesk", news.parse("CoinDesk", data, t + 5), t + 5)
        self.assertFalse(s["events"][0]["fresh"])
        news.poll(
            s,
            "CoinDesk",
            news.parse("CoinDesk", data.replace(b"flows", b"outflows"), t + 10),
            t + 10,
        )
        self.assertEqual(len(s["events"]), 2)
        self.assertNotEqual(news.context(s, t + 9), "BTC фонды")
        self.assertEqual(news.context(s, t + 10), "BTC фонды")
        self.assertNotEqual(news.context(s, t + 911), "BTC фонды")
        self.assertRaises(ValueError, news.parse, "CoinDesk", b"<!DOCTYPE test>", t)

    def test_reaction(self):
        self.add(99, 80)
        for i in range(0, 61, 10):
            self.add(100 + i, 100 + i / 60)
        self.add(400, 200)
        self.assertEqual(ev.reaction(self.db, 100), "+1.000%")

    def test_access(self):
        for k, v in stats_bot.EV_COMMANDS.items():
            self.assertEqual(stats_bot.detail_for(k), v)
            update = {
                "message": {
                    "chat": {"id": 9, "type": "private"},
                    "from": {"id": 9},
                    "text": k,
                }
            }
            self.assertTrue(stats_bot.requested(update, 9))
            self.assertFalse(stats_bot.requested(update, 8))
