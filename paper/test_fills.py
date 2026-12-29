import sqlite3
import unittest
import json
from unittest.mock import Mock
import fills as f
import stats_bot
from paper import MODELS


def tick(t,b=100,a=100.01):
    return t,b,a,json.dumps([[[b,16],[b-.01,20]],[[a,50]]])


class Fills(unittest.TestCase):
    def test_book(self):
        self.assertAlmostEqual(f.prices(tick(1),-1)[4],99.9964)
        self.assertEqual(f.prices(tick(1),1)[4],100.01)
        with self.assertRaises(ValueError):
            f.sweep([[100,4]],100,1)
        with self.assertRaises(ValueError):
            f.sweep([[100,4],[99,50]],100,1)

    def test_flat(self):
        for side in (-1,1):
            t,r=f.replay(map(tick,range(0,34,2)),0,side,30,MODELS[f.ML])
            self.assertEqual(t,32)
            self.assertEqual(len(r),20)
            self.assertTrue(0>r[0]>r[4]>r[8]>r[12])
            self.assertLess(r[16],r[0])

    def test_trigger_then_fill(self):
        rows=[tick(0),tick(2,100.025,100.035),tick(4),tick(6,101,101.1),tick(8,102,102.1)]
        t,r=f.replay(iter(rows),0,1,30,MODELS[f.ML])
        self.assertLess(r[0],0)
        self.assertGreater(r[1],100)
        self.assertEqual(t,8)
        self.assertIsNone(f.replay(iter([tick(0),tick(13)]),0,1,30,MODELS[f.ML]))

    def test_split(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript('create table quotes(t,bid,ask,depth);create table trades(name,signal,start,side,reason,end);')
        db.executemany('insert into quotes values(?,?,?,?)',map(tick,range(0,401,2)))
        db.executemany("insert into trades values(?,?,?,1,'timeout',?)",[(f.ML,i-2,i,i+32) for i in (10,30,100,200,380)])
        db.execute('pragma query_only=ON')
        s={}
        for i in (120,500):
            f.advance(db,s,MODELS,i)
            s=json.loads(json.dumps(s))
        g=s[f.KEY]['models'][f.ML]
        self.assertEqual((g['past']['n'],g['past']['skip'],g['new']['n']),(1,2,1))
        file=Mock()
        file.read_text.return_value=json.dumps(s)
        for text,detail in stats_bot.FILL_COMMANDS.items():
            msg=dict(message=dict(chat=dict(type='private',id=4),text=text,**{'from':{'id':4}}))
            self.assertTrue(stats_bot.requested(msg,4))
            self.assertFalse(stats_bot.requested(msg,1))
            self.assertEqual(stats_bot.detail_for(text),detail)
            self.assertLess(len(f.report(file,detail-5)),3900)
