import os,tempfile,unittest
from contextlib import closing
from unittest.mock import Mock,patch
import mlbb_guides as g

class Manual(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir,os.getcwd())
        os.chdir(tmp.name)
        self.api=Mock(return_value={'message_id':7})
        g.cache.GUIDES.mkdir(parents=True)
        (g.cache.GUIDES/'abcdefghijk.media').touch()
        with closing(g.connect()) as db:
            db.execute("INSERT INTO clips(id,status,author) VALUES('abcdefghijk','retry','a')")
            db.execute("INSERT INTO guide_minutes VALUES('abcdefghijk',0,'en',1,'[[1,\"skill\"]]')")
        self.update=dict(callback_query=dict(data='guide:now',id='1',message=dict(chat=dict(id=1)),**{'from':dict(id=1)}))

    def test_button(self):
        self.assertFalse(g.handle(self.update,2,self.api))
        for _ in range(2):self.assertTrue(g.handle(self.update,1,self.api))
        self.assertTrue(g.manual_pending())
        self.assertIn('уже',self.api.call_args.kwargs['json']['text'])
        with patch.object(g.subprocess,'check_output',return_value='["cached",0,null]'),patch.object(g,'compose',return_value='url?t=1'),patch.object(g,'gameplay',return_value=True):
            for _ in range(2):self.assertTrue(g.manual_step(self.api,1))
        self.assertFalse(g.manual_pending())
        with closing(g.connect()) as db:
            self.assertEqual(db.execute('SELECT status FROM clips').fetchone()[0],'review')

    def test_no_evidence(self):
        g.handle(self.update,1,self.api)
        with patch.object(g.subprocess,'check_output',return_value='["cached",0,[]]'),patch.object(g,'compose',return_value=None):
            g.manual_step(self.api,1)
        self.assertFalse(g.manual_pending())
        self.assertIn('без сценария',self.api.call_args.kwargs['json']['text'])
