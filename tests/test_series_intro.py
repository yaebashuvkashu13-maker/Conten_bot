import subprocess
import tempfile
import unittest
from pathlib import Path
import metro_mix as mix


class Intro(unittest.TestCase):
    def test_controls(self):
        for uid,hero,times,w in [
            ("1","Ling",[4,6,9],1920), ("0","Ling",[4,6],1920),
            ("0","Ling",[4,6,16],1920), ("0","Ling",[4,6,9],720),
            ("0","X:bad",[4,6,9],1920),
        ]:
            self.assertFalse(mix.series_overlay(uid,hero,times,0,13,w,1080))

    def test_render(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d)/"in.mp4", Path(d)/"out.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                "color=c=blue:s=640x360:r=5:d=13","-f","lavfi","-i","anullsrc=d=13",
                "-threads","2","-c:v","libx264","-c:a","aac",str(src)],check=True)
            overlay = mix.series_overlay("a","Ling",[14,16,19],10,13,640,360)
            self.assertTrue(overlay)
            self.assertTrue(mix.render(src,dst,0,13,lead_in=4,long_series=True,overlay=overlay))
            def frame(t,y):
                return subprocess.check_output(["ffmpeg","-v","error","-ss",str(t),
                    "-i",str(dst),"-vf",f"crop=1080:200:0:{y},format=gray",
                    "-frames:v","1","-f","rawvideo","-"])
            self.assertGreater(max(frame(1,190)),180)
            self.assertLess(max(frame(5,190)),30)
            self.assertLess(max(frame(3,1400)),30)
            counts = [frame(t,1400) for t in (5,7,10)]
            self.assertTrue(all(max(f)>150 for f in counts))
            self.assertEqual(len(set(counts)),3)
