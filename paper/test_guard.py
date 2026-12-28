import sqlite3,unittest,guard

class Guard(unittest.TestCase):
    def play(self,ret,side=1):
        quotes=[]
        for i,r in enumerate(ret,1):
            px=100*(1+side*r/10000)/(1-side*guard.SLIP)
            quotes.append((2*i,px if side==1 else px-.01,px+.01 if side==1 else px))
        return guard.replay(quotes,0,2*len(ret),side,100,10000)[1]
    def test_fill(self):
        for side in (-1,1):
            self.assertEqual([round(x) for x in self.play([3,1,-1,-2,-4],side)],[-4,-1,-2,-4,-4])
    def test_early(self):
        v=self.play([-2]*5+[-3,-5,-6,-7,-9])
        self.assertEqual([round(x) for x in v],[-9,-9,-9,-3,-7])
    def test_gap(self):
        self.assertIsNone(guard.replay([(14,99,100)],0,14,1,100,10000))
    def test_past_only(self):
        db=sqlite3.connect(':memory:')
        db.executescript("""create table trades(name,signal,start,end,side,entry,pnl,reason);
        create table quotes(t,bid,ask);
        insert into quotes values(1,99,100),(5,100.1,100.2);
        insert into trades values('ml',1,3,5,1,100,9.4995,'target');""")
        s={}
        for _ in range(2):guard.advance(db,s,'ml')
        self.assertEqual(s['guard1']['errors'],[.25,.25])
        self.assertEqual(s['guard1']['n'],1)
        db.close()
