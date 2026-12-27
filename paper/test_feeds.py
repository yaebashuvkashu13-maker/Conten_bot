import unittest, sqlite3
import feeds, paper, learner


class Streams(unittest.TestCase):
    def tearDown(self):
        for q in feeds.cache.values():
            q.clear()

    def test_parse(self):
        self.assertEqual(
            feeds.parse("Binance", dict(s="BTCUSDT", a="102", b="100")), 101
        )
        self.assertEqual(
            feeds.parse(
                "Kraken",
                dict(channel="ticker", data=[dict(symbol="BTC/USD", ask=102, bid=100)]),
            ),
            101,
        )
        self.assertIsNone(feeds.parse("Kraken", dict(channel="heartbeat")))

    def test_dense(self):
        db = sqlite3.connect(":memory:")
        paper.init(db)
        db.execute("insert into quotes values(100,100,99.99,100.01,'')")
        for t in range(100, 131):
            for q in feeds.cache.values():
                q.append((t, 100 + (t - 100) * 0.01, "ws"))
            feeds.record(db, t, 100)
        feeds.record(db, 131, 100)
        feeds.record(db, 140, 100)
        self.assertEqual(db.execute("select count(*) from refs").fetchone()[0], 62)
        self.assertEqual(learner.features(db, 130, 99.99, 100.01, [[(1, 1)]] * 2)[1], 1)
