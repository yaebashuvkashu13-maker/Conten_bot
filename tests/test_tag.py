import unittest, tempfile, subprocess
from pathlib import Path
import mlbb_tag as m
class Tag(unittest.TestCase):
 def test_bars(self):
    import numpy as np
    f=np.zeros((360,720,3),np.uint8)
    for color in [(20,20,255),(255,100,10),(0,255,255),(0,140,255)]:
        f[150:155,300:375]=color
        self.assertIsNone(m.locate(f))
    f[150:155,300:375]=(10,230,150)
    self.assertEqual(m.locate(f),(338,150))
    f[180:185,300:375]=(10,230,150)
    self.assertIsNone(m.locate(f))
    self.assertFalse(list(m.segments([None,(300,120),None])))
 def test_export(self):
    with tempfile.TemporaryDirectory() as td:
        src=Path(td)/'01.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=black:s=1080x1920:d=1.5,drawbox=x=450:y=888:w=112:h=8:color=lime:t=fill','-threads','2',str(src)],check=True)
        before=src.read_bytes()
        self.assertEqual(m.final(src),src)
        self.assertTrue(m.prepare(src))
        self.assertEqual(src.read_bytes(),before)
        self.assertEqual(m.final(src),m.output(src))
        import cv2, numpy as np
        cap=cv2.VideoCapture(str(m.output(src)))
        ok, frame=cap.read()
        cap.release()
        self.assertTrue(ok)
        blue=frame[830:885,410:610,0]
        _,_,w,h=cv2.boundingRect((blue>110).astype('uint8'))
        self.assertLessEqual(abs(w-137),2)
        self.assertLessEqual(abs(h-27),2)
        self.assertTrue(155<np.median(blue[blue>110])<195)
        src.touch()
        self.assertEqual(m.final(src),src)
        raw=subprocess.check_output(['ffmpeg','-v','error','-ss','0.5','-i',str(m.output(src)),'-vf','crop=130:30:440:850','-frames:v','1','-pix_fmt','gray','-f','rawvideo','-'])
        self.assertGreater(max(raw),150)

 def test_jump(self):
    a,b=(360,160),(405,160)
    path=[a]*20+[None]*4+[b]*12+[None]*4+[a]*10
    points=list(m.segments(path))
    self.assertEqual(len(points),30)
    self.assertTrue(all(x==540 for i,x,y in points))
    self.assertFalse(list(m.segments([a,b]*25)))
 def test_one_missing(self):
    with tempfile.TemporaryDirectory() as td:
        src=Path(td)/'02.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',"color=black:s=1080x1920:r=30:d=1,drawbox=x=450:y=888:w=112:h=8:color=lime:t=fill:enable='not(eq(n,17))'",'-threads','2',str(src)],check=True)
        m.output(src).write_bytes(b'old trial')
        self.assertFalse(m.prepare(src))
        self.assertEqual(m.final(src),src)
