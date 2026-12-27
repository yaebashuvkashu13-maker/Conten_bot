import sqlite3, unittest, datetime as dt
import report, paper


class Reports(unittest.TestCase):
    def test_delivery(self):
        db = sqlite3.connect(":memory:")
        paper.init(db)
        now = dt.datetime(2026, 1, 1, 12, tzinfo=paper.MSK)
        state = {}
        sent = []

        def run(send=sent.append):
            report.notify(db, now, send, lambda s: None, state)

        run()
        run()
        self.assertEqual(len(sent), 1)
        for pnl in (12, -7):
            db.execute(
                "insert into trades(name,end,pnl,side,reason) values(?,?,?,?,?)",
                ("Тренд", now.timestamp(), pnl, 1, "stop" if pnl < 0 else "target"),
            )
        with self.assertRaises(RuntimeError):
            run(lambda t: (_ for _ in ()).throw(RuntimeError()))
        self.assertEqual(state["last"], 0)
        run()
        self.assertIn("+5.00 ₽", sent[-1])
        self.assertIn("-7.00 ₽", sent[-1])
        now = now.replace(day=2, hour=0, minute=5)
        run()
        run()
        self.assertEqual(len(sent), 3)
        self.assertIn("01.01", sent[-1])
