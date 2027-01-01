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

    def test_removed_channel_drops_cached_and_queued_work_only(self):
        old = 'zedelmlbb2284'
        self.assertNotIn(old,g.CHANNELS)
        pending = ('new','retry','no_evidence','skip','review')
        kept = ('approved','rendered','rejected')
        with patch.object(g,'CHANNELS',g.CHANNELS+[old]), closing(g.connect()) as db:
            db.executemany("INSERT INTO clips(id,author,status) VALUES(?,?,?)",
                           [(k,'@'+old.upper(),k) for k in pending+kept])
            db.execute("INSERT INTO clips(id,author) VALUES('other',?)",(g.CHANNELS[0],))
            db.executemany("INSERT INTO guide_now VALUES(?,1)",[('new',),('other',)])
        for _ in range(2):
            with closing(g.connect()) as db:
                self.assertEqual({r[0] for r in db.execute("SELECT name FROM feeds")},set(g.CHANNELS))
                self.assertEqual(db.execute("SELECT * FROM guide_now").fetchall(),[('other',1)])
                states = dict(db.execute("SELECT id,status FROM clips"))
                self.assertEqual(states['other'],'new')
                for k in pending:
                    self.assertEqual(states[k],'excluded')
                for k in kept:
                    self.assertEqual(states[k],k)

    @patch.object(g,'ask')
    def test_loops(self,ask):
        self.assertIsNone(g.compose('abcdefghijk','test',[(60,'बच्चा बने बच्चा '+'प्रटा '*30)]))
        ask.assert_not_called()

    @patch.object(g,'ask')
    def test_quote(self,ask):
        note=dict(index=0,hero='Ling',translation='Используй ультимейт, чтобы избежать контроля',
            action='Используй ультимейт',situation='Враг начинает атаку',mistake='Не трать ультимейт заранее',
            result='Избежать контроля')
        script=('Ling прыгает в драку, и враг начинает атаку. Не трать ультимейт заранее. '
                'Дождись момента, когда противник применит оглушение, и используй ультимейт, чтобы избежать контроля. '
                'Именно поэтому важно дождаться начала вражеского оглушения и сохранить способность до этого момента.')
        def run():
            ask.side_effect=[note,dict(script=script)]
            return g.compose('abcdefghijk','test',[(14,'Ling should wait for enemy stun before using ultimate to avoid crowd control.')])
        self.assertIn('?t=14',run())
        note['index']=20
        self.assertIsNone(run())
        note.update(index=0,hero='Fanny')
        self.assertIsNone(run())
        note.update(hero='Ling')
        script+=' Регулярно проверяй слабые места в своей игре.'
        self.assertIsNone(run())
        note.pop('result')
        self.assertIsNone(run())

    @patch('subprocess.check_output',return_value=b'121')
    @patch.object(g,'decode')
    def test_resume(self,decode,probe):
        with closing(g.connect()):pass
        decode.side_effect=[('hi',.9,[[0,'प्रटा '*30]]),('en',.9,[[3,'use skill']]),('hi',.1,[[0,'uncertain']])]
        results=[g.transcribe('audio','abcdefghijk',g.Path.cwd()) for _ in range(4)]
        self.assertEqual(results,[None,None,[[63,'use skill']],[[63,'use skill']]])
        self.assertEqual([x.args[1] for x in decode.call_args_list],[0,60,120])

    @patch.object(g,'gameplay',return_value=True)
    @patch.object(g,'compose',return_value='draft https://youtu.be/abcdefghijk?t=42')
    @patch('subprocess.check_output',return_value='["captions",1,[[1,"test"]]]')
    @patch.object(g.cache,"budget",return_value=2000000000)
    def test_review(self,*args):
        with closing(g.connect()) as db:
            self.assertEqual(db.execute('select count(*) from feeds').fetchone()[0],len(g.CHANNELS))
            db.execute("update feeds set due=9999999999")
            db.execute("insert into clips(id,author,due) values('abcdefghijk','test',0)")
            g.cache.GUIDES.mkdir(parents=True)
            (g.cache.GUIDES/'abcdefghijk.media').touch()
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

    def test_separate(self):
        media={'audio':dict(file_id='track',file_size=111)}
        url={'text':'https://youtu.be/fA0PQqC7CI0?si=abc-1'}
        with closing(g.connect()) as db:
            db.execute("insert into clips(id,author,status) values('fA0PQqC7CI0','test','retry')")
            for seq in [[{'text':'/guide'},media,url],[url,media],[media,url],[dict(url,reply_to_message=dict(media,**{'from':{'id':1}}))]]:
                for m in seq:
                    self.assertTrue(g.intake(m,1))
                self.assertEqual(db.execute('select * from supplied').fetchall(),[('fA0PQqC7CI0','track')])
                self.assertFalse(db.execute('select * from pending_guide').fetchall())
                db.execute('delete from supplied')
            g.intake(media,1)
            g.intake({'text':'/cancel'},1)
            g.intake(url,1)
            db.execute('update pending_guide set expires=0')
            g.intake(media,1)
            self.assertFalse(db.execute('select * from supplied').fetchall())
            self.assertIsNone(g.intake({'text':'/guides'},1))

    def test_video_reuse(self):
        import subprocess,time,sqlite3
        from pathlib import Path
        c=g.cache
        key='abcdefghi12'
        c.CACHE.mkdir()
        path=c.CACHE/(key+'.media')
        subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','color=blue:s=1280x720:r=1:d=31','-f','lavfi','-i','sine=duration=31','-c:v','mpeg4','-c:a','aac','-f','mp4',str(path)],check=True)
        with closing(sqlite3.connect("mlbb-only.sqlite3")) as jobs, closing(g.connect()) as db:
            jobs.execute("create table ml_dates(id,uploaded)")
            jobs.execute("insert into ml_dates values(?,?)",(key,time.strftime('%Y%m%d',time.gmtime())))
            jobs.commit()
            db.execute("insert into clips(id,status) values(?,'approved')",(key,))
            with patch('yt_dlp.YoutubeDL',side_effect=AssertionError),patch.object(g,'transcribe',return_value=[[0,'test']]):
                self.assertEqual(g.extract(key,Path.cwd(),0)[0],'cached')
            self.assertGreater(c.audio(path,Path('track.wav')).stat().st_size,950000)
            self.assertEqual(c.size(c.CACHE),path.stat().st_size+(c.GUIDES/(key+'.json')).stat().st_size)
            path.unlink()
            saved=c.GUIDES/path.name
            c.sweep(db,time.time()+10*c.DAY)
            self.assertTrue(saved.exists())
            db.execute("update clips set status='rejected'")
            db.execute('insert into guide_rejections values(?,?)',(key,time.time()))
            c.sweep(db,time.time()+3600)
            self.assertTrue(saved.exists())
            c.sweep(db,time.time()+2*c.DAY)
            self.assertFalse(saved.exists())

    def test_adopt(self):
        import time
        from pathlib import Path
        c=g.cache
        key='abcdefghi12'
        info=dict(id=key,title='Ling',duration=800)
        src=Path('input.mp4')
        src.write_bytes(b'video')
        retained=c.retain(Path.cwd(),key,src,info)
        dest=c.CACHE/retained.name
        with closing(g.connect()) as db:
            db.execute("insert into clips(id,status) values(?,'review')",(key,))
            db.execute('create table ml_heroes(id,name)')
            db.execute("insert into ml_heroes values(?,'Ling')",(key,))
            mode=Mock()
            mode.eligible.return_value='Fanny'
            self.assertFalse(c.adopt(key,dest,db,mode))
            mode.eligible.return_value='Ling'
            self.assertTrue(c.adopt(key,dest,db,mode))
            self.assertTrue(dest.samefile(retained))
            c.sweep(db,time.time()+8*c.DAY)
            self.assertFalse(retained.exists())
            self.assertTrue(dest.exists())
