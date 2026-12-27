import unittest, sqlite3, json
import paper, learner


class Learning(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        paper.init(self.db)

    def tick(self, t, p=100):
        paper.step(self.db, t, t, [(p, 20)], [(p + 0.01, 10)])

    def state(self):
        return json.loads(self.db.execute("select data from learning").fetchone()[0])

    def test_lead(self):
        self.tick(100)
        for venue in ("Binance", "Kraken"):
            for t, p in [(100, 100), (115, 100), (130, 100.2), (131, 90)]:
                self.db.execute("insert into refs values(?,?,?,100)", (t, venue, p))
        self.tick(130)
        self.tick(132)
        self.assertEqual(
            json.loads(
                self.db.execute(
                    "select state from models where name=?", (learner.LEAD,)
                ).fetchone()[0]
            )["side"],
            1,
        )
        self.assertEqual(self.state()["n"], 0)
        self.tick(162, 100.1)
        self.assertEqual(self.state()["n"], 1)
        self.assertGreater(self.state()["weights"][0], 0)

    def test_restart(self):
        for t in range(100, 4800, 2):
            self.tick(t, 100 + t * 0.002)
        s = self.state()
        self.assertGreater(s["n"], 120)
        self.assertGreater(
            self.db.execute(
                "select count(*) from trades where name=?", (learner.ML,)
            ).fetchone()[0],
            0,
        )
        paper.init(self.db)
        self.assertEqual(self.state(), s)
        self.db.execute("delete from learning")
        paper.init(self.db)
        self.assertEqual(self.state()["weights"], s["weights"])

    def test_gap(self):
        for t in (100, 130, 132, 190):
            self.tick(t)
        self.assertEqual(self.state()["n"], 0)
