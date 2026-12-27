import unittest
from stats_bot import BUTTON, requested


class Stats(unittest.TestCase):
    def test_owner(self):
        msg = {"chat": {"type": "private", "id": 9}, "from": {"id": 9}}
        for value in (BUTTON, "/stats", "/start"):
            msg["text"] = value
            self.assertTrue(requested({"message": msg}, 9))
            self.assertFalse(requested({"message": msg}, 10))
        msg["chat"]["type"] = "group"
        self.assertFalse(requested({"message": msg}, 9))
        msg["chat"]["type"] = "private"
        msg["from"]["id"] = 1
        self.assertFalse(requested({"message": msg}, 9))


    def test_daily(self):
        import datetime
        import sqlite3
        from unittest.mock import patch
        import stats_bot

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE models(name,state);
            CREATE TABLE marks(name,day,equity);
            CREATE TABLE trades(name,end,pnl);
            INSERT INTO models VALUES ('a','{"cash":10020,"side":1}'),('b','{"cash":9995,"side":0}');
            INSERT INTO marks VALUES ('a','2026-12-26',10002),('a','2026-12-27',10023);
        """)
        start = datetime.datetime(2026,12,27,tzinfo=stats_bot.MSK)
        db.executemany("INSERT INTO trades VALUES (?,?,?)", [
            ("a",start.timestamp(),20),("b",start.timestamp()+1,-5),
            ("a",start.timestamp()-1,99),("b",start.timestamp()+86400,-88)])
        with patch.object(stats_bot,"MODELS",["a","b"]):
            result = stats_bot.daily(db,start.date())
            for value in ("+20.00", "-5.00", "+15.00", "20 015.00", "+3.00", "20 018.00", "+16.00"):
                self.assertIn(value,result)
            db.execute("DELETE FROM marks")
            self.assertIn("без оценки",stats_bot.daily(db,start.date()))
        self.assertFalse(requested({},9))
