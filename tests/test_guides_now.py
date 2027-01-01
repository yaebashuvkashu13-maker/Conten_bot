import os,tempfile,unittest,json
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
        with patch.object(g.subprocess,'check_output',return_value='["cached",0,null]'),patch.object(g,'compose',return_value='https://youtu.be/abcdefghijk?t=1'),patch.object(g,'gameplay',return_value=True):
            for _ in range(2):self.assertTrue(g.manual_step(self.api,1))
        self.assertFalse(g.manual_pending())
        with closing(g.connect()) as db:
            self.assertEqual(db.execute('SELECT status FROM clips').fetchone()[0],'review')

    def test_no_evidence(self):
        g.handle(self.update,1,self.api)
        with patch.object(g.subprocess,'check_output',return_value='["cached",0,[]]'),patch.object(g,'compose',return_value=None):
            g.manual_step(self.api,1)
        self.assertFalse(g.manual_pending())
        self.assertIn('нет подтверждённого сценария',self.api.call_args.kwargs['json']['text'])

    @patch.object(g,'gameplay',return_value=True)
    @patch.object(g,'ask',return_value={})
    def test_no_editorial_fallback(self,ask,game):
        with closing(g.connect()) as db:
            db.execute("UPDATE guide_minutes SET lines=?",('[ [64,"We invade their blue buff with the team"] ]',))
            self.assertIsNone(g.tactical(db,'abcdefghijk','author','video'))
            with patch.object(g,'macro_script',return_value=('We invade their blue buff with the team','перевод','озвучка')):
                body=g.tactical(db,'abcdefghijk','author','video')
                self.assertIn('?t=64',body)
                self.assertNotIn('Источник темы',body)

    @patch.object(g,'gameplay',return_value=False)
    def test_no_game(self,game):
        with closing(g.connect()) as db:
            db.execute("UPDATE guide_minutes SET lines=?",('[ [64,"We invade their blue buff with the team"] ]',))
            self.assertIsNone(g.tactical(db,'abcdefghijk','author','video'))
            game.assert_called_once()
            db.execute("UPDATE guide_minutes SET prob=0.3")
            self.assertIsNone(g.tactical(db,'abcdefghijk','author','video'))
            game.assert_called_once()

    @patch.object(g,'visual_gameplay',side_effect=ValueError)
    def test_motion(self,visual):
        with patch.object(g,'hud',return_value=(6,0)):
            self.assertFalse(g.gameplay('clip',45))
        with patch.object(g,'hud',return_value=(5,5)):
            self.assertTrue(g.gameplay('clip',45))
        visual.assert_not_called()
        with patch.object(g,'hud',return_value=(0,5)):
            self.assertFalse(g.gameplay('clip',45))
        visual.assert_called_once()

    def test_preview_before_card(self):
        def encode(cmd, **kwargs):
            self.assertEqual(cmd[cmd.index('-ss')+1],'62')
            self.assertTrue(str(cmd[cmd.index('-i')+1]).endswith('abcdefghijk.media'))
            g.Path(cmd[-1]).write_bytes(b'preview')
        with closing(g.connect()) as db, patch.object(g.subprocess,'run',side_effect=encode):
            g.send_draft(db,self.api,1,'abcdefghijk','https://youtu.be/abcdefghijk?t=64','today')
        self.assertEqual([x.args[0] for x in self.api.call_args_list],['sendVideo','sendMessage'])

    @patch.object(g,'show_source')
    @patch.object(g,'translate_play',return_value='Сначала посмотри на карту и только потом заходи в лес вместе с командой.')
    @patch.object(g,'hud',side_effect=[(0,5),(6,5)])
    def test_move_past_rejected_window(self,hud,translate,preview):
        line="You should check the map and go into the jungle with your team before you fight the enemy."
        with closing(g.connect()) as db:
            db.execute("UPDATE clips SET status='no_evidence'")
            db.execute("UPDATE guide_minutes SET lines=?",(json.dumps([[2,line],[95,line+' Take the buff.']]),))
            g.request_now(db)
        self.assertTrue(g.manual_step(self.api,1))
        self.assertEqual(hud.call_count,2)
        self.assertEqual(translate.call_count,1)
        self.assertIn('?t=2',self.api.call_args.kwargs['json']['text'])
        self.assertEqual(preview.call_args.args[-1],2)
        with closing(g.connect()) as db:
            self.assertEqual(db.execute('SELECT reason FROM guide_checks').fetchone()[0],'frames')
            self.assertIsNone(next(g.cached_candidates(db),None))

    @patch.object(g,'show_source')
    @patch.object(g,'translate_play',return_value='Перед атакой дождись союзников и выходи в лес вместе с ними.')
    @patch.object(g,'hud',return_value=(5,4))
    def test_prioritize_cached_over_empty(self,hud,translate,preview):
        with closing(g.connect()) as db:
            db.execute("INSERT INTO guide_now VALUES('abcdefghijk',2)")
            key='otherabcdef'
            (g.cache.GUIDES/(key+'.media')).touch()
            db.execute("INSERT INTO clips(id,status,author) VALUES(?,'no_evidence','author')",(key,))
            db.execute("INSERT INTO guide_now VALUES(?,0)",(key,))
            line='When you see the enemy you should check the map and go into the jungle with your team.'
            db.execute("INSERT INTO guide_minutes VALUES(?,120,'en',.95,?)",(key,json.dumps([[125,line]])))
        with patch.object(g.subprocess,'check_output',side_effect=AssertionError):
            g.manual_step(self.api,1)
        self.assertIn('otherabcdef?t=125',self.api.call_args.kwargs['json']['text'])
        self.assertFalse(g.manual_pending())

    @patch.object(g.requests,'post')
    def test_require_exact_evidence(self,post):
        local="You can invade their blue buff with your team once the enemy jungler has gone to the other lane."
        voice="Пока вражеский лесник на другой линии, можно вместе с командой забрать его синий бафф."
        def result(evidence, useful):
            post.return_value.json.return_value={'response':json.dumps(dict(evidence=evidence,useful=useful,voice=voice))}
            return g.translate_play(local)
        self.assertIsNone(result("Always go to the turtle first before he arrives",True))
        self.assertIsNone(result(local,False))
        self.assertEqual(result(local,True),voice)
