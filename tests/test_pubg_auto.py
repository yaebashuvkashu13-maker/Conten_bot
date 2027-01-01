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


class VideoTimes(unittest.TestCase):
    def test_youtube_off(self):
        with patch.object(bot.requests,"request") as req:
            with self.assertRaises(ValueError):
                bot.publish_reel(1,"test",("youtube",))
            req.assert_not_called()
        import mlbb_news
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            video=Path(tmp)/"test.mp4"
            video.write_bytes(b"test")
            config=Mock()
            config.read_text.return_value='{"zernio":"test"}'
            with patch.object(mlbb_news,"CONFIG",config), patch.object(bot.mlbb_tag,"final",return_value=video), patch.object(bot.requests,"put",return_value=Mock(status_code=200)), patch.object(bot.requests,"request") as req:
                req.return_value.json.side_effect=[
                    dict(accounts=[dict(platform=p,accountId=p,canPost=True) for p in ("youtube","instagram")]),
                    dict(uploadUrl="dummy",publicUrl="dummy"),dict(post={"_id":"ok","status":"published"})]
                bot.publish_reel(1,"test",("youtube","instagram"))
                self.assertEqual(req.call_args.kwargs["json"]["platforms"],[dict(platform="instagram",accountId="instagram")])

    def test_download(self):
        import sqlite3
        db=sqlite3.connect(":memory:")
        db.execute("CREATE TABLE reels(id INTEGER,msg INTEGER,state TEXT)")
        db.execute("INSERT INTO reels VALUES(3,4,'new')")
        msg=dict(chat=dict(id=7),message_id=4)
        q={"from":{"id":7},"message":msg,"data":bot.download_row(3)[0]["callback_data"]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(bot,"OUT",Path(tmp)), patch.object(bot,"api") as api, patch.object(bot.threading,"Thread") as thread:
            (Path(tmp)/"3.mp4").write_bytes(b"video")
            self.assertEqual(bot.reel_action(db,q,8),"Недоступно")
            thread.assert_not_called()
            thread.return_value.start.side_effect=lambda: bot.send_mp4(7,"3",msg)
            api.side_effect=lambda method,**kw: self.assertEqual((method,kw["files"]["document"][1].read()),("sendDocument",b"video"))
            self.assertIn("MP4",bot.reel_action(db,q,7))
            api.assert_called_once()
            self.assertEqual(db.execute("SELECT state FROM reels").fetchone()[0],"new")

    def test_vk_limits(self):
        import sqlite3
        db=sqlite3.connect(':memory:')
        db.executescript("""CREATE TABLE reels(id INTEGER PRIMARY KEY,msg INTEGER,state TEXT,slot INTEGER UNIQUE,title TEXT);
        CREATE TABLE tiktok_queue(id INTEGER PRIMARY KEY,state TEXT DEFAULT 'queued');
        CREATE TABLE vk_queue(id INTEGER PRIMARY KEY, approved REAL, slot INTEGER,state TEXT DEFAULT 'queued',link TEXT);
        CREATE TABLE video_requests(id INTEGER PRIMARY KEY,target INTEGER);""")
        start=int(bot.dt.datetime(2027,1,1,8,tzinfo=bot.MSK).timestamp())
        with patch.object(bot,'api'),patch.object(bot.time,'time',return_value=start):
            for i in range(16):
                with db: db.execute("INSERT INTO reels(id,msg,state) VALUES(?,?,'liked')",(i,i))
                q={'from':{'id':7},'data':bot.choices(i,'liked')[0]['callback_data'],'message':{'chat':{'id':7},'message_id':i,'reply_markup':{'inline_keyboard':[]}}}
                for _ in range(2): bot.reel_action(db,q,7)
            self.assertEqual(db.execute("SELECT slot,count(*) FROM vk_queue GROUP BY slot ORDER BY slot").fetchall(),[(start+h*3600,n) for h,n in [(1,5),(4,5),(9,5),(25,1)]])
            self.assertEqual(db.execute("SELECT count(*) FROM reels WHERE slot IS NOT NULL").fetchone()[0],6)
            self.assertEqual(db.execute("SELECT count(*) FROM reels WHERE state='vk_only'").fetchone()[0],10)
            slots=[s for s, in db.execute("SELECT slot FROM reels WHERE slot IS NOT NULL ORDER BY id")]
            self.assertEqual(slots,[start+h*3600+offset for offset in (0,30) for h in (1,4,9)])
            self.assertEqual([bot.platforms(s) for s in slots],
                             [("instagram",)]*6)
            self.assertEqual(bot.book(db,start,extra=True),start+25*3600+30)
            self.assertEqual(db.execute("SELECT id FROM tiktok_queue ORDER BY id").fetchall(),[(0,),(1,),(2,)])
            with patch.object(bot,'vk_send',return_value='submitted') as upload:
                for key in (1,1,4):bot.tiktok_step(db,key,'Title')
                upload.assert_called_once_with(1,'Title','tiktok')
            with patch.object(bot,'vk_send',side_effect=TimeoutError) as upload:
                for _ in range(2):bot.tiktok_step(db,2,'Title')
                self.assertEqual(upload.call_count,1)
                self.assertEqual(db.execute("SELECT state FROM tiktok_queue WHERE id=2").fetchone(),('check',))
            with patch.object(bot,'vk_send',side_effect=['preclick','submitted']) as upload,patch.object(bot.time,'sleep'):
                bot.tiktok_step(db,0,'Title')
                self.assertEqual(upload.call_count,2)
                self.assertEqual(db.execute("SELECT state FROM tiktok_queue WHERE id=0").fetchone(),('submitted',))
            bot.more_videos(db,7)
            bot.more_videos(db,7)
            self.assertEqual(db.execute("SELECT target FROM video_requests").fetchone()[0],26)
            self.assertTrue(bot.available(db))
        with patch.object(bot,'api'),patch.object(bot,'vk_send',return_value='clip-234820335_1') as send,patch.object(bot.time,'time',return_value=start+3600):
            for _ in range(6): bot.vk_step(db,7)
            self.assertEqual(send.call_count,5)

    def test_calendar(self):
        import sqlite3
        db=sqlite3.connect(':memory:')
        db.execute('CREATE TABLE reels(slot INTEGER UNIQUE)')
        def at(day,hour):
            return bot.dt.datetime(2027,1,day,hour,tzinfo=bot.MSK).timestamp()
        for d,h in [(1,9),(1,12),(1,17),(2,9)]:
            slot=bot.book(db,at(1,8))
            self.assertEqual(slot,at(d,h))
            db.execute("INSERT INTO reels VALUES(?)",(slot,))
        self.assertEqual(bot.book(db,at(2,12)),at(2,17))
        self.assertEqual(bot.book(db,at(2,17)),at(3,9))
        db.execute('DELETE FROM reels')
        for h in (1,2,3):
            db.execute("INSERT INTO reels VALUES(?)",(at(1,h),))
        self.assertEqual(bot.book(db,at(1,8)),at(2,9))

class AutoTest(unittest.TestCase):
    def setUp(self):
        with patch.object(bot, "DB", ":memory:"):
            self.db = bot.connect()
        self.addCleanup(self.db.close)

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

    @patch.dict(os.environ,HIGHLIGHT_GAME="metro")
    def test_manual_keyboard(self):
        g = bot.guard
        with patch.object(bot, "api") as api:
            g.send(api, 42, "OK", g.RUNNING)
            button = api.call_args.kwargs["json"]["reply_markup"]["keyboard"][0][0][
                "text"
            ]
            msg = dict(
                chat=dict(id=42, type="private"), text=button, date=bot.time.time()
            )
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

    def test_personal_notification(self):
        import metro_hud

        f = bot.np.zeros((360, 300, 3), dtype="uint8")
        for a, b in [(60, 95), (120, 150), (190, 230)]:
            f[195:204, a:b] = (240, 240, 40)
        self.assertIsNone(metro_hud.banner(f))
        f[178:186, 85:110] = (0, 185, 235)
        f[178:186, 125:166] = 220
        self.assertIsNone(metro_hud.banner(f))
        f[212:220, 116:182] = (0, 45, 230)
        self.assertEqual(list(metro_hud.events([f])), [])
        self.assertEqual(list(metro_hud.events([f] * 12)), [0.0])

    def test_timing_and_audio(self):
        pcm = bot.np.zeros(30 * 11025, dtype="int16")
        with patch("metro_hud.scan_video", return_value=[15.0]):

            def detect():
                return list(
                    metro_visual.scan(
                        Path("input"),
                        pcm,
                        bot.profile(self.db),
                        None,
                        offset=240,
                        exhaustive=True,
                    )
                )

            self.assertFalse(detect())
            for t in (12, 13, 14):
                pcm[t * 11025 : t * 11025 + 440] = 15000
            self.assertEqual(detect()[0][1:3], (5.0, 18.0))

    def test_adaptive_bounds(self):
        pcm = bot.np.zeros(45 * 11025, dtype="int16")
        for t in (21, 26, 29):
            pcm[t * 11025 : t * 11025 + 440] = 15000
        self.assertEqual(metro_visual.fight_bounds(pcm, 20, 10, 23), (10, 23))
        for t in bot.np.arange(7, 28, 0.2):
            i = int(t * 11025)
            pcm[i : i + 440] = 15000
        a, b = metro_visual.fight_bounds(pcm, 20, 10, 23)
        self.assertLess(a, 10)
        self.assertGreater(b, 28)
        self.assertLessEqual(b - a, 24)
        self.assertLess(b, 30)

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
                dict(
                    notification_frames=12,
                    notification_hit=True,
                    notification_event_index=3,
                ),
            )
            self.assertFalse(run())
            for i in [20, 30, 40]:
                pcm[i * 220 : (i + 1) * 220] = 12000
            self.assertEqual(len(run()), 1)
            detect.return_value[1]["notification_class"] = "teammate_kill"
            self.assertFalse(run())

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

    def test_reason_pair(self):
        for i in (1, 2):
            self.db.execute(
                "INSERT INTO clips(id,features,vote,sent) VALUES(?, '[0,0,0,0]',-1,1)",
                (i,),
            )
            self.db.execute("INSERT INTO rejection_reasons VALUES(?,'run')", (i,))
        self.assertFalse(bot.preference_filter(self.db)([0, 0.11, 0, 0]))
        self.assertTrue(bot.preference_filter(self.db)([0, 0.4, 0, 0]))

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
                    "color=blue:s=320x180:d=29",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=600:duration=29",
                    str(src),
                ],
                check=True,
            )
            scene = src.with_name("scene.mp4")
            self.assertTrue(metro_mix.render(src, scene, 0, 12.5))
            target = src.with_name("out.mp4")
            for n in (1, 2):
                self.assertAlmostEqual(
                    metro_mix.join([scene] * n, target, flexible=True),
                    12.5 * n,
                    delta=0.2,
                )
            self.assertAlmostEqual(metro_mix.join([scene] * 3, target), 37.5, delta=0.2)
            self.assertTrue(metro_mix.render(src, scene, 0, 24))
            self.assertAlmostEqual(metro_mix.join([scene] * 3, target), 72, delta=0.2)
            self.assertTrue(metro_mix.render(src, scene, 0, 27, lead_in=4))
            self.assertAlmostEqual(metro_mix.join([scene]*3, target, flexible=True),81,delta=0.3)
            v, a = metro_mix.probe(target)["streams"]
            self.assertEqual(
                (v["width"], v["height"], a["codec_type"]), (1080, 1920, "audio")
            )

    def test_search(self):
        with (
            patch.object(bot, "YoutubeDL") as yt,
            patch.object(bot.pipeline, "ARCHIVE", Path("nonexistent")),
        ):
            yt.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [
                    {"title": "Erangel Metro Royale", "id": "11111111111"},
                    {"title": "PUBG", "id": "22222222222"},
                    {"title": "Метро Рояль", "id": "33333333333"},
                ]
            }
            bot.pipeline.discover(self.db, bot)
            self.assertEqual(
                self.db.execute("SELECT id FROM jobs").fetchall(), [("33333333333",)]
            )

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


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp.name)
        self.p = bot.pipeline
        self.db = bot.connect()
        self.addCleanup(self.db.close)
        for folder in (self.p.CACHE, self.p.QUEUE, self.p.ARCHIVE):
            folder.mkdir()
        self.env = patch.dict(os.environ, OWNER_ID="42")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.space = patch("metro_pipeline.shutil.disk_usage")
        self.space.start().return_value.free = 70 * 10**9
        self.addCleanup(self.space.stop)

    def test_links(self):
        for url in [
            "https://twitch.tv/videos/123456",
            "https://vkvideo.ru/video-42_2",
            "https://live.vkvideo.ru/test/record/abcdef-111",
            "https://kick.com/name/videos/abcdefab-abcd-abcd-abcd-abcdefabcdef",
            "https://www.youtube.com/watch?v=12345678901&t=1",
        ]:
            self.p.add(self.db, url)
        self.p.add(self.db, "https://youtu.be/12345678901")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 5)
        for url in [
            "https://twitch.tv/a/videos",
            "https://kick.com/b/videos",
            "https://vkvideo.ru/@channel",
        ]:
            self.assertIn("подключён", self.p.add(self.db, url))
        for url in [
            "https://127.0.0.1/a",
            "file:///tmp/x",
            "https://twitch.tv@localhost/videos/1",
        ]:
            self.assertIn("Нужна", self.p.add(self.db, url))
        self.assertIsNone(bot.limit({"duration": 14400}))
        self.assertTrue(bot.limit({"duration": 14401}))
        self.assertTrue(bot.limit({"duration": 30, "is_live": True}))

    def test_pause_isolated(self):
        self.p.add(self.db, "https://youtu.be/12345678901")
        self.p.add(self.db, "https://twitch.tv/videos/9876")
        with patch("metro_pipeline.YoutubeDL") as yt:
            client = yt.return_value.__enter__.return_value
            client.extract_info.side_effect = RuntimeError("Sign in to confirm")
            self.p.download(self.db, bot)
            self.p.download(self.db, bot)
            self.assertIn("twitch.tv", client.extract_info.call_args.args[0])
            self.assertIn("нужно подтверждение", self.p.stats(self.db))
            self.assertEqual(self.p.download(self.db, bot)[0], 15)

    def test_rotation(self):
        db, pipe = self.db, self.p
        db.executemany(
            "INSERT INTO jobs(id,state,duration,pos,platform) VALUES(?,'ready',?,?,'Twitch')",
            [("stream", 10260, 8160), ("short", 600, 0)],
        )
        self.assertEqual(pipe.next_recording(db, 100)[0], "short")
        db.execute("INSERT INTO pending VALUES('stream','a',0,13,'[]')")
        self.assertIn("1/3", pipe.stats(db))
        for i in range(3):
            self.assertEqual(pipe.next_recording(db, 100)[0], "stream")
            pipe.rotate(db, "stream", 0, 100)
        self.assertEqual(pipe.next_recording(db, 101)[0], "short")
        self.assertEqual(pipe.next_recording(db, 1901)[3], 8160)
        db.execute("UPDATE jobs SET due=500 WHERE id='short'")
        self.assertEqual(pipe.next_recording(db, 101)[0], "stream")
        pipe.rotate(db, "stream", 1, 120)
        self.assertEqual(pipe.next_recording(db, 501)[0], "stream")

    def test_cache_limit(self):
        self.p.add(self.db, "https://youtu.be/12345678901")
        with (
            patch("metro_pipeline.used", return_value=40 * 10**9),
            patch("metro_pipeline.YoutubeDL") as yt,
        ):
            self.assertIn("места", self.p.download(self.db, bot)[1])
            yt.assert_not_called()

    def archive(self):
        f = self.p.ARCHIVE / "stream.mp4"
        f.write_bytes(b"archive")
        os.utime(f, (1, 1))
        with patch.object(bot, "search", return_value=[]):
            self.p.discover(self.db, bot)
        return f

    def fake_window(
        self, path, folder, settings, accept, offset, span, start, stop, last, pulse
    ):
        scenes = []
        for t in ([0, 20] if start == 0 else [241, 260, 280, 300, 330]):
            f = folder / f"{t}.mp4"
            f.write_bytes(b"scene")
            scenes.append((t, t + 15, [0.1] * 4, f))
        return scenes

    @staticmethod
    def merge(paths, target):
        target.write_bytes(b"mix")
        return 45

    @patch("metro_pipeline.media", return_value=370)
    @patch("metro_mix.window")
    def test_reopen_and_multiple(self, window, media):
        window.side_effect = self.fake_window
        f = self.archive()
        self.p.analyze(self.db, bot)
        self.assertFalse(bot.deliver(self.db, 42))
        with bot.connect() as resumed:
            self.p.analyze(resumed, bot)
        resumed.close()
        self.assertEqual(window.call_args.args[6], 240)
        self.assertTrue(f.exists())
        with patch.object(bot, "join", self.merge), patch.object(bot, "api") as api:
            self.assertTrue(bot.deliver(self.db, 42))
            self.assertFalse(bot.deliver(self.db, 42))
            with self.db:
                self.db.execute("UPDATE clips SET vote=1 WHERE sent")
            self.assertTrue(bot.deliver(self.db, 42))
            self.assertFalse(bot.deliver(self.db, 42))
            self.assertEqual(api.call_count, 2)
            self.assertEqual(
                len(
                    json.loads(api.call_args.kwargs["data"]["reply_markup"])[
                        "inline_keyboard"
                    ]
                ),
                3,
            )
        self.p.cleanup(self.db)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM pending").fetchone()[0], 0
        )
        self.assertEqual(
            [
                x[0]
                for x in self.db.execute(
                    "SELECT start FROM clips WHERE sent ORDER BY id"
                )
            ],
            [0, 20, 241, 260, 280, 300],
        )
        self.assertIn("Отправлено всего 2", self.p.stats(self.db))

    def test_hold_and_no_mixing(self):
        for k in ("a", "b"):
            for t in range(2):
                name = k + str(t)
                Path(name).touch()
                self.db.execute(
                    "INSERT INTO pending VALUES(?,?,?,15,'[]')", (k, name, t)
                )
        self.assertFalse(bot.deliver(self.db, 42))
        Path("a2").touch()
        self.db.execute("INSERT INTO pending VALUES('a','a2',2,15,'[]')")
        with (
            patch.object(bot, "join", self.merge),
            patch.object(bot, "api", side_effect=RuntimeError),
        ):
            with self.assertRaises(RuntimeError):
                bot.deliver(self.db, 42)
            self.assertFalse(bot.deliver(self.db, 42))
        self.assertIn("не подтверждена", self.p.stats(self.db))

    def test_segment_boundary(self):
        with (
            patch("metro_mix.subprocess.check_output", return_value=b"00"),
            patch(
                "metro_visual.scan",
                return_value=[
                    (1, 0, 15, []),
                    (1, 16, 31, []),
                    (1, 32, 47, []),
                    (1, 256, 271, []),
                ],
            ),
            patch("metro_mix.render", return_value=True),
        ):
            result = metro_mix.window(
                Path("a"),
                Path("."),
                None,
                lambda x: True,
                224,
                272,
                240,
                480,
                250,
                lambda: None,
            )
            self.assertEqual([x[0] for x in result], [256])

    def test_watchdog(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        bot.guard.stop(proc)
        self.assertIsNotNone(proc.poll())

    @unittest.skipUnless(os.getenv("METRO_RENDER_TEST") == "1", "FFmpeg integration")
    def test_real_offset(self):
        path = Path("sample.mp4")
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=blue:s=160x90:r=5:d=270",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=600:duration=270",
                "-preset",
                "ultrafast",
                str(path),
            ],
            check=True,
        )
        self.assertEqual(self.p.media(path), 270)
        self.assertEqual(
            metro_mix.window(
                path,
                Path("."),
                bot.profile(self.db),
                lambda x: True,
                224,
                46,
                240,
                270,
                -1,
                lambda: None,
            ),
            [],
        )

    def test_mobile_twitch(self):
        message = {
            "from": {"id": 42},
            "chat": {"id": 42, "type": "private"},
            "text": "https://m.twitch.tv/Player1/home\nPLAYER1\nPlayer2\nhttps://wrong.example/foo",
        }
        with patch.object(bot.guard, "send") as send:
            self.p.control(self.db, bot, {"message": message}, 41)
            send.assert_not_called()
            self.p.control(self.db, bot, {"message": message}, 42)
            self.assertIn(
                "добавлено 2, повторы 1, не распознано 1", send.call_args.args[2]
            )
        self.assertIn("добавлено 0", self.p.import_channels(self.db, message["text"]))
        self.db.execute("UPDATE feeds SET due=9999999999 WHERE platform!='Twitch'")
        with patch("metro_pipeline.YoutubeDL") as yt:
            yt.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [
                    {
                        "id": "v123",
                        "title": "Metro Royale",
                        "duration": 3600,
                        "url": "https://www.twitch.tv/videos/123",
                    }
                ]
            }
            self.p.discover(self.db, bot)
            self.assertEqual(
                self.db.execute("SELECT id FROM jobs").fetchall(), [("Twitch-123",)]
            )

    def test_archive_safety(self):
        h = self.p.history
        self.assertEqual(sum(map(len, h.INDEX.values())), 557)
        self.assertFalse(any(k.startswith("seg_") for k in h.INDEX))
        with patch.dict(os.environ, METRO_REPLAY="1"):
            h.schedule(self.db, 10000, 11 * 10**9)
            h.schedule(self.db, 20000, 11 * 10**9)
        rows = self.db.execute("SELECT id FROM replay").fetchall()
        self.assertEqual(len(rows), 1)
        key = rows[0][0]
        meta = dict(id=key, title="PUBG Mobile Metro Royale", duration=12000)
        self.assertTrue(h.valid(key, meta))
        for kw in [
            dict(title="Erangel Metro Royale"),
            dict(title="PUBG"),
            dict(id="other"),
            dict(duration=1),
        ]:
            self.assertFalse(h.valid(key, meta | kw))
        with patch("metro_pipeline.YoutubeDL") as yt:
            client = yt.return_value.__enter__.return_value
            client.extract_info.return_value = meta | dict(title="PUBG")
            self.p.download(self.db, bot)
            self.assertEqual(
                self.db.execute("SELECT state FROM jobs").fetchone()[0], "skipped"
            )

    def test_archive_learning_gate(self):
        h = self.p.history
        rows = [(str(i), v, [v * 0.3, 0.0, 0.0]) for i in range(5) for v in (1, -1)]
        self.assertFalse(h.direction(rows[:-2]).any())
        self.assertTrue(0 < h.direction(rows)[0] <= 0.12)
        self.assertFalse(
            h.direction(rows[:6] + [(k, -y, x) for k, y, x in rows[6:]]).any()
        )
        self.assertFalse(h.direction([(k, 1, x) for k, y, x in rows]).any())

    def test_archive_no_delivery(self):
        h = self.p.history
        key = "12345678901"
        with (
            patch.object(h, "INDEX", {key: [[4, 1], [12, -1]]}),
            patch("metro_mix.subprocess.check_output", return_value=b"00"),
            patch("metro_visual.scan") as scan,
            patch("metro_mix.render") as render,
        ):

            def sample(*args, **kwargs):
                for t in (0, 0, 8, 16):
                    kwargs["observe"](t, [0.2, 0.1, 0.3, 0.0])
                return [(1, 0, 15, [])]

            scan.side_effect = sample
            self.db.execute(
                "INSERT INTO jobs(id,platform,state,duration) VALUES(?,'YouTube','ready',400)",
                (key,),
            )
            self.db.execute(
                "INSERT INTO replay(id,stamp,verified) VALUES(?,0,1)", (key,)
            )
            self.p.analyze(self.db, bot)
            render.assert_not_called()
            self.assertEqual(
                self.db.execute("SELECT sec,vote FROM past ORDER BY sec").fetchall(),
                [(4, 1), (12, -1)],
            )
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM pending").fetchone()[0], 0
            )
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM clips").fetchone()[0], 0
            )

    def test_reject_one_recording(self):
        key = "a_b-cdefghi"
        for i in range(3):
            self.db.execute(
                "INSERT INTO clips(source,sent,vote,features) VALUES(?,1,-1,'[0,0,0,0]')",
                (f"metro-queue/{key}-{i}.mp4",),
            )
        self.db.execute("INSERT INTO deliveries VALUES(1)")
        self.p.load_batches(self.db)
        self.p.load_batches(self.db)
        self.assertTrue(self.p.rejected(self.db, key))
        for source in (key, key + "a"):
            for i in (4, 5, 6):
                f = self.p.QUEUE / f"{source}-{i}.mp4"
                f.touch()
                self.db.execute(
                    "INSERT INTO pending VALUES(?,?,?,15,'[0.4,0.4,0.4,0]')",
                    (source, str(f), i),
                )
        self.p.cleanup(self.db)
        self.assertEqual(
            self.db.execute("SELECT DISTINCT source FROM pending").fetchall(),
            [(key + "a",)],
        )
        with patch.object(bot, "join", self.merge), patch.object(bot, "api") as api:
            self.assertTrue(bot.deliver(self.db, 42))
            self.assertIn(key + "a?", api.call_args.kwargs["data"]["caption"])


class MlbbTests(unittest.TestCase):
    def test_lead_in_keeps_end(self):
        import mlbb_mode as m
        with patch.object(m,'banners',return_value=[(50,5)]), patch.object(m,'render',return_value=True):
            for previous,expected in [(-1,29),(30,31),(32,33)]:
                scene,=m.window(None,Path('.'),(None,3,6),None,0,100,0,100,previous,lambda:None)
                self.assertEqual(scene[:2],(expected,56))
        with patch.object(m,'banners',return_value=[(11,3)]), patch.object(m,'render',return_value=True):
            scene,=m.window(None,Path('.'),(None,1,3),None,0,100,0,100,-1,lambda:None)
            self.assertEqual(scene[:2],(0,14))

    def test_pool_and_streaks(self):
        import mlbb_mode as m

        for title in (
            "MLBB Franco gameplay",
            "MLBB Johnson Savage",
            "MLBB Angela",
            "MLBB tank Argus",
            "MLBB Argus Miya",
            "MLBB Fanny vs Johnson",
        ):
            self.assertIsNone(m.hero(title))
        for name in m.POOL:
            self.assertEqual(m.hero(name + " Savage Mobile Legends"), name)
        self.assertFalse(m.eligible(dict(title="Fanny MLBB", duration=60)))
        for text in (
            "Enemy Triple kill",
            "Legendary",
            "Enemy Savage",
            "Ultra Kill",
            "Вражеский маньяк",
        ):
            self.assertEqual(m.streak(text), 0)
        self.assertEqual(m.streak("Double Kill"), 2 if m.ready.ACTIVE else 0)
        self.assertEqual(list(m.fights([(12, 2)])), [])
        self.assertEqual(
            list(m.fights([(12, 3), (15, 4), (18, 5), (48, 3)])), [(18, 5), (48, 3)]
        )

    def test_channel_exclusion(self):
        import mlbb_mode as m
        for data in [dict(uploader_id="@GameplayProPlayer"),
                     dict(uploader_url="https://youtube.com/@gameplayproplayer?si=123"),
                     dict(channel="Gameplay Pro Player")]:
            self.assertTrue(m.blocked(data))
            self.assertFalse(m.verify_date(None,"a",dict(data,id="a",upload_date="20260101")))
        self.assertFalse(m.blocked(dict(uploader_id="@gameplayproplayer2")))

    def test_ml_dates(self):
        import mlbb_mode as m

        for day in [None, "20251231", "20260229", "2026", "invalid"]:
            self.assertFalse(m.recent({"upload_date": day}))
        for day in ["20260101", "20271231", "20280229"]:
            self.assertTrue(m.recent({"upload_date": day}))
        with (
            patch.object(bot.pipeline, "MLBB", True),
            patch.object(bot, "DB", ":memory:"),
        ):
            d = bot.connect()
            self.addCleanup(d.close)
            d.execute(
                "INSERT INTO jobs(id,state,platform,url) VALUES('a','ready','YouTube','url')"
            )
            self.assertIsNone(bot.pipeline.next_recording(d, 10))
            with patch.object(m, "YoutubeDL") as yt:
                yt.return_value.__enter__.return_value.extract_info.return_value = dict(
                    id="a", upload_date="20260101", uploader_id="@other"
                )
                self.assertTrue(m.recheck(d, None, 10))
            if m.ready.ACTIVE:
                self.assertIsNone(bot.pipeline.next_recording(d, 11))
                d.execute("INSERT INTO ml_heroes VALUES(?,?)", ("a", "Ling"))
            self.assertEqual(bot.pipeline.next_recording(d, 11)[0], "a")

    def test_ml_delivery(self):
        with (
            patch.object(bot.pipeline, "MLBB", True),
            patch.object(bot, "DB", ":memory:"),
            patch.object(bot, "api") as api,
            patch.object(bot.shutil,"copyfile"),
            patch.object(bot.shutil,"disk_usage",return_value=type("Disk",(),{"free":10**11})()),
            patch.object(bot, "join", return_value=14),
            patch.object(bot, "make_preview") as preview,
            patch.object(Path, "open", create=True),
            patch.object(Path, "is_file", return_value=True),
            patch.object(Path, "unlink"),
        ):
            d = bot.connect()
            self.addCleanup(d.close)
            for i in [1, 2, 3]:
                key = str(i)
                d.execute(
                    "INSERT INTO jobs(id,state,platform) VALUES(?,'done','YouTube')",
                    (key,),
                )
                d.execute("INSERT INTO ml_heroes VALUES(?,'Ling')", (key,))
                for j in range(i):
                    d.execute(
                        "INSERT INTO pending VALUES(?,?,0,14,'[0,0,0,0]')",
                        (key, f"{i}-{j}.mp4"),
                    )
                api.return_value={"message_id":i}
                self.assertFalse(bot.deliver(d, 123))
                d.execute("INSERT INTO ml_dates VALUES(?,'20260101')", (key,))
                self.assertTrue(bot.deliver(d, 123))
                data = api.call_args.kwargs["data"]
                self.assertEqual(preview.call_count,i)
                self.assertIn("1080p",data["caption"])
                self.assertIn("Ling", data["caption"])
                self.assertEqual(json.loads(data["reply_markup"])["inline_keyboard"][-1][0]["text"], "📥 Скачать файл")
                self.assertEqual(
                    len(json.loads(data["reply_markup"])["inline_keyboard"]), i+2
                )
            self.assertEqual(
                d.execute("SELECT count(*) FROM clips WHERE sent").fetchone()[0], 6
            )

    @unittest.skipUnless(os.getenv("METRO_RENDER_TEST") == "1", "Real OCR and FFmpeg")
    def test_ml_video(self):
        import mlbb_mode as m
        import cv2
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ml.mp4"
            writer = cv2.VideoWriter(
                str(src), cv2.VideoWriter_fourcc(*"mp4v"), 4, (960, 540)
            )
            for i in range(80):
                f = np.zeros((540, 960, 3), np.uint8)
                if 48 <= i < 56:
                    f[45:140, 280:680] = (120, 50, 5)
                    cv2.putText(
                        f, "TRIPLE KILL", (350, 110), 0, 1.3, (255, 255, 255), 3
                    )
                writer.write(f)
            writer.release()
            self.assertEqual(
                [x[1] for x in m.fights(m.banners(src, 0, 20, lambda: None))], [3]
            )
