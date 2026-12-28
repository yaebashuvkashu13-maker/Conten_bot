import sqlite3,json,unittest
import frames as f
import stats_bot

class TestFrames(unittest.TestCase):
    def test_limit(self):
        path=[(2,99,100),(4,98,99),(6,97,98),(8,100,101),(10,100,101)]
        self.assertIsNone(f.fill(path[:2],1,99))
        self.assertLess(f.fill(path,1),0)
        self.assertGreater(f.fill(path,1,99),0)
        self.assertIsNone(f.fill([(11,97,98)],1,99))
    def test_replay(self):
        db=sqlite3.connect(':memory:')
        db.execute('create table quotes(t real primary key,bid,ask,depth)')
        s={}
        for end in (1080,1200):
            db.executemany('insert or ignore into quotes values(?,?,?,?)',[(t,100+t*.002,100.01+t*.002,'[[[100,5]],[[101,1]]]') for t in range(0,end+1,2)])
            f.advance(db,s)
            s=json.loads(json.dumps(s))
            f.advance(db,s)
        for key in ('new','past'):
            for r in s['frames1'][key]['rows'].values():
                self.assertEqual(r[0],r[3])
                self.assertGreater(r[0][1],0)
                self.assertEqual(r[5][0],0)
        db.close()
    def test_access(self):
        q=dict(message=dict(chat=dict(id=2,type='private'),text='/frames',**{'from':dict(id=2)}))
        self.assertTrue(stats_bot.requested(q,2))
        self.assertFalse(stats_bot.requested(q,3))
