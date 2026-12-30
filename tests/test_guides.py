import os,tempfile,unittest,json
from unittest.mock import Mock,patch
from contextlib import closing
import mlbb_guides as g

class Guides(unittest.TestCase):
    def setUp(self):
        old=os.getcwd()
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir,old)
        os.chdir(folder.name)
        self.api=Mock(return_value={'message_id':22})
    @patch('requests.post')
    def test_quote(self,post):
        obj=dict(problem='Лес?',script='Проверь куст ' *30,quote='check bush',second=14)
        def run():
            post.return_value.json.return_value={'response':json.dumps(obj)}
            return g.compose('abcdefghijk','test',[(14,'check bush')])
        self.assertIn('?t=14',run())
        obj['second']=20
        self.assertIsNone(run())
        obj.update(second=14,quote='wrong quote')
        self.assertIsNone(run())
    @patch.object(g,'compose',return_value='draft')
    @patch('subprocess.check_output',return_value='["captions",1,[[1,"test"]]]')
    def test_review(self,*args):
        with closing(g.connect()) as db:
            self.assertEqual(db.execute('select count(*) from feeds').fetchone()[0],8)
            db.execute("update feeds set due=9999999999")
            db.execute("insert into clips(id,author,due) values('abcdefghijk','test',0)")
            self.assertTrue(g.tick(self.api,1))
            self.assertFalse(g.tick(self.api,1))
            q={'callback_query':{'id':1,'data':'guide:yes:abcdefghijk','from':{'id':1},'message':{'chat':{'id':1},'message_id':22}}}
            self.assertFalse(g.handle(q,2,self.api))
            self.assertTrue(g.handle(q,1,self.api))
            q['callback_query']['data']='guide:no:abcdefghijk'
            g.handle(q,1,self.api)
            self.assertEqual(db.execute('select status from clips').fetchone()[0],'approved')

    def test_supply(self):
        with closing(g.connect()) as db:
            db.execute("insert into clips(id,author,status) values('abcdefghijk','test','retry')")
            msg={'message':{'chat':{'id':1},'from':{'id':1},'audio':{'mime_type':'audio/mpeg','file_id':'file','file_size':123},'caption':'/guide https://youtu.be/abcdefghijk'}}
            self.assertTrue(g.handle(msg,1,self.api))
            self.assertEqual(db.execute('select fid from supplied').fetchone()[0],'file')
