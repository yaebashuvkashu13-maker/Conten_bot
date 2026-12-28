import unittest,sqlite3,json
import protect as p

class Stops(unittest.TestCase):
    def play(self,series,side=1):
        q=[]
        for i,v in enumerate(series,1):
            price=100*(1+side*v/10000)/(1-side*p.SLIP)
            q.append((i,price if side==1 else price-.01,price+.01 if side==1 else price))
        return [round(x,3) for x in p.replay(q,0,len(q),100,side,10000)]
    def test_thresholds(self):
        for d in (-1,1):
            self.assertEqual(self.play([.5,-1,-2,3],d),[3,-2,3,3,3])
            self.assertEqual(self.play([1.5,-1,-2,3],d),[3,-2,-2,3,3])
            self.assertEqual(self.play([4,2.5,2,.5,-1,-3],d),[-3,-3,-3,-1,2])
    def test_never_green(self):
        self.assertEqual(self.play([-1,-2,-5]),[-5]*5)
        self.assertIsNone(p.replay([(13,99,100)],0,13,100,1,10000))
    def test_restart(self):
        db=sqlite3.connect(':memory:')
        db.executescript("create table quotes(t,bid,ask);create table trades(name,start,end,entry,side,pnl,reason);insert into quotes values(2,100,101);insert into trades values('x',1,2,100,1,-.5,'timeout');")
        s={}
        p.advance(db,s,'x')
        s=json.loads(json.dumps(s))
        p.advance(db,s,'x')
        a=s['protect1']['x']['past']
        self.assertEqual(a['n'],1)
        self.assertAlmostEqual(a['rows'][0]['dd'],.5)
        db.close()
