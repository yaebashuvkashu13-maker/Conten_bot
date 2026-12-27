from paper import *
from report import report
import unittest


class Test(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        init(self.db)
        self.t = dt.datetime(2026, 1, 1, 10, tzinfo=MSK).timestamp()
        for i in range(3):
            self.db.execute(
                "insert into bars(t,c) values(?,?)",
                (self.t - 90 + i * 30, 99.8 + i * 0.1),
            )

    def tick(self, n, bid=100):
        return step(self.db, self.t + n, self.t + n, [(bid, 100)], [(bid + 0.01, 100)])

    def model(self):
        return json.loads(
            self.db.execute("select state from models where name='Тренд'").fetchone()[0]
        )

    def test_fill(self):
        self.tick(0)
        self.assertFalse(self.tick(0))
        self.assertFalse(step(self.db, self.t + 20, self.t + 1, [(1, 1)], [(2, 2)]))
        self.assertEqual(self.model()["side"], 0)
        init(self.db)
        self.tick(2)
        self.assertGreater(self.model()["entry"], 100.01)
        self.tick(4, 100.3)
        self.assertEqual(self.model()["side"], 1)
        self.tick(6, 100.2)
        self.assertAlmostEqual(
            self.model()["cash"], 10000 * 100.2 * (1 - SLIP) / (100.01 * (1 + SLIP))
        )
        self.assertIn("Закрыто 1", report(self.db, dt.date(2026, 1, 1)))

    def test_gap(self):
        self.tick(0)
        self.tick(2)
        self.tick(20, 99)
        self.assertEqual(
            self.db.execute("select reason from trades").fetchone()[0], "gap"
        )

    def test_short(self):
        self.db.execute("update bars set c=200-c")
        self.tick(0)
        self.tick(2)
        self.assertEqual(self.model()["side"], -1)
        self.tick(4, 101)
        self.tick(6, 102)
        self.assertLess(self.model()["cash"], 9800)

    def test_wide(self):
        self.tick(0, 10)
        self.tick(2, 10)
        self.assertEqual(self.model()["side"], 1)

    def test_forbidden(self):
        with self.assertRaises(KeyError):
            market("dummy", "PostOrder")

    def test_training_after_losses(self):
        for cash, opening, expected in [
            (9976, 10000, 1),
            (9900, 10000, 1),
            (9500, 9510, 1),
            (9000, 10000, 1),
            (0, 10000, 0),
        ]:
            s = dict(
                cash=cash, opening=opening, side=0, last=0, losses=3, day="2026-01-01"
            )
            self.db.execute(
                "update models set state=? where name='Тренд'", (json.dumps(s),)
            )
            self.tick(0)
            self.tick(2)
            self.assertEqual(self.model()["side"], expected)
            self.db.execute("delete from quotes")

    def test_late_session(self):
        delta = 13 * 3600 + 50 * 60
        self.t += delta
        self.db.execute("update bars set t=t+?", (delta,))
        self.tick(0)
        self.tick(2)
        self.tick(4)
        self.assertEqual(self.model()["side"], 1)
        self.assertFalse(self.model().get("pending"))
