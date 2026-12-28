import sqlite3, unittest, json
import exits


class Splits(unittest.TestCase):
    def test_fill(self):
        for side in (-1, 1):

            def quote(t, bp):
                px = (1 + side * bp / 10000) * 10000 / (1 - side * exits.SLIP)
                return (t, px, px + 1) if side == 1 else (t, px - 1, px)

            values = exits.replay(
                [quote(i + 1, x) for i, x in enumerate([6, 8, 11, 20, 16, 14, 13])],
                0,
                10000,
                side,
                30,
            )
            for x, y in zip(values, [20, 20, 11, 8, 13]):
                self.assertAlmostEqual(x, y)
            self.assertIsNone(exits.replay([quote(15, 10)], 0, 10000, side, 30))

    def test_limit(self):
        path = [(t, 10000, 10001) for t in range(1, 601)]
        self.assertIsNone(exits.replay(path, 0, 10000, 1, 180))
        values = exits.replay(path + [(601, 10003, 10004)], 0, 10000, 1, 180)
        self.assertLess(values[0], 0)
        self.assertTrue(all(x > 0 for x in values[1:]))

    def test_restart(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""create table trades(name,start,entry,side);
        create table quotes(t,bid,ask);
        insert into trades values('a',1,10000,1),('b',1,10000,-1),('a',10,10000,1);""")
        db.executemany(
            "insert into quotes values(?,10000,10001)", [(i,) for i in range(700)]
        )
        s = {}
        for _ in range(2):
            exits.advance(db, s, ("a",))
            s = json.loads(json.dumps(s))
        self.assertEqual(s["matched_v1"]["n"], 2)
        self.assertIn("0,07%", exits.report(s))
