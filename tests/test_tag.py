import unittest, tempfile, subprocess
from pathlib import Path
import mlbb_tag as m
class Tag(unittest.TestCase):
 def test_bars(self):
    import numpy as np
    f=np.zeros((360,720,3),np.uint8)
    for color in [(20,20,255),(255,100,10)]:
        f[150:155,300:375]=color
        self.assertIsNone(m.locate(f))
    f[150:155,300:375]=(10,230,200)
    self.assertEqual(m.locate(f),(338,150))
    f[180:185,300:375]=(10,230,200)
    self.assertIsNone(m.locate(f))
    self.assertFalse(list(m.segments([None,(300,120),None])))
 def test_export(self):
    with tempfile.TemporaryDirectory() as td:
        src=Path(td)/'01.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=black:s=1080x1920:d=1.5,drawbox=x=450:y=888:w=112:h=8:color=yellow:t=fill','-threads','2',str(src)],check=True)
        before=src.read_bytes()
        self.assertEqual(m.final(src),src)
        self.assertGreater(m.render(src,m.output(src)),.8)
        self.assertEqual(src.read_bytes(),before)
        self.assertNotEqual(m.final(src),src)
        raw=subprocess.check_output(['ffmpeg','-v','error','-ss','0.5','-i',str(m.final(src)),'-vf','crop=130:30:440:850','-frames:v','1','-pix_fmt','gray','-f','rawvideo','-'])
        self.assertGreater(max(raw),150)
