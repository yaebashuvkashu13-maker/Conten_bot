import os, sys, unittest, subprocess, tempfile
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pubg_auto as bot
import mlbb_trim as trim
import mlbb_ready as r


class Trim(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        for obj, key, value in [
            (bot.pipeline, "MLBB", True),
            (r, "ACTIVE", True),
            (bot, "DB", str(self.home / "db")),
            (bot, "OUT", self.home),
            (bot, "api", Mock(return_value={"message_id": 88})),
            (r, "room", lambda: True),
        ]:
            p = patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)
        d = self.db = bot.connect()
        self.addCleanup(d.close)
        d.executescript(
            """insert into reels(id,msg,state,title) values(7,42,'liked','Ling');
    insert into ml_selection(uid,source,hero,start,end,state,clip_id) values('abc','12345678901','Ling',2,6,'sent',7);
    insert into clips(id,start,end) values(7,2,6);
    insert into video_length values(7,4);"""
        )
        self.master = bot.OUT / "7.mp4"
        self.master.write_bytes(b"old")

    def click(self, action, owner=123):
        return trim.handle(
            self.db,
            bot,
            dict(
                update_id=4,
                callback_query={
                    "id": "q",
                    "message": dict(chat=dict(id=123), message_id=42),
                    "from": dict(id=owner),
                    "data": action + ":7",
                },
            ),
            123,
        )

    def reply(self, text):
        return trim.handle(
            self.db,
            bot,
            dict(
                update_id=5,
                message={
                    "chat": dict(id=123),
                    "from": dict(id=123),
                    "text": text,
                    "reply_to_message": dict(message_id=88),
                },
            ),
            123,
        )

    def test_bounds(self):
        for action, pair in zip(
            ["late", "early", "tail", "short"], [(1, 6), (3, 6), (2, 7), (2, 5)]
        ):
            self.assertEqual(trim.bounds(action, 2, 6, 1), pair)

    def test_input(self):
        self.assertFalse(self.click("late", 999))
        self.click("late")
        for text in ["0", "-1", "abc", "3", "/cancel"]:
            self.assertTrue(self.reply(text))
        self.assertFalse(self.reply("1"))
        self.click("early")
        self.reply("1,5")
        self.assertEqual(
            self.db.execute("select a,b from trim_work").fetchone(), (3.5, 6)
        )
        self.assertEqual(
            bot.reel_action(
                self.db,
                {
                    "from": dict(id=123),
                    "message": dict(chat=dict(id=123), message_id=42),
                    "data": "reel:postall:7",
                },
                123,
            ),
            "Идёт монтаж",
        )

    def test_scheduled(self):
        self.db.execute("update reels set state='queued'")
        self.click("tail")
        self.assertFalse(self.reply("1"))

    def test_failure(self):
        self.click("tail")
        self.reply("1")
        with patch.object(r, "recut_source", side_effect=ValueError):
            trim.process(self.db, bot, 123)
        self.assertEqual(self.master.read_bytes(), b"old")
        self.assertFalse(self.db.execute("SELECT 1 FROM ml_edit_log").fetchone())
        self.assertEqual(
            self.db.execute("select state from reels").fetchone()[0], "liked"
        )

    def test_media(self):
        src = self.home / "src.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=320x180:r=25",
                "-f",
                "lavfi",
                "-i",
                "anullsrc",
                "-t",
                "8",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(src),
            ],
            check=True,
        )
        with patch.object(r,"ROOT",self.home), patch.dict(r.CFG,min_free_gb=0):
            r.save_handle("abc",src,2,6)
            self.assertIsNotNone(r.local_handle("abc",1,7))
            self.assertIsNone(r.local_handle("abc",1,10))
        for action, secs, duration in [
            ("late", "1", 5),
            ("early", "1,5", 3.5),
            ("tail", "2", 5.5),
            ("short", "1", 4.5),
        ]:
            self.click(action)
            self.reply(secs)
            with patch.object(r,"ROOT",self.home), patch.object(r,"recut_source",side_effect=AssertionError):
                trim.process(self.db, bot, 123)
            self.assertEqual(bot.api.call_args_list[-2].args[0], "editMessageMedia")
            self.assertAlmostEqual(
                float(r.mix.probe(self.master)["format"]["duration"]),
                duration,
                delta=0.12,
            )
            self.assertEqual(
                self.db.execute("select seconds from video_length").fetchone()[0],
                duration,
            )
        self.assertEqual(self.db.execute("SELECT action FROM ml_edit_log ORDER BY rowid").fetchall(),
                         [('late',), ('early',), ('tail',), ('short',)])
