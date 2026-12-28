import sqlite3
import time
import unittest
from unittest.mock import Mock
import numpy as np
import mlbb_ready as ready
import mlbb_quality as q
import mlbb_traffic as traffic


class Quality(unittest.TestCase):
    def setUp(self):
        self.db = db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        ready.init(db)
        db.executescript("""
          CREATE TABLE vk_queue(id INTEGER PRIMARY KEY, approved REAL);
          CREATE TABLE tiktok_queue(id INTEGER PRIMARY KEY);
          CREATE TABLE reels(id INTEGER PRIMARY KEY, msg INTEGER, state TEXT, slot INTEGER);
        """)

    def test_edit_threshold_and_repeated_edits(self):
        db = self.db
        for n in range(12):
            uid=str(n)
            db.execute("INSERT INTO ml_selection(uid,source,start,end,clip_id,state) VALUES(?,?,12,29,?,'sent')",(uid,uid,n))
            db.execute("INSERT INTO ml_cut_plan VALUES(?, 'KDA',14,25,10,30,10,30,0,0)",(uid,))
            q.log_edit(db,uid,'early',10,30,11,30)
            q.log_edit(db,uid,'early',11,30,12,30)
            if n==11:
                self.assertEqual(q.adjust(db,'KDA',10,30,14,25,100),(10,30,11))
            db.execute("INSERT INTO vk_queue VALUES(?,?)",(n,time.time()))
        self.assertEqual(q.adjust(db,'KDA',10,30,14,25,100),(11.5,29,12))
        self.assertIn("0/12",q.summary(db))
        db.execute("UPDATE ml_cut_plan SET method='запас'")
        self.assertEqual(q.adjust(db,'запас',10,30,14,25,100),(10,29,12))
        db.execute("UPDATE ml_selection SET start=10,end=30 WHERE clip_id<8")
        self.assertEqual(q.adjust(db,'запас',10,30,14,25,100),(10,30,12))
        q.log_edit(db,'1','recut',10,30,4,36)
        self.assertEqual(len(q.history(db,'запас')),11)

    def test_bracket_and_motion(self):
        for mode in ('live','replay'):
            reads=[{mode:(n,0,1)} for n in [6,6,6,6,7,7,7,7,9,9,9,9,10,10,10,10]]
            ts=[4+i/2 for i in range(len(reads))]
            self.assertEqual(ready.review_lead([],10,4,ts,reads,[20]*len(ts)),(5.5,"границы KDA"))
            self.assertIsNone(q.sparse_start(ts,reads,[20]*len(ts),10,4,0,[(4,2)]))
            self.assertIsNone(q.sparse_start(ts,reads,[20]*9+[55]+[20]*6,10,4,0,[]))
        ts=[i/2 for i in range(80)]
        m=[1]*24+[23]*56
        self.assertEqual(ready.review_lead([(32,4)],32,4,ts,[{}]*80,m),(12,"после затишья"))
        self.assertIsNone(q.quiet_lead(ts,m,[(3,2)],4,32))
        m[4]=30
        self.assertIsNone(q.quiet_lead(ts,m,[],4,32))
        self.assertEqual(ready.review_lead([],32,4,ts,[{}]*80,m),(4,"запас"))

    def test_moving_signature(self):
        rng=np.random.default_rng(42)
        frames=rng.integers(30,220,size=(46,27,48),dtype=np.uint8)
        f=lambda x:q.sequence(range(len(x)),x,0,len(x))
        self.db.execute("INSERT INTO ml_selection(uid,source,state) VALUES('a','a','review')")
        self.db.execute("INSERT INTO ml_sequence VALUES('a',?)",(f(frames),))
        self.assertTrue(q.duplicate(self.db,f(frames[9:35]+10)))
        self.assertFalse(q.duplicate(self.db,f(frames[::-1])))
        self.assertFalse(q.moving_match(bytes(240),bytes(240)))

    def test_source_history(self):
        db=self.db
        db.execute("CREATE TABLE ml_market(id TEXT PRIMARY KEY,author TEXT)")
        for n in range(7):
            uid=str(n)
            db.execute("INSERT INTO ml_market VALUES(?,?)",(uid,"one" if n<6 else "new"))
            db.execute("INSERT INTO ml_selection(uid,source,clip_id,state,created) VALUES(?,?,?,?,?)",
                       (uid,uid,n,"sent" if n<5 else "review",time.time()))
            if n<5:
                db.execute("INSERT INTO vk_queue VALUES(?,?)",(n,time.time()))
        self.assertTrue(0 < q.source_bias(db)["5"] < 6)
        self.assertNotIn("6",q.source_bias(db))
        db.execute("DELETE FROM vk_queue WHERE id=1")
        self.assertFalse(q.source_bias(db))

    def test_temporal_jitter(self):
        # No identical frames. A consistent alignment is needed across both halves.
        left=np.random.default_rng(44).integers(0,256,(28,8),dtype=np.uint8)
        right=left[3:] ^ np.array([3,5,6,9,10,12,17,1],np.uint8)
        self.assertTrue(q.moving_match(left.tobytes(),right.tobytes()))
        self.assertFalse(q.moving_match(left.tobytes(),right[::-1].tobytes()))

    def test_wrong_hero(self):
        db=self.db
        db.executescript("""
        INSERT INTO ml_selection(uid,source,hero,start,end,state,tier) VALUES
          ('a','vid','Melissa',1,12,'review',4),('b','vid','Melissa',15,30,'ready',4),
          ('c','other','Melissa',1,12,'review',4),('d','vid','Melissa',40,60,'sent',4);
        INSERT INTO ml_shown VALUES('a',1,80);
        """)
        ready.decide(db,"kda:hero:a",81)
        self.assertEqual(ready.count(db,'review'),2)
        ready.decide(db,"kda:hero:a",80)
        self.assertEqual(dict(db.execute("SELECT uid,state FROM ml_selection")),
                         {'a':'rejected','b':'filtered','c':'review','d':'sent'})
        self.assertEqual(db.execute("SELECT hero FROM ml_wrong_hero").fetchone()[0],"Melissa")
        self.assertFalse(db.execute("SELECT 1 FROM ml_bot_flags").fetchone())

    def test_wrong_hero_approved(self):
        self.db.executescript("""INSERT INTO ml_selection(uid,source,state,clip_id)
        VALUES('a','video','sent',30);
        INSERT INTO reels VALUES(30,11,'queued',120);
        INSERT INTO vk_queue VALUES(30,150);""")
        ready.decide(self.db,"kda:hero:a",11)
        self.assertEqual(self.db.execute("SELECT state FROM reels").fetchone()[0],"queued")
        self.assertFalse(self.db.execute("SELECT 1 FROM ml_wrong_hero").fetchone())


class Traffic(unittest.TestCase):
    def test_use_once(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        traffic.init(db)
        db.executescript("CREATE TABLE cursor_state(offset);INSERT INTO cursor_state VALUES(0);")
        api=Mock()
        self.assertFalse(traffic.handle(db,api,dict(message={'text':'/traffic'}),4,None))
        api.assert_not_called()
        def telegram(method,json):
            if method=="createChatInviteLink":
                return {"invite_link":"link"+json["name"]}
            return dict(id=-7,type="channel",can_invite_users=True)
        api.side_effect=telegram
        traffic.report(db,api,'@channel')
        join={'chat':{'id':-7},'date':time.time(),'old_chat_member':{'status':'left'},
              'new_chat_member':{'status':'member','user':{'id':81}},
              'invite_link':{'invite_link':'linkMLBB · ВК'}}
        for i in range(2):
            traffic.handle(db,api,dict(chat_member=join,update_id=i),4,None)
        self.assertEqual(db.execute("SELECT offset FROM cursor_state").fetchone()[0],2)
        traffic.joined(db,dict(join,invite_link={'invite_link':'linkMLBB · TikTok'}))
        traffic.joined(db,dict(join,chat={'id':111},new_chat_member={'status':'member','user':{'id':82}}))
        traffic.joined(db,dict(join,old_chat_member={'status':'member'},new_chat_member={'status':'administrator','user':{'id':83}}))
        traffic.init(db)
        text=traffic.report(db,api,'@channel')
        self.assertEqual(db.execute("SELECT count(*) FROM ml_first_join").fetchone()[0],1)
        self.assertIn('ВК · 1 / 1',text)
        self.assertEqual(sum(call.args[0]=='createChatInviteLink' for call in api.call_args_list),4)
