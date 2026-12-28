import sqlite3, unittest, json
import level2 as l


class Shadow(unittest.TestCase):
    def test_execution(self):
        flat = [(t, 99, 101) for t in range(10)]
        for side in (-1, 1):
            self.assertLess(l.simulate(flat, side, 5, 10, 10), -190)
        path = [(0, 100, 100), (1, 101, 101), (2, 99, 99)]
        self.assertLess(l.simulate(path, 1, 15, 10, 10), 0)
        self.assertIsNone(l.simulate(path[:2], 1, 15, 10, 10))

    def test_replay(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE quotes(t REAL PRIMARY KEY,bid,ask,depth);
        CREATE TABLE trades(name,signal,start,end,side,pnl,reason,entry,exit);
        INSERT INTO trades VALUES('a',100,102,134,1,-1,'timeout',100,99);
        INSERT INTO trades VALUES('b',100,102,134,-1,1,'timeout',100,99);""")
        db.executemany(
            "INSERT INTO quotes VALUES(?,100,100.01,'[[[100,1]],[[101,2]]]')",
            [(i,) for i in range(0, 420, 2)],
        )
        db.commit()
        db.execute("PRAGMA query_only=ON")
        s = l.fresh()
        l.advance(db, s)
        self.assertEqual(s["seen"], 1)
        self.assertEqual(len(s["examples"][0][1]), 31)
        restored = json.loads(json.dumps(s))
        l.advance(db, restored)
        self.assertEqual(restored["seen"], 1)
        self.assertIsNone(l.example(db, ("x", 100, 102, 140, 1, 1, "gap", 100, 101)))

    def test_frozen(self):
        s = l.fresh()
        for i in range(100):
            l.observe(s, 500 + i * 300, ["a"], {"original": -1, "reverse": 2})
        self.assertEqual(s["trials"], 0)
        frozen = json.dumps(s["candidate"])
        for i in range(49):
            l.observe(s, 30500 + i * 300, ["a"], {"original": -1, "reverse": 1})
        self.assertEqual(json.dumps(s["candidate"]), frozen)
        self.assertEqual(s["version"], 0)
        l.observe(s, 45200, ["a"], {"original": -1, "reverse": 1})
        self.assertEqual((s["version"], s["control"], s["shadow"]), (1, -50, 50))
        self.assertFalse(l.improves([(1, 2)] * 50))
        self.assertFalse(l.improves([(1, 0)] + [(0, 0)] * 49))
        self.assertEqual(
            l.choose(l.train([(["a"], {"original": -1})]), ["a"])[0], "skip"
        )
