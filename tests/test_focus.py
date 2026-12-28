import sqlite3,time,unittest
from unittest.mock import Mock
import mlbb_ready as r
import mlbb_news as n

class Focus(unittest.TestCase):
    def test_layouts(self):
        for mode in ('live','replay'):
            samples=[{mode:(i//3,0,1)} for i in range(12)]
            ts=[i/2 for i in range(12)]
            self.assertEqual(r.review_lead([],4.5,3,ts,samples,[0]*12)[0],1.5)
            for i in (0,5):
                motion=[0]*12
                motion[i]=55
                if i: self.assertEqual(r.review_lead([],4.5,3,ts,samples,motion)[1],"запас")
    def test_single(self):
        self.assertEqual(r.review_lead([],50,3,[50],[{'live':(9,2,1)}],[0])[1],"запас")
    def test_chain(self):
        self.assertEqual(r.review_lead([(41,2),(44,3),(46,4)],50,5,[],[],[]),(31,"по баннерам"))
    def test_feed(self):
        html="""<title>MLBB</title><div class="tgme_widget_message" data-post="eternal_mlbb/123"><time datetime="2026-01-01"></time><div class="tgme_widget_message_text">Патч на тестовом сервере меняет баланс героев и время перезарядки навыков героя #EternalMLBB <a href="https://shop.example">Купить алмазы выгодно</a></div></div>"""
        feed=lambda s:n.parse_feed("eternal_mlbb",s.encode())[0]
        self.assertNotIn('алмазы',feed(html)[0]['caption'])
        self.assertFalse(feed(html.replace('Патч','Реклама Патч')))
    def test_script(self):
        db=sqlite3.connect(':memory:')
        db.execute('create table news(code,msg,target,state,created,text,photo)')
        db.execute("insert into news values('abcd',1,2,'review',?,'Новая стратегия',NULL)",(time.time(),))
        db.commit()
        api=Mock()
        q={'message':{'chat':{'id':7},'message_id':1},'from':{'id':7},'data':'news:script:abcd'}
        self.assertEqual(n.decide(db,q,8,api,2),'Нет доступа')
        api.assert_not_called()
        n.decide(db,q,7,api,2)
        self.assertIn('карте',api.call_args.kwargs['json']['text'])
        self.assertEqual(db.execute('select state from news').fetchone()[0],'review')
        db.close()
