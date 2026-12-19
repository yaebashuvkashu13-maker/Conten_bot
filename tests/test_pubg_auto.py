import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import metro_mix
import metro_visual
import pubg_auto as bot


class AutoTest(unittest.TestCase):
    def setUp(self):
        with patch.object(bot, "DB", ":memory:"):
            self.db = bot.connect()
        self.addCleanup(self.db.close)

    @patch.dict(os.environ, INTERVAL="3600", DAILY_LIMIT="2")
    def test_adaptive_pause(self):
        delay = bot.guard.next_delay
        self.assertEqual(delay(self.db, 10000), 1800)
        self.db.execute("INSERT INTO pending VALUES('s','p',0,15,'[]')")
        self.assertEqual(delay(self.db, 10000), 1800)
        self.db.execute("INSERT INTO deliveries VALUES(9999)")
        self.assertEqual(delay(self.db, 10000), 3600)
        self.assertEqual(delay(self.db, 15000), 1800)
        self.db.execute("INSERT INTO deliveries VALUES(10000)")
        self.assertEqual(delay(self.db, 15000), 1800)
        with patch.object(bot, "search", return_value=[]) as search:
            with self.assertRaises(RuntimeError):
                bot.cycle(self.db, 42)
            search.assert_called_once()

    @patch.object(bot, "api")
    def test_buttons(self, api):
        self.db.execute("INSERT INTO clips(source) VALUES('test')")
        msg = {
            "chat": {"id": 42},
            "message_id": 7,
            "reply_markup": {"inline_keyboard": [[{"callback_data": "yes:1"}]]},
        }
        for i, (action, label) in enumerate(
            [
                ("why", "Свернуть"),
                ("run", "✅ Беготня"),
                ("late", "✅ Начать раньше"),
                ("close", "Правки ✅"),
                ("yes", "👍 ✅"),
            ]
        ):
            q = {"from": {"id": 42}, "message": msg, "data": action + ":1"}
            ok = bot.feedback(self.db, {"callback_query": q, "update_id": i}, 42)
            bot.refresh_buttons(self.db, q, 42, ok)
            msg["reply_markup"] = api.call_args.kwargs["json"]["reply_markup"]
            self.assertIn(label, str(msg["reply_markup"]))
        self.assertNotIn("👎 ✅", str(msg))
        self.assertEqual(api.call_count, 5)

    def test_manual_keyboard(self):
        g = bot.guard
        with patch.object(bot, "api") as api:
            g.send(api, 42, "OK", g.RUNNING)
            button = api.call_args.kwargs["json"]["reply_markup"]["keyboard"][0][0]["text"]
            msg = dict(chat=dict(id=42, type="private"), text=button, date=bot.time.time())
            self.assertNotEqual(button, g.BUTTON)
            msg["from"] = {"id": 42}
            self.assertTrue(g.request({"message": msg}, 42))

    def test_owner_control(self):
        message = dict(
            chat=dict(id=42, type="private"),
            text=bot.guard.BUTTON,
            date=bot.time.time(),
        )
        message["from"] = {"id": 42}
        self.assertTrue(bot.guard.request({"message": message}, 42))
        self.assertFalse(bot.guard.request({"message": message}, 43))
        message["chat"]["type"] = "group"
        self.assertFalse(bot.guard.request({"message": message}, 42))
        message["chat"]["type"] = "private"
        message["date"] -= 600
        self.assertFalse(bot.guard.request({"message": message}, 42))

    def test_recover_stuck_worker(self):
        g = bot.guard
        g.pulse()
        self.addCleanup(g.REQUEST.clear)
        self.db.execute("INSERT INTO pending VALUES('a','queued',0,15,'[]')")
        self.db.commit()
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "worker.py"
            script.write_text(
                "import time,os,json,pathlib\npathlib.Path(os.environ['METRO_PROGRESS']).write_text(json.dumps([time.monotonic()-9999,'analysis','stuck']))\ntime.sleep(60)"
            )
            self.assertEqual(g.run_once(str(script), self.db), "timeout")
            self.assertTrue(
                self.db.execute(
                    "SELECT 1 FROM cooldown WHERE source='stuck'"
                ).fetchone()
            )
            g.REQUEST.set()
            self.assertEqual(g.run_once(str(script), self.db), "manual")
            g.REQUEST.clear()
            script.write_text("pass")
            self.assertEqual(g.run_once(str(script), self.db), "done")
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM pending").fetchone()[0], 1
            )

    def test_rejections(self):
        self.db.execute("INSERT INTO clips(sent) VALUES(1)")
        for i, action in enumerate([*bot.REASONS, "npc", "yes"]):
            self.assertTrue(
                bot.feedback(
                    self.db,
                    {
                        "update_id": i,
                        "callback_query": {
                            "from": {"id": 42},
                            "message": {"chat": {"id": 42}},
                            "data": action + ":1",
                        },
                    },
                    42,
                )
            )
            self.assertEqual(
                self.db.execute("SELECT vote FROM clips").fetchone()[0],
                1 if action == "yes" else -1,
            )
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM rejection_reasons").fetchone()[0],
                0 if action == "yes" else min(i + 1, 5),
            )

    def test_cached_samples(self):
        frames = bot.np.zeros((24, 54, 96), dtype="uint8")
        frames[::2] = 100
        pcm = bot.np.zeros(8 * 11025)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "metro_visual.subprocess.check_output", return_value=frames.tobytes()
            ),
            patch(
                "metro_visual.score_kill_notification_segment",
                return_value=(0, dict(notification_frames=12)),
            ) as detect,
        ):
            folder = Path(tmp)
            for i in range(12):
                metro_visual.cv2.imwrite(str(folder / f"{i:04d}.jpg"), frames[i])
            list(metro_visual.scan(Path("example"), pcm, bot.profile(self.db), folder))
            self.assertEqual(len(detect.call_args.kwargs["sample_frames"]), 12)
            (folder / "0005.jpg").unlink()
            list(metro_visual.scan(Path("example"), pcm, bot.profile(self.db), folder))
            self.assertIsNone(detect.call_args.kwargs["sample_frames"])

    def test_visual_filter(self):
        frames = bot.np.zeros((24, 54, 96), dtype="uint8")
        pcm = bot.np.zeros(8 * 11025)

        def run():
            with patch(
                "metro_visual.subprocess.check_output", return_value=frames.tobytes()
            ):
                return list(
                    metro_visual.visual_candidates(
                        Path("example.mp4"), pcm, bot.profile(self.db)
                    )
                )

        with patch("metro_visual.score_kill_notification_segment") as detect:
            self.assertFalse(run())
            detect.assert_not_called()
            frames[::2] = 100
            detect.return_value = (
                0.1,
                dict(notification_frames=12, notification_hit=False),
            )
            self.assertFalse(run())
            detect.return_value = (
                0.6,
                dict(notification_frames=12, notification_hit=True),
            )
            self.assertEqual(len(run()), 1)

    def test_repeated_dislikes(self):
        for i in range(3):
            self.db.execute(
                "INSERT INTO clips(features,vote,sent) VALUES('[0,0,0,0]',-1,1)"
            )
        accept = bot.preference_filter(self.db)
        self.assertFalse(accept([0, 0, 0, 0]))
        self.assertTrue(accept([0.4, 0.4, 0.4, 0]))
        self.db.execute("UPDATE clips SET vote=1 WHERE id=2")
        self.assertTrue(bot.preference_filter(self.db)([0, 0, 0, 0]))

    def test_queue(self):
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:

                def fake(path, folder, settings, accept):
                    path.write_bytes(b"scene")
                    return [(t, t + 15, [0.1] * 4, path) for t in (40, 0, 20)]

                def combine(paths, target):
                    self.assertEqual(len(set(paths)), 3)
                    target.write_bytes(b"video")
                    return 45

                with (
                    patch.object(bot, "collect", fake),
                    patch.object(bot, "join", combine),
                    patch.object(bot, "api") as api,
                ):
                    for i in range(3):
                        self.db.execute(
                            "INSERT INTO pending VALUES(?,?,0,15,'[]')",
                            (str(i + 5), str(i)),
                        )
                    with patch.object(
                        bot, "collect", return_value=[(0, 15, [], Path("missing"))]
                    ):
                        bot.stage(self.db, "1", Path("video"), Path("."))
                    self.assertFalse(bot.deliver(self.db, 42))
                    bot.stage(self.db, "2", Path("video"), Path("."))
                    api.side_effect = RuntimeError
                    with self.assertRaises(RuntimeError):
                        bot.deliver(self.db, 42)
                    self.assertEqual(
                        self.db.execute("SELECT count(*) FROM pending").fetchone()[0], 6
                    )
                    api.side_effect = None
                    self.assertTrue(bot.deliver(self.db, 42))
                    data = api.call_args.kwargs["data"]
                    self.assertEqual(data["caption"].count("youtu.be/2?"), 3)
                    self.assertEqual(
                        [
                            r[0]
                            for r in self.db.execute(
                                "SELECT start FROM clips ORDER BY id"
                            )
                        ],
                        [0, 20, 40],
                    )
                    keys = json.loads(data["reply_markup"])["inline_keyboard"]
                    self.assertEqual(
                        [r[0]["callback_data"] for r in keys],
                        ["yes:1", "yes:2", "yes:3"],
                    )
                    self.assertFalse(bot.deliver(self.db, 42))
                    self.assertEqual(
                        self.db.execute("SELECT sum(sent) FROM clips").fetchone()[0], 3
                    )
            finally:
                os.chdir(old)

    def test_nonoverlap(self):
        candidates = [
            (0.9, 0, 15, []),
            (0.8, 8, 23, []),
            (0.7, 16, 31, []),
            (0.6, 32, 47, []),
        ]
        with (
            patch("metro_mix.subprocess.check_output", return_value=b"00"),
            patch("metro_mix.visual_candidates", return_value=candidates),
            patch("metro_mix.render", return_value=True),
        ):
            scenes = metro_mix.collect(Path("src"), Path("."), bot.profile(self.db))
            self.assertEqual([s[0] for s in scenes], [0, 16, 32])

    @unittest.skipUnless(os.getenv("METRO_RENDER_TEST") == "1", "opt-in FFmpeg test")
    def test_real_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=blue:s=320x180:d=13",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=600:duration=13",
                    str(src),
                ],
                check=True,
            )
            scene = src.with_name("scene.mp4")
            self.assertTrue(metro_mix.render(src, scene, 0, 12.5))
            target = src.with_name("out.mp4")
            self.assertAlmostEqual(metro_mix.join([scene] * 3, target), 37.5, delta=0.2)
            v, a = metro_mix.probe(target)["streams"]
            self.assertEqual(
                (v["width"], v["height"], a["codec_type"]), (1080, 1920, "audio")
            )

    def test_search(self):
        with (
            patch.object(bot, "YoutubeDL") as yt,
            patch.object(bot, "process", return_value=True) as process,
        ):
            yt.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [
                    {"title": "Erangel Metro Royale", "id": "11111111111"},
                    {"title": "PUBG", "id": "22222222222"},
                    {"title": "Метро Рояль", "id": "33333333333"},
                ]
            }
            bot.cycle(self.db, 42)
            self.assertEqual(process.call_args.args[1], "33333333333")

    def test_learning(self):
        self.db.execute("INSERT INTO clips(features,sent) VALUES('[0.3,0.2,0,0]',1)")

        def click(action, owner=42):
            return bot.feedback(
                self.db,
                {
                    "update_id": 4,
                    "callback_query": {
                        "from": {"id": owner},
                        "message": {"chat": {"id": 42}},
                        "data": action + ":1",
                    },
                },
                42,
            )

        self.assertFalse(click("yes", 43))
        self.assertTrue(click("yes"))
        self.assertGreater(bot.profile(self.db)[0][0], 0)
        click("no")
        click("tail")
        click("tail")
        click("early")
        weights, pre, post = bot.profile(self.db)
        self.assertLess(weights[0], 0)
        self.assertEqual((pre, post), (0.4, 3.5))
