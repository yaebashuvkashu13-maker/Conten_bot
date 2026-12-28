import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
import regimes as r
import stats_bot


class Modes(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE quotes(t REAL PRIMARY KEY,bid REAL,ask REAL);
            CREATE TABLE trades(name,signal,start,end,side,entry,exit,reason);""")

    def sample(self, signal, price=101, step=0, spread=0.01, reason='timeout'):
        self.db.executemany("INSERT INTO quotes VALUES (?,?,?)", [
            (signal-i,100-step*i,100-step*i+spread) for i in range(0,66,2)])
        self.db.execute("INSERT INTO trades VALUES ('a',?,?,?,1,100,?,?)",
                        (signal, signal+2, signal+34, price, reason))

    def test_chronological(self):
        for i in range(1,31):
            self.sample(i*100)
        self.sample(3100,99)
        self.sample(3200,reason="gap")
        self.sample(3300,spread=.05)
        self.sample(3400,step=.002)
        self.db.execute("PRAGMA query_only=ON")
        state={}
        r.advance(self.db,state,["a"],now=3000)
        model=state[r.VERSION]["models"]["a"]
        self.assertEqual(model['past']['warm'],30)
        g=model['new']
        # First out-of-sample trade must be taken despite its future loss.
        self.assertEqual((g["take"],g["warm"],g["wide"],g["miss"]),(1,1,1,1))
        self.assertAlmostEqual(g["kept"],-100)
        self.assertAlmostEqual(g["kept_dd"],100)
        self.assertLess(g["stress"],g["kept"])
        restored=json.loads(json.dumps(state))
        r.advance(self.db,restored,["a"],now=8000)
        self.assertEqual(state[r.VERSION]['models'],restored[r.VERSION]['models'])
        self.assertEqual(restored[r.VERSION]['cut'],3000)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json'
            p.write_text(json.dumps(restored))
            self.assertIn("Двойное проскальзывание",r.report(p))

    def test_context_uses_only_past(self):
        for i, (step,mode) in enumerate([(0,'Боковик'),(.002,'Рост'),(-.002,'Падение'),(.009,'Скачки')],1):
            self.sample(100*i,step=step)
            self.assertEqual(r.context(self.db,100*i)[0],mode)
        self.db.execute("DELETE FROM quotes WHERE t BETWEEN 155 AND 176")
        self.assertIsNone(r.context(self.db,200))
        self.assertEqual(r.decision([-1]*100,0.0001),"weak")
        self.assertEqual(r.decision([10]*30,0.0004),"wide")

    def test_costs(self):
        for side in (-1,1):
            a,b=r.returns(100,100,side)
            self.assertEqual(a,0)
            self.assertAlmostEqual(b,-1,places=3)

    def test_private(self):
        for text in [stats_bot.REGIMES,'/regimes']:
            msg={'message':{'chat':{'type':'private','id':7},'from':{'id':7},'text':text}}
            self.assertTrue(stats_bot.requested(msg,7))
            self.assertFalse(stats_bot.requested(msg,8))
            self.assertEqual(stats_bot.detail_for(text),3)
        self.assertEqual([stats_bot.detail_for(t) for t in ("/stats","/frames","/protect")],[0,1,2])
