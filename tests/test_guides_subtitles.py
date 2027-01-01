import os,tempfile,unittest,subprocess,json
from pathlib import Path
from unittest.mock import patch,Mock
from contextlib import closing
import mlbb_montage as m,mlbb_subtitles as s

class Captions(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir,os.getcwd())
        os.chdir(tmp.name)
        self.words=[(' Иди',0,.3,.9),(' на',.3,.5,.9),(' эксп',.5,1.3,.9)]
    def test_words(self):
        rows=s.groups(self.words)
        self.assertEqual(rows[0][2],['EXP',50,130])
        self.assertRaises(ValueError,s.correct,rows,'1 {bad}')
        s.correct(rows,'1 Держи контроль')
        self.assertEqual(rows[0][-1][2],130)
        s.write_ass(rows,Path('out.ass'))
        self.assertIn(r'{\c&H00E0FF&}контроль',Path('out.ass').read_text())
    def test_edit(self):
        master=Path('video.mp4')
        subprocess.run('ffmpeg -v error -f lavfi -i color=black:s=1080x1920:r=5:d=2 -f lavfi -i sine=duration=2 -threads 2 -c:v libx264 -c:a aac video.mp4'.split(),check=True)
        with patch.object(s,'transcribe',return_value=s.groups(self.words)):
            out,track=s.prepare(master)
        def audio(p):
            return subprocess.check_output(['ffmpeg','-v','error','-i',str(p),'-map','0:a','-c','copy','-f','adts','-'])
        self.assertEqual(audio(out),audio(master))
        rgb=subprocess.check_output('ffmpeg -v error -ss 0.6 -i titled.mp4 -vf crop=960:160:40:1290 -frames:v 1 -pix_fmt rgb24 -f rawvideo -'.split())
        self.assertTrue(any(r>180 and g>145 and b<100 for r,g,b in zip(rgb[::3],rgb[1::3],rgb[2::3])))
        api=Mock(return_value={'message_id':8})
        with closing(m.connect()) as db:s.save(db,7,5,*track)
        msg=dict(message_id=5,chat=dict(id=7))
        q={'id':'1','from':{'id':7},'message':msg,'data':'cut:subs'}
        self.assertFalse(m.handle(dict(callback_query=q),8,api))
        self.assertTrue(m.handle(dict(callback_query=q),7,api))
        self.assertTrue(m.handle(dict(message={'message_id':6,'chat':msg['chat'],'from':q['from'],'text':'1 Иди на мид'}),7,api))
        self.assertTrue(m.process(None,api,7))
        self.assertEqual(api.call_args.args[0],'sendVideo')
        with closing(m.connect()) as db:
            self.assertEqual(json.loads(db.execute('select words from guide_subs where mid=8').fetchone()[0])[0][-1][0],'мид')
