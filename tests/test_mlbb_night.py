import datetime as dt
import json
import unittest
from unittest.mock import patch
import numpy as np
import test_mlbb_ready as base
import mlbb_night as n
import mlbb_ready as r


class Night(unittest.TestCase):
    setUp = base.Queue.setUp
    put = base.Queue.put

    def test_ref_is_independent_and_shadow_cannot_upgrade(self):
        self.put("ref")
        self.put("other",state="review")

        self.db.execute("INSERT INTO ml_evidence VALUES('other',8,3,?)",
                        (json.dumps(dict(uid="other",layout="",state="review")),))
        self.db.commit()
        frame=np.random.default_rng(42).integers(0,255,(720,1280,3),dtype=np.uint8)
        # Uniform colours inside cells of the normalized grid stay visible at 10px.
        import cv2
        frame=cv2.resize(frame[:120,:200],(1280,720),interpolation=cv2.INTER_NEAREST)
        samples=[n.features(frame)]*3
        with patch.object(n,'archived_samples',return_value=samples):
            for _ in range(3):
                n.backfill(self.db,r)
        votes={uid:json.loads(raw)["vote"] for uid,raw in self.db.execute("SELECT * FROM ml_visual_archive")}
        self.assertEqual(votes,{"ref":"unknown","other":"match"})
        self.assertEqual(r.count(self.db,"review"),1)
        self.assertFalse(r.personal_series(self.db,'other','other',2,16,3))
        sig=n.signature(samples,'live')
        changed=sig.copy()
        changed[0]=255-sig[0]
        self.assertEqual(n.compare(changed,sig),'different')
        self.assertEqual(n.compare(255-sig,sig),'unknown')
        self.assertIsNone(n.signature(samples[:1],'live'))

    def test_order(self):
        for key,score in (("bad",.08),("good",.9),("new",None)):
            self.db.execute("INSERT INTO jobs(id,platform,state) VALUES(?,'YouTube','ready')",(key,))
            self.db.execute("INSERT INTO ml_dates VALUES(?,'20260101')",(key,))
            self.db.execute("INSERT INTO ml_heroes VALUES(?,'Ling')",(key,))
            self.db.execute("INSERT INTO ml_evidence VALUES(?,8,3,?)",(key,json.dumps(dict(readable=score))))
        def pick():
            return base.bot.pipeline.next_recording(self.db,100)[0]
        self.assertEqual(pick(),"good")
        self.db.execute("UPDATE jobs SET state='done' WHERE id='good'")
        self.assertEqual(pick(),"new")
        self.db.execute("UPDATE jobs SET priority=1 WHERE id='bad'")
        self.assertEqual(pick(),"bad")

    def test_midnight(self):
        now=dt.datetime(2027,1,2,4,tzinfo=r.MSK)
        for t in (0,6):
            self.db.execute("INSERT INTO ml_evidence VALUES('test',?,3,?)",(t,json.dumps(
                dict(checked=now.timestamp()-t*3600,state='ready',visual=dict(vote='match')))))
        text=n.report(self.db,now,5,30)
        for part in ('01.01','подготовлено 1','5.0/ч','1 из 1'):
            self.assertIn(part,text)
