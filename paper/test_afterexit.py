import json
import sqlite3
import unittest
from unittest.mock import Mock
import afterexit as a
import stats_bot


class After(unittest.TestCase):
    def test_sides_and_costs(self):
        for side in (-1,1):
            p=a.trace([(t,99.99,100.01) for t in range(2,604,2)],0,side,100,.001,.001)
            self.assertEqual(len(p),5)
            self.assertTrue(all(mark==fill<0 for mark,fill in p))

    def test_stop_first_and_delay(self):
        path=[(t,99.8 if t==2 else 99.7 if t==4 else 101,102) for t in range(2,604,2)]
        results=a.trace(path,0,1,100,.001,.001)
        for mark,fill in results:
            self.assertGreater(mark,0)
            self.assertAlmostEqual(fill,99.7*.99995/100-1)
        self.assertIsNone(a.trace(path[10:],0,1,100,.001,.001))
        self.assertIsNone(a.trace(path[:-1],0,1,100,.001,.001))

    def test_horizons(self):
        path=[(t,100+t/10000,101) for t in range(2,604,2)]
        for t,(mark,fill) in zip(a.TIMES,a.trace(path,0,1,100,.001,.001)):
            self.assertAlmostEqual(mark,(100+t/10000)*.99995/100-1)
            self.assertAlmostEqual(fill,(100+(t+2)/10000)*.99995/100-1)

    def test_aggregate(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""create table trades(name,signal,start,end,side,entry,exit,reason);
            create table quotes(t real primary key,bid,ask);
            insert into trades values('x',99,100,132,1,100.02,99.99,'timeout');
            insert into trades values('x',199,200,232,1,100.02,99.99,'stop');
            insert into trades values('x',299,300,332,1,100.02,99.99,'timeout');""")
        db.executemany("insert into quotes values(?,100,100.01)",[(t,) for t in range(100,800,2)])
        db.execute("pragma query_only=ON")
        s={}
        for i in range(2):
            a.advance(db,s,{'x':(1,.001,.001)},['x'])
            s=json.loads(json.dumps(s))
        g=s[a.KEY]
        self.assertEqual((g['total']['n'],g['pending'],g['pairs']['x']['both']),(1,1,3))
        f=Mock()
        f.read_text.return_value=json.dumps(s)
        self.assertIn('обе в минус 3',a.report(f))
        self.assertLess(len(a.report(f)),4000)
        for v in ('/after',stats_bot.AFTER):
            msg=dict(message=dict(chat=dict(type='private',id=4),text=v,**{'from':{'id':4}}))
            self.assertTrue(stats_bot.requested(msg,4))
            self.assertFalse(stats_bot.requested(msg,1))
            self.assertEqual(stats_bot.detail_for(v),4)
