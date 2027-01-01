import json
import os, sys, sqlite3, tempfile, unittest, subprocess
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import numpy as np
import cv2
import mlbb_counter as c
import mlbb_mode as m
import mlbb_ready as r
import pubg_auto as bot


class Counter(unittest.TestCase):
    def series(self, layout="live"):
        return [
            (i / 2, {layout: (4 + (i >= 6) + (i >= 11) + (i >= 16), 2, 3)}, False)
            for i in range(22)
        ]

    def test_both(self):
        for layout in c.REGIONS:
            e = c.verify(self.series(layout), 8, 3)
            self.assertEqual(
                (e.state, e.layout, e.times), ("ready", layout, (3, 5.5, 8))
            )

    def test_no_kills(self):
        seq = [(t, {"live": (3, 2, k["live"][0])}, False) for t, k, _ in self.series()]
        self.assertEqual(c.verify(seq, 8, 3).state, "reject")

    def test_edits(self):
        for replacement in [
            ({}, True),
            ({"replay": (6, 2, 3)}, False),
            ({"live": (42, 1, 1)}, False),
            ({"live": (6, 3, 3)}, False),
        ]:
            seq = self.series()
            seq[13] = (6.5, *replacement)
            self.assertEqual(c.verify(seq, 8, 3).state, "review")
        self.assertEqual(c.verify([], 8, 3).state, "review")
        self.assertEqual(c.verify(self.series(), 8, 5).state, "review")

    def test_real_ocr(self):
        for layout, (x, y, _, _) in c.REGIONS.items():
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "source.mp4"
                vid = cv2.VideoWriter(
                    str(path), cv2.VideoWriter_fourcc(*"mp4v"), 2, (1280, 720)
                )
                for i in range(36):
                    frame = np.zeros((720, 1280, 3), np.uint8)
                    k = 5 + (i >= 14) + (i >= 20) + (i >= 26)
                    cv2.putText(
                        frame,
                        f"{k} / 2 / 4",
                        (int(1280 * x) + 32, int(720 * y) + 35),
                        2,
                        0.9,
                        (255, 255, 255),
                        2,
                        cv2.LINE_AA,
                    )
                    cv2.putText(
                        frame, f"{i} - 10", (570, 34), 2, 0.8, (255, 255, 255), 2
                    )
                    vid.write(frame)
                vid.release()
                e, *_ = c.inspect(path, 13, 3, lambda: None)
                self.assertEqual((e.state, e.layout), ("ready", layout), str(e))

    def test_icon_triples(self):
        images = []
        for n in (5, 10, 11, 15):
            img = np.zeros((51, 326, 3), np.uint8)
            for x, anchor, digit in zip((22, 78, 129), c.ANCHORS[0], (n, 2, 4)):
                img[15:33, x : x + 16] = anchor[:, :, None] * 240
                cv2.putText(
                    img,
                    str(digit),
                    (x + 18, 31),
                    0,
                    0.65,
                    (255, 255, 255),
                    1,
                    cv2.LINE_AA,
                )
            images.append(img)
        self.assertEqual(
            list(c.read_sheet(images)), [(n, 2, 4) for n in (5, 10, 11, 15)]
        )

    def test_assist_by_banner_and_mismatched_progression(self):
        for mode in c.REGIONS:
            seq = self.series(mode)
            self.assertEqual(c.confirm(seq, 8, 3, [(5.5, 2), (8, 3)]).state, "ready")
            self.assertEqual(c.confirm(seq, 8, 3, [(3, 2), (8, 3)]).state, "review")
            seq = [
                (t, {mode: (d[mode][0], 2, 3 + int(t >= 8))}, cut) for t, d, cut in seq
            ]
            self.assertEqual(c.confirm(seq, 8, 3).state, "review")
            seq = [
                (t, {mode: (min(6, d[mode][0]), 2, 3 + int(t >= 8))}, cut)
                for t, d, cut in seq
            ]
            self.assertEqual(c.confirm(seq, 8, 3).state, "reject")

    def test_timing(self):
        self.assertEqual(c.verify(self.series(), 11, 3).state, "review")

    def test_score(self):
        self.assertGreater(
            r.score(5, [0, 1, 2, 3, 4], [20] * 10, 1440, 1)[0],
            r.score(2, [1, 7], [1] * 10, 720, 0.8)[0],
        )

    def test_hash(self):
        self.assertTrue(r.similar("fff0", "fff1"))
        self.assertFalse(r.similar("ffff", "0000"))

    def test_pool(self):
        self.assertEqual(len(m.POOL), 95)
        for h in ["Zilong", "Lesley", "Miya", "Hanabi", "Ling Miya", "Hanabi Lancelot"]:
            self.assertIsNone(m.hero(h + " MLBB"))
        with patch.object(r, "ACTIVE", True):
            self.assertEqual(m.streak("Double Kill"), 2)
            self.assertEqual(m.streak("Enemy Double Kill"), 0)


class Queue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        for obj, key, value in [
            (bot.pipeline, "MLBB", True),
            (r, "ACTIVE", True),
            (bot, "DB", str(home / "test.db")),
            (bot, "OUT", home / "out"),
            (r, "ROOT", home),
            (bot, "api", Mock(return_value={"message_id": 123})),
            (r, "room", lambda: True),
        ]:
            p = patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.db = bot.connect()
        self.addCleanup(self.db.close)

    def put(self, uid, hero="Ling", state="ready", score=74):
        for p in r.files(uid):
            p.write_bytes(b"mp4")
        with self.db:
            self.db.execute(
                "insert into ml_selection(uid,source,hero,start,end,tier,state,score,reason) values(?,?,?,2,16,3,?,?,'test')",
                (uid, uid, hero, state, score),
            )
            self.db.execute("insert into ml_dates values(?,'20260101')", (uid,))
            self.db.execute("insert into ml_heroes values(?,?)", (uid, hero))

            if state == "ready":
                samples = Counter().series()
                proof = dict(
                    version=r.KDA_VERSION,
                    state="ready",
                    uid=uid,
                    layout="live",
                    bounds=[2, 16],
                    banners=[[8, 3]],
                    changes=[3, 5.5, 8],
                    ts=[t for t, _, _ in samples],
                    cuts=[False] * len(samples),
                    kda=[v for _, v, _ in samples],
                )
                self.db.execute(
                    "insert into ml_evidence values(?,8,3,?)", (uid, json.dumps(proof))
                )
                self.db.execute(
                    "update ml_selection set version=? where uid=?",
                    (r.KDA_VERSION, uid),
                )

    def test_reserve(self):
        for i in range(30):
            self.put(str(i))
        db = bot.connect()
        try:
            self.assertEqual(r.count(db), 30)
            self.assertEqual(
                r.check_target(db, r.dt.datetime(2026, 1, 1, 8, tzinfo=r.MSK)), 40
            )
            self.assertEqual(
                r.check_target(db, r.dt.datetime(2026, 1, 1, 9, tzinfo=r.MSK)), 30
            )
            with (
                patch.object(r.mix, "make_preview", side_effect=AssertionError),
                patch.object(r.mix, "render", side_effect=AssertionError),
            ):
                self.assertTrue(r.deliver(db, bot, 123))
            self.assertEqual(r.count(db), 29)
            self.assertEqual(r.count(db, "sent"), 1)
        finally:
            db.close()

    def test_diversity(self):
        self.put("a")
        self.put("b")
        self.put("c", "Nolan", score=53)
        self.assertTrue(r.deliver(self.db, bot, 123))
        self.assertEqual(r.choose(self.db)[2], "Nolan")

    def test_uncertain(self):
        self.put("a")
        bot.api.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            r.deliver(self.db, bot, 123)
        self.assertFalse(r.deliver(self.db, bot, 123))
        self.assertEqual(r.count(self.db, "sending"), 1)

    def test_missing(self):
        self.put("a")
        r.files("a")[0].unlink()
        r.cleanup(self.db)
        self.assertFalse(r.choose(self.db))

    def test_review(self):
        self.put("a", state="review")
        self.assertFalse(r.choose(self.db))
        r.decide(self.db, "kda:yes:a")
        self.assertEqual(r.count(self.db, "review"), 1)
        self.assertTrue(r.send_review(self.db, bot.api, 123))
        r.decide(self.db, "kda:yes:a", 123)
        r.decide(self.db, "kda:no:a", 123)
        self.assertTrue(r.deliver(self.db, bot, 123))
        self.assertEqual(bot.api.call_args.args[0], "editMessageCaption")

    def test_prepare_retry_duplicate_and_legacy_history(self):
        src = "source"
        self.db.execute("insert into ml_heroes values(?,?)", (src, "Ling"))
        self.db.commit()
        img = np.arange(48 * 27, dtype=np.uint8).reshape((27, 48))
        stub = (
            c.Evidence("ready", "KDA", "live", (11, 13, 16), 1),
            list(range(20)),
            [24] * 20,
            [img] * 20,
            [
                {"live": (4 + int(i >= 11) + int(i >= 13) + int(i >= 16), 2, 3)}
                for i in range(20)
            ],
        )

        def render(path, full, *a, **kw):
            full.write_bytes(b"mp4")
            return True

        def preview(path, dest):
            dest.write_bytes(b"preview")

        with (
            patch.object(
                r.mix,
                "probe",
                return_value={
                    "format": {"duration": 14},
                    "streams": [dict(codec_type="video", height=1080)],
                },
            ),
            patch.object(
                r,
                "inspect",
                side_effect=[stub, (stub[0], [t + 50 for t in stub[1]], *stub[2:])],
            ),
            patch.object(r, "frames_present", return_value=True),
            patch.object(r.mix, "render", side_effect=render) as renderer,
            patch.object(r.mix, "make_preview", side_effect=preview),
        ):

            def run():
                return r.prepare(
                    self.db,
                    src,
                    "mock",
                    0,
                    120,
                    0,
                    120,
                    -1,
                    lambda: None,
                    lambda *a: [(16, 3), (66, 3)],
                    m.fights,
                )

            self.assertEqual(run()[0], 1)
            self.assertEqual(run()[0], 0)
            self.assertEqual(renderer.call_count, 1)
            self.assertEqual(r.count(self.db), 1)
            self.assertEqual(
                self.db.execute("select count(*) from ml_evidence").fetchone()[0], 2
            )

    def test_expanded_pool(self):
        for h in m.POOL:
            self.assertFalse({"Tank", "Support"}.intersection(r.CFG["heroes"][h]))
            self.assertEqual(m.hero(h + " MLBB Mythical Immortal"), h)
        for h in ("Mathilda", "Alice", "Estes", "Chip", "Masha", "Hilda", "Zilong"):
            self.assertIsNone(m.hero(h + " Ling MLBB"))
        for h in ("Claude", "Yu Zhong", "Xavier", "Chou", "Fanny"):
            self.assertIn(h, m.POOL)
        with (
            patch.object(m, "YoutubeDL") as yt,
            patch.object(m, "pick_hero", return_value="Claude"),
        ):
            yt.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [
                    dict(title=h + " MLBB Savage", id=str(i) * 11, duration=700)
                    for i, h in enumerate(("Claude", "Mathilda", "Zilong"))
                ]
            }
            m.discover(self.db, bot)
            self.assertEqual(
                self.db.execute("select name from ml_heroes").fetchall(), [("Claude",)]
            )
            yt.return_value.__enter__.return_value.extract_info.side_effect = (
                RuntimeError("HTTP Error 403")
            )
            self.assertIn("403", m.discover(self.db, bot)[1])
            self.assertEqual(m.discover(self.db, bot)[0], 90)

    def test_title_order(self):
        for title, points in [
            ("Mythical Immortal MANIAC", 6),
            ("Мифический бессмертный Беспощадный", 6),
            ("Mythic Immortal", 4),
            ("51 звезда", 3),
            ("50 stars", 0),
            ("99⭐ savage", 5),
            ("1080p 60fps", 0),
            ("Беспощадный", 2),
        ]:
            self.assertEqual(m.title_score(title), points)
        for key, title in [
            ("one", "gameplay"),
            ("two", "Maniac"),
            ("three", "Mythic Immortal Savage"),
        ]:
            self.db.execute("insert into ml_heroes values(?, 'Ling')", (key,))
            self.db.execute(
                "insert into jobs(id,platform,url,state) values(?,'YouTube',?,'ready')",
                (key, key),
            )
            self.db.execute("insert into ml_dates values(?,'20260101')", (key,))
            m.remember_title(self.db, key, title)
        self.assertEqual(bot.pipeline.next_recording(self.db, 100)[0], "three")
        self.db.execute("update jobs set priority=1 where id='one'")
        self.assertEqual(bot.pipeline.next_recording(self.db, 100)[0], "one")

    def test_rotation(self):
        for i in range(90):
            self.assertIn(m.pick_hero(self.db, i), m.POOL)
        for h in ["Zilong", "Lesley", "Miya", "Hanabi", "Ling"]:
            self.db.execute("insert into ml_heroes values(?,?)", (h, h))
            self.db.execute(
                "insert into jobs(id,platform,url,state) values(?,'YouTube',?,'ready')",
                (h, h),
            )
            self.db.execute("insert into ml_dates values(?,'20260101')", (h,))
        with patch.object(bot.pipeline, "mlbb_mode", m, create=True):
            self.assertEqual(bot.pipeline.next_recording(self.db, 100)[0], "Ling")

    def test_speed_review(self):
        import mlbb_agent
        for i in range(12):
            self.put(str(i), state="review")
            self.db.execute("insert into ml_shown values(?,?,?)",(str(i),1,i+1))
        self.put("fresh", state="review")
        self.db.execute("insert into video_requests values(1,22)")
        self.db.commit()
        self.assertEqual(r.unseen(self.db),1)
        self.assertEqual(r.awaiting(self.db),12)
        self.assertEqual(r.CFG["review_limit"],40)
        self.assertEqual(mlbb_agent.period(self.db,r.dt.datetime(2026,1,1,12,2,tzinfo=r.MSK)),"video")
        with patch.object(r.shutil, "disk_usage", return_value=Mock(free=2_000_000_000)):
            self.assertFalse(r.deliver(self.db, bot, 123))
            bot.api.assert_not_called()
            self.assertTrue(r.send_review(self.db, bot.api, 123))
        self.assertEqual(r.unseen(self.db),0)
        self.assertEqual(r.awaiting(self.db),13)
        self.assertIn("Telegram",r.speed_stats(self.db))
        self.assertFalse(r.deliver(self.db,bot,123))

    def test_speed_limit(self):
        for i in range(55):
            r.measured(self.db,"test",r.time.monotonic()-1)
        self.assertIn("(50)",r.speed_stats(self.db))

    def test_scarcity(self):
        self.put("a", "Ling")
        with patch.object(r.shutil, "disk_usage", return_value=Mock(free=500_000_000)):
            self.assertFalse(r.deliver(self.db, bot, 123))
        self.assertEqual(r.count(self.db), 1)

    def test_requested_delivery(self):
        self.put("a")
        with (
            patch.dict(os.environ, OWNER_ID="123", VIDEO_DELIVERY_PAUSED="0"),
            patch.object(bot.pipeline, "mlbb_mode", m, create=True),
        ):
            bot.more_videos(self.db, 123)
            with patch.object(r.mix, "make_preview", side_effect=AssertionError):
                self.assertEqual(bot.pipeline.send_next(self.db, bot)[0], 1)
        self.assertEqual(r.count(self.db, "sent"), 1)

    @unittest.skipUnless(os.getenv("METRO_RENDER_TEST"), "FFmpeg integration")
    def test_from_banner_to_rendered_reserve(self):
        src = r.ROOT / "source.mp4"
        vid = cv2.VideoWriter(
            str(src), cv2.VideoWriter_fourcc(*"mp4v"), 10, (1280, 720)
        )
        for i in range(195):
            frame = np.full((720, 1280, 3), 20 + 24 * ((i // 5) % 2), np.uint8)
            k = 5 + (i >= 70) + (i >= 100) + (i >= 130)
            cv2.putText(
                frame,
                f"{k} / 2 / 4",
                (954, 35),
                2,
                0.9,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )
            vid.write(frame)
        vid.release()
        path = r.ROOT / "sound.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(src),
                "-f",
                "lavfi",
                "-i",
                "anullsrc",
                "-shortest",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                str(path),
            ],
            check=True,
            timeout=30,
        )
        self.db.execute("insert into ml_heroes values('vod','Ling')")
        self.db.execute("insert into ml_dates values('vod','20260101')")
        self.db.commit()
        self.assertEqual(
            r.prepare(
                self.db,
                "vod",
                path,
                0,
                19.5,
                0,
                19.5,
                -1,
                lambda: None,
                lambda *a: [(13, 3)],
                m.fights,
            )[0],
            1,
        )
        uid = r.choose(self.db)[0]
        self.assertTrue(all(f.stat().st_size > 1000 for f in r.files(uid)))
        self.put("cut1", state="review")
        self.db.execute("insert into ml_shown values('cut1',1,99)")
        self.db.commit()
        r.decide(self.db, "kda:cut:cut1", 99)
        with patch.object(r, "recut_source", return_value=path):
            r.recut(self.db, bot, 123)
        self.assertEqual(bot.api.call_args.args[0], "editMessageMedia")
        self.assertEqual(
            self.db.execute(
                "select start,end,state from ml_selection where uid='cut1'"
            ).fetchone(),
            (0, 19.5, "review"),
        )
        self.assertTrue(r.deliver(self.db, bot, 123))

    @unittest.skipUnless(os.getenv("METRO_RENDER_TEST"), "FFmpeg integration")
    def test_complete_savage(self):
        src = r.ROOT / "source.mp4"
        vid = cv2.VideoWriter(
            str(src), cv2.VideoWriter_fourcc(*"mp4v"), 10, (1280, 720)
        )
        for i in range(455):
            frame = np.full((720, 1280, 3), 20 + 24 * ((i // 5) % 2), np.uint8)
            k = 3 + sum(i >= v for v in [70, 150, 230, 310, 390])
            cv2.putText(
                frame,
                f"{k} / 2 / 4",
                (954, 35),
                2,
                0.9,
                (255, 255, 255),
                2,
                cv2.LINE_AA,
            )
            vid.write(frame)
        vid.release()
        path = r.ROOT / "sound.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(src),
                "-f",
                "lavfi",
                "-i",
                "anullsrc",
                "-shortest",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                str(path),
            ],
            check=True,
            timeout=30,
        )
        self.db.execute("insert into ml_heroes values('vod','Ling')")
        self.db.execute("insert into ml_dates values('vod','20260101')")
        self.db.commit()
        self.assertEqual(
            r.prepare(
                self.db,
                "vod",
                path,
                0,
                45.5,
                0,
                45.5,
                -1,
                lambda: None,
                lambda *a: [(15, 2), (23, 3), (31, 4), (39, 5)],
                m.fights,
            )[0],
            1,
        )
        uid = r.choose(self.db)[0]
        self.assertTrue(all(f.stat().st_size > 1000 for f in r.files(uid)))
        start, end = self.db.execute("SELECT start,end FROM ml_selection").fetchone()
        self.assertLessEqual(start, 3.5)
        self.assertGreaterEqual(end, 44)
        self.assertTrue(r.deliver(self.db, bot, 123))

    def test_blind_report(self):
        import mlbb_shadow

        rows = [
            dict(path="local", event="13", layout="live", personal=p, tier=3)
            for p in (1, 0)
        ]
        with patch.object(
            c,
            "inspect",
            return_value=(c.Evidence("review", "unknown"), [], [], [], [{}]),
        ):
            report = mlbb_shadow.evaluate(rows)["live"]
        self.assertEqual(report["banner_only_false"], 1)
        self.assertEqual(report["review"], 2)
        self.assertEqual(report["accepted_true"], 0)

    def test_schedule(self):
        import mlbb_agent as agent

        def at(h, minute):
            return agent.period(
                self.db, r.dt.datetime(2026, 1, 1, h, minute, tzinfo=r.MSK)
            )

        self.assertEqual(at(8, 59), "video")
        self.assertEqual(at(9, 0), "editor")
        self.assertEqual(at(9, 15), "video")
        self.db.execute("insert into video_requests values(1,10)")
        self.assertEqual(at(11, 0), "video")
        for i in range(30):
            self.put(str(i))
        self.assertEqual(at(17, 55), "editor")
        self.assertEqual(at(0, 0), "video")

    def test_strict_pool_and_tier(self):
        self.assertEqual(list(m.fights([(10, 2), (30, 2), (34, 3)])), [(34, 3)])
        self.put("a", "Lesley", "review")
        self.put("b", "Ling", "review")
        self.put("c", "Ling", "ready")
        self.db.execute("update ml_selection set tier=2 where uid in ('b','c')")
        self.db.commit()
        self.assertIsNone(r.choose(self.db))
        self.assertFalse(r.send_review(self.db, bot.api, 123, batch=True))
        self.assertEqual(r.decide(self.db, "kda:2:b"), "Недоступно")
        r.init(self.db)
        self.assertEqual(r.count(self.db, "filtered"), 3)

    def test_bots_review(self):
        self.put("a", state="review")
        self.db.execute("insert into ml_shown values('a',1,99)")
        self.db.commit()
        self.assertIn(r.bots_row("a"), r.review_markup("a")["inline_keyboard"])
        for mid in (98, 99, 99):
            r.decide(self.db, "kda:bots:a", mid)
            self.assertEqual(r.count(self.db, "rejected"), int(mid == 99))
        self.assertEqual(
            self.db.execute("select source,hero from ml_bot_flags").fetchall(),
            [("a", "Ling")],
        )

    def test_bots_delivered(self):
        self.put("a")
        self.db.execute("insert into video_requests values(1,1)")
        self.db.commit()
        self.assertTrue(r.deliver(self.db, bot, 123))
        self.db.execute("update reels set state='queued',slot=1")
        self.db.commit()
        r.decide(self.db, "kda:bots:a", 123)
        self.assertEqual(
            self.db.execute("select state from reels").fetchone()[0], "queued"
        )
        self.db.execute("update reels set state='liked',slot=null")
        self.db.commit()
        r.decide(self.db, "kda:bots:a", 123)
        self.assertEqual(
            self.db.execute("select state from reels").fetchone()[0], "skip"
        )
        self.assertEqual(
            self.db.execute("select count(*) from ml_bot_flags").fetchone()[0], 1
        )

    def test_correct(self):
        self.put("a", "Ling", "review")
        self.db.execute("insert into ml_shown values('a',1,99)")
        self.db.commit()
        self.assertIn("Уже", r.decide(self.db, "kda:4:a", 98))
        r.decide(self.db, "kda:4:a", 99)
        r.decide(self.db, "kda:5:a", 99)
        self.assertEqual(
            self.db.execute(
                "select old_tier,new_tier,new_score from ml_corrections"
            ).fetchone(),
            (3, 4, 83),
        )
        self.assertTrue(r.deliver(self.db, bot, 123))
        self.assertIn("Maniac", bot.api.call_args.kwargs["json"]["caption"])

    def test_recut_failure(self):
        self.put("a", state="review")
        self.db.execute("insert into ml_shown values('a',1,99)")
        self.db.commit()
        r.decide(self.db, "kda:cut:a", 99)
        self.assertEqual(r.count(self.db, "recut"), 1)
        self.assertTrue(r.recut(self.db, bot, 123))
        self.assertEqual(r.count(self.db, "review"), 1)
        self.assertEqual(r.files("a")[0].read_bytes(), b"mp4")

    def test_only_confirmed_fill_ten(self):
        self.put("confirmed")
        for i in range(12):
            self.put(str(i), "Ling" if i % 2 else "Lancelot", "review")
        self.db.execute("insert into video_requests values(1,10)")
        self.db.commit()
        bot.api.side_effect = [{"message_id": i} for i in range(1, 14)]
        self.assertTrue(r.deliver(self.db, bot, 123))
        self.assertFalse(r.deliver(self.db, bot, 123))
        self.assertFalse(r.send_review(self.db, bot.api, 123, batch=True))
        self.assertEqual(r.remaining(self.db), 9)
        self.assertEqual(bot.api.call_count, 1)
        self.assertEqual(r.unseen(self.db), 12)
        for i in range(9):
            self.put("verified" + str(i))
            self.assertTrue(r.deliver(self.db, bot, 123))
        self.assertFalse(r.deliver(self.db, bot, 123))
        self.assertEqual(r.remaining(self.db), 0)
        self.assertEqual(r.offered(self.db), 10)
        self.assertEqual(r.unseen(self.db), 12)
        self.assertEqual(bot.api.call_count, 10)

    def test_old_queue_and_missing_proof(self):
        self.put("legacy")
        self.put("missing")
        self.put("bad")
        self.put("good")
        self.db.execute("update ml_selection set version='kda-v2' where uid='legacy'")
        self.db.execute("delete from ml_evidence where source='missing'")
        self.db.execute("update ml_evidence set details='{' where source='bad'")
        self.db.commit()
        r.init(self.db)
        self.assertEqual(r.count(self.db), 1)
        self.assertEqual(r.count(self.db, "review"), 3)
        self.assertEqual(r.choose(self.db)[0], "good")
        self.assertTrue(all(f.exists() for f in r.files("legacy")))

    def test_last_gate_rechecks_personal_increments(self):
        for uid in ("assists", "wrong_tier", "cut", "missing", "wrong_bounds"):
            self.put(uid)
            proof = json.loads(
                self.db.execute(
                    "select details from ml_evidence where source=?", (uid,)
                ).fetchone()[0]
            )
            if uid == "assists":
                for item in proof["kda"]:
                    item["live"] = [4, 2, item["live"][0]]
            elif uid == "wrong_tier":
                self.db.execute("update ml_selection set tier=4 where uid=?", (uid,))
            elif uid == "cut":
                proof["cuts"][13] = True
            elif uid == "wrong_bounds":
                self.db.execute("update ml_selection set start=6 where uid=?", (uid,))
            else:
                del proof["kda"]
            self.db.execute(
                "update ml_evidence set details=? where source=?",
                (json.dumps(proof), uid),
            )
            self.db.commit()
            self.assertFalse(r.deliver(self.db, bot, 123))
            bot.api.assert_not_called()
        self.assertEqual(r.count(self.db, "review"), 5)
