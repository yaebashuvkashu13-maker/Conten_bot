import sqlite3, unittest
import mlbb_ready as r

class Intervals(unittest.TestCase):
    def test_queue(self):
        db=sqlite3.connect(':memory:')
        r.init(db)
        for i,src,a,b in [(1,'x',0,45),(2,'x',33,45),(3,'x',45,60),(4,'y',33,45),(5,'x',59.99,70)]:
            db.execute("INSERT INTO ml_selection(uid,source,start,end,score,state) VALUES(?,?,?,?,50,'review')",(str(i),src,a,b))
        db.execute("INSERT INTO ml_shown VALUES('3',1,NULL)")
        r.prune_overlaps(db)
        self.assertEqual(set(db.execute("SELECT uid FROM ml_selection WHERE state='filtered'")),{('1',),('5',)})
        db.execute("UPDATE ml_selection SET state='rejected' WHERE uid='3'")
        self.assertTrue(r.overlaps(db,'x',59,61))
        self.assertFalse(r.overlaps(db,'x',60,80))
        self.assertFalse(r.overlaps(db,'x',0,33))
