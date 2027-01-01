import os, unittest, tempfile, time, json
from pathlib import Path
from unittest.mock import patch, Mock
from contextlib import closing
import mlbb_guides as g


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.api = Mock(return_value={"message_id": 71})
        self.db = g.connect()
        self.addCleanup(self.db.close)
        g.cache.GUIDES.mkdir(parents=True)
        self.db.execute("update feeds set due=9999999999")

    def add(self, key="abcdefghijk", status="new", title="Ling guide", media=True):
        self.db.execute(
            "insert into clips(id,author,title,due,status,priority) values(?,?,?,0,?,1)",
            (key, g.CHANNELS[0], title, status),
        )
        if media:
            p = g.cache.GUIDES / (key + ".media")
            p.touch()
            p.with_suffix(".json").write_text(
                json.dumps(
                    dict(saved=time.time(), duration=600, timestamp=time.time() - 60)
                )
            )
        return key

    def test_schedule(self):
        import mlbb_agent as a

        with patch.object(a.ready, "count", return_value=0), patch.object(
            a.ready, "remaining", return_value=10
        ):
            slots = [
                a.period(None, g.dt.datetime(2027, 1, 1, 13, m)) for m in range(60)
            ]
            self.assertGreaterEqual(slots.count("editor"), 5)
            self.assertGreaterEqual(slots.count("video"), 45)
            self.assertEqual(a.period(None, g.dt.datetime(2027, 1, 1, 2, 35)), "video")

    def test_caption_windows_survive_restart_and_do_not_advance_whisper(self):
        key = self.add()
        script = "Если враги ушли на другую линию, забирай синий бафф вместе с командой, пока лесник далеко."
        line = "You can invade their blue buff with your team once the enemy jungler has gone to the other lane."
        with patch.object(
            g.subprocess,
            "check_output",
            return_value=json.dumps(["captions", 1, [[20, line]]]),
        ):
            g.read_source(self.db, key, self.api)
        with closing(g.connect()) as db:
            self.assertEqual(list(g.windows(db, key)), [(20, line)])
            self.assertEqual(
                db.execute("select count(*) from guide_minutes").fetchone()[0], 0
            )
            with patch.object(g, "hud", return_value=(6, 4)), patch.object(
                g, "translate_play", return_value=script
            ), patch.object(g, "show_source") as preview, patch.object(
                g, "read_source", side_effect=AssertionError
            ):
                self.assertTrue(g.tick(self.api, 1))
                preview.assert_called_once_with(self.api, 1, key, 20)
                self.assertIn("?t=20", self.api.call_args.kwargs["json"]["text"])
            self.assertTrue(
                db.execute("select msg=71 and status='review' from clips").fetchone()[0]
            )
            self.assertFalse(list(g.cached_candidates(db)))

    def test_rotation(self):
        a = self.add()
        b = self.add("bbcdefghijk", media=False)
        self.db.executemany(
            "insert into guide_minutes values(?,?,'hi',.95,'[]')",
            [(a, i * 60) for i in range(9)],
        )
        with patch.object(g.cache, "budget", return_value=10**9):
            self.assertEqual(next(g.candidates(self.db, time.time()))[0], b)
        with patch.object(g.cache, "budget", return_value=0):
            self.assertEqual(next(g.candidates(self.db, time.time()))[0], a)

    def test_manual_cold_cache(self):
        key = self.add(media=False)
        with patch.object(g.cache, "budget", return_value=10**9):
            self.assertIn("принят", g.request_now(self.db))

            def extract(args, **kw):
                self.assertEqual(args[2], key)
                (g.cache.GUIDES / (key + ".media")).touch()
                return json.dumps(
                    [
                        "captions",
                        1,
                        [
                            [
                                50,
                                "You should wait for the enemy jungler to show on the other lane before you take the buff.",
                            ]
                        ],
                    ]
                )

            with patch.object(
                g.subprocess, "check_output", side_effect=extract
            ), patch.object(g, "hud", return_value=(5, 4)), patch.object(
                g,
                "translate_play",
                return_value="Перед тем как идти за баффом, дождись появления вражеского лесника на другой линии.",
            ), patch.object(
                g, "show_source"
            ):
                self.assertTrue(g.manual_step(self.api, 1))
            self.assertFalse(g.manual_pending())
            self.assertIn("?t=50", self.api.call_args.kwargs["json"]["text"])

    def test_unrelated_or_uncertain_audio(self):
        k = self.add()
        self.db.execute(
            "insert into guide_minutes values(?,60,'hi',.63,?)",
            (
                k,
                json.dumps(
                    [
                        [
                            62,
                            "You should always check your map and watch where the enemy jungler is before the team fight.",
                        ]
                    ]
                ),
            ),
        )
        self.assertFalse(list(g.windows(self.db, k)))
        self.db.execute(
            "update guide_minutes set lang='ru',prob=.94,lines=?",
            (
                json.dumps(
                    [
                        [
                            61,
                            "Если видишь вражеского лесника на другой линии, зайди в его лес и забери синий бафф вместе с командой.",
                        ]
                    ]
                ),
            ),
        )
        self.assertTrue(list(g.windows(self.db, k)))
        self.db.execute("update clips set status='excluded'")
        self.assertFalse(list(g.cached_candidates(self.db)))

    def test_frames_required(self):
        k = self.add()
        g.save_captions(
            self.db,
            k,
            [
                [
                    40,
                    "You should wait for the enemy jungler to show on the other lane before you take the buff.",
                ]
            ],
        )
        with patch.object(g, "hud", return_value=(3, 5)), patch.object(
            g, "visual_gameplay", return_value=False
        ), patch.object(g, "translate_play") as translate:
            self.assertIsNone(g.from_cache(self.db, k, "a", "clip"))
            translate.assert_not_called()
            self.assertIn("геймплей", g.diagnosis(self.db))

    def test_skip_intro_once_and_fill_gap(self):
        key = self.add()
        with patch.object(
            g.subprocess, "check_output", return_value=b"180"
        ), patch.object(
            g, "decode", side_effect=lambda s, i, t: ("en", 1, [[3, "time " + str(i)]])
        ) as read:
            vals = [g.transcribe("clip.media", key, Path.cwd()) for _ in range(4)]
        self.assertEqual([x.args[1] for x in read.call_args_list], [60, 0, 120])
        self.assertEqual([i for i, t in vals[-1]], [3, 63, 123])
        self.assertEqual(vals[-1], vals[-2])

    def test_first_minute_is_actionable(self):
        key = self.add()

        def extract(*args, **kw):
            self.db.execute(
                "insert into guide_minutes values(?,60,'en',.99,?)",
                (
                    key,
                    json.dumps(
                        [
                            [
                                83,
                                "You can invade their blue buff with your team once the enemy jungler has gone to the other lane.",
                            ]
                        ]
                    ),
                ),
            )
            return json.dumps(["cached", 1, None])

        voice = "Заметил вражеского лесника на другой линии? Заходи за синим баффом вместе с командой."
        with patch.object(
            g.subprocess, "check_output", side_effect=extract
        ), patch.object(g, "hud", return_value=(5, 4)), patch.object(
            g,
            "translate_play",
            return_value=(voice, "invade their blue buff with your team"),
        ), patch.object(
            g, "show_source"
        ) as preview:
            g.tick(self.api, 1)
            preview.assert_called_once_with(self.api, 1, key, 83)
        self.assertIn(voice, self.api.call_args.kwargs["json"]["text"])
        self.assertEqual(
            self.db.execute("select status from clips").fetchone()[0], "review"
        )

    def test_late_review_preserves_source(self):
        k = self.add()
        p = g.cache.GUIDES / (k + ".media")
        today = g.dt.datetime.now(g.ideas.MSK).date().isoformat()
        p.with_suffix(".json").write_text(
            json.dumps(dict(saved=time.time() - 9 * 86400))
        )
        self.db.execute("update clips set day=?,status='review'", (today,))
        g.cache.sweep(self.db, time.time())
        self.assertTrue(p.exists())
        g.cache.sweep(self.db, time.time() + 10 * 86400)
        self.assertFalse(p.exists())
