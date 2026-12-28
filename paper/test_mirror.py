import sqlite3,unittest,json
import mirror as m

class TestMirror(unittest.TestCase):
    def test_decisions(self):
        self.assertIsNone(m.choose([[1,2]]*19))
        self.assertIsNone(m.choose([[-1,-2]]*20))
        self.assertEqual(m.choose([[.001,-.002]]*20),0)
        self.assertEqual(m.choose([[-.001,.002]]*20),1)
    def test_fill(self):
        p=[(t,100,100.01) for t in range(0,35,2)]
        for side in (-1,1):
            self.assertEqual(m.replay(p,side,True)[0],18)
            t,r=m.replay(p,side)
            self.assertEqual(t,32)
            self.assertLess(r,0)
        self.assertIsNone(m.replay(p[::7],1))
    def test_green(self):
        p=[(t,100,100.01) for t in range(0,35,2)]
        p[1]=(2,100.04,100.05)
        self.assertEqual(m.replay(p,1,True)[0],32)
    def test_resume(self):
        db=sqlite3.connect(':memory:')
        db.executescript('create table quotes(t,bid,ask);create table trades(name,signal,start,end,side,reason);')
        s={}
        for i in [100,200]:
            db.executemany('insert into quotes values(?,100,100.01)',[(i+t,) for t in range(0,65,2)])
            db.execute("insert into trades values('ml',?,?,?,1,'timeout')",(i-1,i,i+32))
            m.advance(db,s,'ml')
            s=json.loads(json.dumps(s))
            m.advance(db,s,'ml')
        for k in ('past','new'):
            self.assertEqual(s['mirror1'][k]['entered'],[1,1,1,0])
        db.close()
