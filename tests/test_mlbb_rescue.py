import os
import unittest
from unittest.mock import patch, Mock
import json
import cv2
import numpy as np
import test_mlbb_ready as base
import mlbb_ready as r
import mlbb_counter as c


class Rescue(unittest.TestCase):
    setUp=base.Queue.setUp
    put=base.Queue.put

    def prepare(self):
        self.put("check",state="review")
        self.raw=json.dumps(dict(uid="check",ts=[6,7,8],kda=[{}, {}, {}],cuts=[False]*3,banners=[[8,3]]))
        self.db.execute("insert into ml_evidence values('check',8,3,?)",(self.raw,))
        self.db.commit()

    def run_check(self,personal):
        self.prepare()
        frame=np.zeros((1920,1080,3),np.uint8)
        frame[656:1264]=90
        cap=Mock()
        cap.read.return_value=(True,frame)
        reads=[dict(live=(5+int(i>=9)+int(i>=14)+int(i>=20) if personal else 5,0,3)) for i in range(26)]
        times=[.25+i/2 for i in range(26)]
        self.db.execute("update ml_evidence set event=12,details=replace(details,'[8, 3]','[12, 3]')")
        self.db.commit()
        with patch.object(r.cv2,'VideoCapture',return_value=cap),patch.object(r,'inspect',return_value=(None,times,[18]*26,[],reads)):
            self.assertEqual(r.reread(self.db,lambda:None),personal)
            self.assertFalse(r.reread(self.db,lambda:None))
        self.assertEqual(r.personal_series(self.db,'check','check',2,16,3),personal)
        self.assertEqual(r.count(self.db),int(personal))

    def test_foreign(self):
        self.run_check(False)

    def test_personal(self):
        self.run_check(True)

    def test_already_shown(self):
        self.prepare()
        self.db.execute("INSERT INTO ml_shown VALUES('check',1,27)")
        with patch.object(r,'inspect',side_effect=AssertionError):
            self.assertFalse(r.reread(self.db,lambda:None))

    def test_scale(self):
        images=[]
        for i in range(10):
            im=np.zeros((55,360,3),np.uint8)
            for x,anchor,digit in zip((22,78,129),c.ANCHORS[0],(5,2,4)):
                im[15:33,x:x+16]=anchor[:,:,None]*240
                cv2.putText(im,str(digit),(x+18,31),0,.65,(255,255,255),1,cv2.LINE_AA)
            images.append(cv2.resize(im,None,fx=1.25,fy=1.25,interpolation=cv2.INTER_CUBIC))
        reads=[{} for _ in images]
        c.retry_icons(images,reads,'live',[0]*10)
        self.assertEqual(reads[0].get('live'),(5,2,4))

    def test_flag_one(self):
        field=np.full((46,78),255,np.uint8)
        for x in (4,35):
            pts=np.array([(x,13),(x+11,5),(x+17,5),(x+17,37),
                          (x+10,37),(x+10,17),(x,21)],np.int32)
            cv2.fillPoly(field,[pts],0)
        self.assertEqual(c._number(field),11)
