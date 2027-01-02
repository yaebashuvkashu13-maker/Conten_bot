import unittest
import book_study as book
import experiments as exp
import flow_eval
import flow_report
import stats_bot
import test_experiments as fixtures
import test_pressure
from test_pressure import quote, sample


class Forward(unittest.TestCase):
    setUp = fixtures.Comparisons.setUp
    point = fixtures.Comparisons.point
    books = fixtures.Comparisons.books
    trade = fixtures.Comparisons.trade

    def seed(self):
        for t in range(989,1001):
            self.point(t,sample(t,86),sample(t,80))

    def test_windows(self):
        self.seed()
        self.point(1000.1,sample(1000.1,10))
        self.point(996,sample(996,69))
        self.point(991,sample(991,58))
        self.assertEqual(book.measure(self.flow,1000,1),(.8,.8,.69,.58))
        self.assertEqual(book.measure(self.flow,1000,-1),(.14,.14,.14,.14))
        self.flow.execute("DELETE FROM samples WHERE t=996")
        self.assertEqual(book.measure(self.flow,1000,1),(.8,.8,None,None))
        self.point(1000,sample(1000,75),sample(995,81))
        self.assertIsNone(book.measure(self.flow,1000,1))

    def test_repeat_and_missing_feeds(self):
        self.seed()
        for t in range(997,1001):
            self.point(t,sample(997,85),sample(t,72))
        self.assertIsNone(book.measure(self.flow,1000,1)[1])
        self.assertIsNone(book.measure(self.flow,1005,1))
        self.point(1000,sample(1001,90))
        self.assertIsNone(book.measure(self.flow,1000,1))

    def test_cut_and_restart(self):
        self.seed()
        self.db.execute("UPDATE book_launch SET cut=1001")
        exp.advance(self.db,self.paper,self.flow,1500)
        self.assertEqual(self.db.execute("SELECT count(*) FROM book_checks").fetchone()[0],0)
        exp.init(self.db,2000)
        self.assertEqual(self.db.execute("SELECT cut FROM book_launch").fetchone()[0],1001)

    def test_five_and_commands(self):
        self.seed()
        exp.advance(self.db,self.paper,self.flow,1500)
        exp.advance(self.db,self.paper,self.flow,1510)
        self.assertEqual(self.db.execute("SELECT count(*) FROM book_checks").fetchone()[0],5)
        for cmd in book.COMMANDS:
            msg={"from":{"id":7},"chat":{"id":7,"type":"private"},"text":cmd}
            self.assertTrue(stats_bot.requested({"message":msg},7))
            self.assertFalse(stats_bot.requested({"message":msg},8))
            self.assertEqual(stats_bot.detail_for(cmd),cmd)
            text=book.read(cmd,self.uri,1510)
            self.assertIn("80% · 1/1",text)
            self.assertLess(len(text),3700)
        self.assertIn("10 с · 1/1",book.read("/books1",self.uri,1510))
        self.assertNotIn("1/1",book.read("/booksday",self.uri,100000))

    def test_limit_no_fill_is_zero_not_loss(self):
        self.seed()
        path=[quote(1001,100,101),quote(1005,99,100),quote(1012,98,99),quote(1020,102,103)]
        book.record(self.db,self.flow,1,1000,1,5,path)
        self.assertEqual(self.db.execute("SELECT touch,through FROM book_checks").fetchone(),(200,None))
        self.db.executemany("INSERT INTO signals VALUES(?,?,?,?,1)",[(1,book.NAMES[0],1000,1),(2,book.NAMES[0],1000,-1)])
        self.db.execute("INSERT INTO book_checks VALUES(2,-7,.69,.69,.69,.69,9,10)")
        self.db.commit()
        text=book.read("/books1",self.uri,1005)
        self.assertIn("Касание · 1/2",text)
        self.assertIn("Проход · 0/2",text)
        self.assertIn("Шорт 70% · 0/1",text)
        self.assertIn("без лучшей -7.00",text)

    def test_holdout(self):
        for i in range(405):
            self.db.execute("INSERT INTO signals VALUES(?,?,?,?,1)",(i,book.NAMES[0],1000+i,1))
            self.db.execute("INSERT INTO book_checks VALUES(?,1,.71,NULL,NULL,NULL,NULL,NULL)",(i,))
        self.db.commit()
        text=book.read("/books1",self.uri,1500)
        self.assertIn("100/100 · +100.00",text)
        self.assertIn("300/300 · +300.00",text)


class Archive(unittest.TestCase):
    setUp=test_pressure.Paired.setUp
    add=test_pressure.Paired.add

    def test_historical_book_thresholds(self):
        self.db.execute("DELETE FROM samples WHERE t=100")
        self.add(100,bid=77)
        flow_eval.advance(self.db,self.paper)
        text=flow_report.read("/flow",self.uri,120)
        self.assertIn("75% · 1/1",text)
        self.assertIn("80% · 0/1",text)
