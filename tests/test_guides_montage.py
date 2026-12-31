import os, tempfile, unittest, subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
import mlbb_montage as m


class Edit(unittest.TestCase):
    def setUp(self):
        old = os.getcwd()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, old)
        os.chdir(folder.name)
        self.api = Mock(return_value={"message_id": 22})

    def send(self, i, **kw):
        msg = {"chat": {"id": 7}, "from": {"id": 7}, "message_id": i, **kw}
        return m.handle({"message": msg}, 7, self.api)

    def row(self):
        with closing(m.connect()) as db:
            return db.execute("select state,voice from voice_edits").fetchone()

    def test_isolation(self):
        self.assertFalse(
            m.handle(
                {"message": {"chat": {"id": 7}, "from": {"id": 2}, "text": "/exp"}},
                7,
                self.api,
            )
        )
        self.assertFalse(self.send(3, audio=dict(file_id="unrelated")))
        self.send(4, text="/montage")
        self.send(5, voice=dict(file_id="a", file_size=23000000))
        self.assertEqual(self.row(), ("voice", None))
        self.send(6, text="/cancel")
        self.assertIsNone(self.row())

    @patch.object(m, "fetch", return_value=Path("a"))
    @patch.object(m, "duration", return_value=18.6)
    @patch.object(m, "candidate", return_value=[])
    def test_fallback(self, *args):
        self.send(2, text="/exp")
        self.send(3, audio=dict(file_id="v"))
        with patch.object(m.shutil, "disk_usage", return_value=Mock(free=5 * 10**9)):
            self.assertTrue(m.process(None, self.api, 7))
        self.assertEqual(self.row(), ("video", "v"))
        self.send(5, video=dict(file_id="clip"))
        self.assertEqual(self.row(), ("queued", "v"))

    @patch.object(m, "candidate", return_value=[Path("game")])
    @patch.object(m, "duration", return_value=320)
    @patch.object(m, "locate", return_value=[125, 135, 145, 165])
    def test_timing(self, *args):
        src, spans = m.plan(None, "exp", None, 18.6)
        self.assertEqual(len(spans), 5)
        self.assertAlmostEqual(sum(n for s, n in spans), 18.6)
        self.assertTrue(all(s >= 0 and n > 0 for s, n in spans))

    def test_render(self):
        self.send(1, text="/montage")
        self.send(2, voice=dict(file_id="audio"))
        self.send(3, video=dict(file_id="game"))
        subprocess.run(
            "ffmpeg -v error -f lavfi -i testsrc2=s=320x180:r=15:d=4 -c:v mpeg4 game.mp4".split(),
            check=True,
        )
        subprocess.run(
            "ffmpeg -v error -f lavfi -i sine=duration=2.5 a.wav".split(), check=True
        )
        with patch.object(
            m, "fetch", side_effect=[Path("a.wav"), Path("game.mp4")]
        ), patch.object(m.shutil, "disk_usage", return_value=Mock(free=2 * 10**9)):
            self.assertTrue(m.process(None, self.api, 7))
            self.assertFalse(m.process(None, self.api, 7))
        self.assertEqual(self.row(), ("done", "audio"))
        self.assertEqual(self.api.call_args.args[0], "sendVideo")
        self.assertEqual(self.api.call_args.kwargs["data"]["chat_id"], 7)
        q = {
            "id": 1,
            "data": "cut:replace",
            "from": {"id": 7},
            "message": {"chat": {"id": 7}, "message_id": 22},
        }
        self.assertTrue(m.handle({"callback_query": q}, 7, self.api))
        self.assertEqual(self.row(), ("video", "audio"))

    def test_direct_voice(self):
        import mlbb_guides as g

        with closing(g.connect()) as db:
            db.execute(
                "INSERT INTO clips(id,msg,status,draft) VALUES('abcdefghijk',42,'review','https://youtu.be/abcdefghijk?t=95')"
            )
            msg = dict(voice={"file_id": "voice"}, reply_to_message={"message_id": 42})
            self.assertTrue(self.send(43, **msg))
            self.assertIsNone(self.row())
            g.cache.GUIDES.mkdir(parents=True)
            src = g.cache.GUIDES / "abcdefghijk.media"
            src.touch()
            self.assertTrue(self.send(44, **msg))
            self.assertEqual(self.row(), ("queued", "voice"))
            self.assertEqual(
                db.execute("SELECT status FROM clips").fetchone()[0], "approved"
            )
            with patch.object(m, "duration", return_value=120):
                self.assertEqual(m.plan(db, "abcdefghijk", None, 18), (src, [(93, 18)]))

class ExpRouting(unittest.TestCase):
    def test_route(self):
        self.assertTrue(m.needs_fighter("Первая Черепаха · если играешь на экспе"))
        self.assertFalse(m.needs_fighter("Ланселот забирает Черепаху в лесу"))

    @patch("mlbb_guides.hud",return_value=(6,5))
    @patch.object(m,"match_start",return_value=25)
    @patch.object(m,"duration",return_value=740)
    @patch.object(m,"candidate",return_value=[Path("fighter.media")])
    def test_clock(self,*args):
        from unittest.mock import Mock
        db=Mock()
        db.execute.return_value.fetchone.return_value=("Minsitthar",)
        self.assertEqual(m.fighter_shots(db,24)[1:],([(135,24)],"Minsitthar",True))
        with patch.object(m,"candidate",return_value=[]):
            self.assertFalse(m.fighter_shots(db,24)[1])
