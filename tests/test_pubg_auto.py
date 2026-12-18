import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import subprocess
import json

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import pubg_auto as bot


class AutoTest(unittest.TestCase):
    def setUp(self):
        with patch.object(bot,"DB",":memory:"):
            self.db = bot.connect()
        self.addCleanup(self.db.close)

    def test_rejections(self):
        self.db.execute("INSERT INTO clips(sent) VALUES(1)")
        for i, action in enumerate([*bot.REASONS, "npc", "yes"]):
            self.assertTrue(bot.feedback(self.db, {"update_id":i, "callback_query":{
                "from":{"id":42},"message":{"chat":{"id":42}}, "data":action+":1"}},42))
            self.assertEqual(self.db.execute("SELECT vote FROM clips").fetchone()[0],
                             1 if action=="yes" else -1)
            self.assertEqual(self.db.execute("SELECT count(*) FROM rejection_reasons").fetchone()[0],
                             0 if action=="yes" else min(i+1,5))

    def test_silence(self):
        self.assertIsNone(bot.choose(bot.np.zeros(110250),bot.profile(self.db)))

    def test_visual_filter(self):
        frames = bot.np.zeros((24,54,96),dtype="uint8")
        pcm = bot.np.zeros(8*11025)
        def run():
            with patch("metro_visual.subprocess.check_output",return_value=frames.tobytes()):
                return list(bot.visual_candidates(Path("example.mp4"),pcm,bot.profile(self.db)))
        with patch("metro_visual.score_kill_notification_segment") as detect:
            self.assertFalse(run())
            detect.assert_not_called()
            frames[::2] = 100
            detect.return_value = (.1,dict(notification_frames=12,notification_hit=False))
            self.assertFalse(run())
            detect.return_value = (.6,dict(notification_frames=12,notification_hit=True))
            self.assertEqual(len(run()),1)

    @patch("pubg_auto.visual_candidates",return_value=[(.6,0,14,[0,0,0,0])])
    def test_delivery(self, candidates):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=320x180:d=14",
                "-f","lavfi","-i",r"aevalsrc=if(between(t\,3\,10)*lt(mod(t\,0.3)\,0.016)\,0.8*sin(6000*t)\,0):d=14",
                "-c:a","pcm_s16le",str(folder/"src.mkv")],check=True)
            with patch.object(bot,"YoutubeDL"), patch.object(bot,"api") as api:
                self.assertTrue(bot.process(self.db,"abcdefghijk",42,folder))
                data = api.call_args.kwargs["data"]
                self.assertEqual(data["chat_id"],42)
                self.assertEqual(len(json.loads(data["reply_markup"])["inline_keyboard"]),6)
            length = subprocess.check_output(["ffprobe","-v","error","-show_entries","format=duration",
                "-of","csv=p=0",str(folder/"clip.mp4")])
            self.assertTrue(13.9 <= float(length) <= 14.1)
            self.assertEqual(self.db.execute("SELECT sent FROM clips").fetchone()[0],1)

    def test_learning(self):
        self.db.execute("INSERT INTO clips(features,sent) VALUES('[0.3,0.2,0,0]',1)")
        def click(action,owner=42):
            return bot.feedback(self.db,{"update_id":4,"callback_query":{"from":{"id":owner},
                "message":{"chat":{"id":42}},"data":action+":1"}},42)
        self.assertFalse(click("yes",43))
        self.assertTrue(click("yes"))
        self.assertGreater(bot.profile(self.db)[0][0],0)
        click("no")
        click("tail")
        click("tail")
        click("early")
        weights,pre,post = bot.profile(self.db)
        self.assertLess(weights[0],0)
        self.assertEqual((pre,post),(.4,3.5))
