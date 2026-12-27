import sqlite3, unittest, sys, os, subprocess, tempfile
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mlbb_translate as tr


class Translation(unittest.TestCase):
    def test_owner(self):
        d = sqlite3.connect(":memory:")
        d.execute("create table cursor_state(offset integer)")
        d.execute("insert into cursor_state values(0)")
        tr.init(d)
        api = Mock()
        m = {
            "from": {"id": 1},
            "chat": {"id": 1},
            "message_id": 12,
            "video": {"file_id": "x"},
        }
        u = {"message": m, "update_id": 4}
        self.assertFalse(tr.handle(d, api, u, 2))
        self.assertTrue(tr.handle(d, api, u, 1))
        self.assertEqual(
            d.execute("select state from translations").fetchone()[0], "new"
        )
        q = dict(
            update_id=5,
            callback_query={
                "from": {"id": 1},
                "message": m,
                "data": "ruvideo:12",
                "id": "a",
            },
        )
        tr.handle(d, api, q, 1)
        tr.handle(d, api, q, 1)
        self.assertEqual(
            d.execute("select state from translations").fetchall(), [("queued",)]
        )

    def test_track(self):
        a = [["New skin", 0.2, 0.3, 0.8, 0.4]]
        self.assertEqual(len(tr.track([a, a, [], a])), 1)

    @unittest.skipUnless(os.getenv("TEST_RU"), "VPS OCR and Qwen")
    def test_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            src = d / "test.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=blue:s=640x360:d=2",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc",
                    "-vf",
                    f"drawtext=fontfile={tr.FONT}:text='New hero abilities':fontsize=40:fontcolor=white:x=90:y=140",
                    "-t",
                    "2",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(src),
                ],
                check=True,
            )
            out = tr.convert(d, src)
            self.assertTrue(out.stat().st_size > 1000)
            self.assertIn(
                b"audio",
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type",
                        str(out),
                    ]
                ),
            )
            print(
                "Translated",
                next(d.glob("caption*.txt")).read_text().replace("\n", " "),
            )


class Pictures(unittest.TestCase):
    def test_photo_and_file(self):
        db = sqlite3.connect(":memory:")
        db.execute("create table cursor_state(offset integer)")
        tr.init(db)
        api = Mock()
        m = {
            "from": {"id": 1},
            "chat": {"id": 1},
            "message_id": 44,
            "photo": [
                dict(file_id="big", width=100, height=100),
                dict(file_id="tiny", width=2, height=2),
            ],
        }
        u = dict(update_id=3, message=m)
        self.assertFalse(tr.handle(db, api, u, 2))
        m["caption"] = "/mvp 1"
        self.assertFalse(tr.handle(db, api, u, 1))
        m.pop("caption")
        self.assertTrue(tr.handle(db, api, u, 1))
        self.assertEqual(
            api.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"][0][0][
                "callback_data"
            ],
            "ruimage:44",
        )
        m.pop("photo")
        m.update(message_id=45, document=dict(file_id="png", mime_type="image/png"))
        self.assertTrue(tr.handle(db, api, u, 1))
        self.assertEqual(
            db.execute("select fid from translations order by msg").fetchall(),
            [("img:big",), ("img:png",)],
        )

    @unittest.skipUnless(os.getenv("TEST_IMG"), "Server OCR and translation")
    def test_real_picture(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=blue:s=800x400",
                    "-vf",
                    f"drawtext=fontfile={tr.FONT}:text='New hero abilities':fontsize=52:fontcolor=white:x=90:y=140",
                    "-frames:v",
                    "1",
                    "-threads",
                    "1",
                    str(d / "test.png"),
                ],
                check=True,
            )
            (d / "test.png").rename(d / "source.img")
            out = tr.picture(d)
            self.assertEqual(out.read_bytes()[:4], b"\x89PNG")
            self.assertEqual(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=width,height",
                        "-of",
                        "csv=p=0",
                        str(out),
                    ]
                ).strip(),
                b"800,400",
            )
            print("Picture", json.loads((d / "labels.json").read_text())[0][1])


class PatchNotes(unittest.TestCase):
    def test_patch(self):
        titles, lines = tr.patch_labels(
            ["Ling NERF", "Fanny BUFF"],
            [
                "[Skill 2] (1)",
                "Damage Dasar: 440-690 >> 400-600",
                "Cooldown: 14 detik di semua level >> 14-11 detik",
            ],
        )
        self.assertEqual(titles, ["Ling — ослабление", "Fanny — усиление"])
        self.assertEqual(
            lines,
            [
                "Навык 2",
                "Базовый урон: 440-690 → 400-600",
                "Перезарядка: 14 с на всех уровнях → 14-11 с",
            ],
        )

    def test_freya_fixed_panel(self):
        import numpy as np
        from unittest.mock import patch

        frames = np.zeros((5, 1280, 720), dtype=np.uint8)
        for i, frame in enumerate(frames):
            frame[360:920] = 90 + 20 * i
            frame[922:1138, 28:692] = 245
        head = ["FREYA ADJUST", "PATCH 2.2.44"]
        body = ["[Freya] (~)", "[Pasif] (1)", "[Ultimate] (1)"]
        self.assertEqual(tr.patch_labels(head, body)[0], ["FREYA — изменения", "Патч 2.2.44"])
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            tr, "panel_text", side_effect=[head, body]
        ) as ocr:
            filters = tr.patch_filter(Path(tmp), frames)
            self.assertEqual(ocr.call_count, 2)
            self.assertEqual(sum(f.startswith("drawbox") for f in filters), 2)
            self.assertFalse(any("enable=" in f for f in filters))
            self.assertEqual((Path(tmp) / "patch1_1.txt").read_text(), "Пассивный навык")
        frames[3, 922:1138] = 0
        self.assertIsNone(tr.patch_filter(None, frames))

    def test_dynamic(self):
        import numpy as np

        a = np.full((1280, 720), 100, np.uint8)
        a[:178] = 0
        a[1006:1246, 72:648] = 245
        self.assertEqual(tr.patch_layout(a), (178, 72, 1006, 648, 1246))
        self.assertIsNone(tr.patch_filter(None, [a, a, 255 - a]))
        self.assertIsNone(tr.patch_labels(["Another title"], ["one", "two"]))


class Instagram(unittest.TestCase):
    def test_share(self):
        from unittest.mock import patch, MagicMock

        url = tr.instagram_link("https://www.instagram.com/share/EJTdzY0ZC?igsh=test")
        self.assertEqual(url, "https://www.instagram.com/share/EJTdzY0ZC/")
        with patch.object(tr.requests, "get") as get:
            resp = MagicMock(is_redirect=True, headers={"Location": "/reel/Abc123/?igsh=x"})
            get.return_value.__enter__.return_value = resp
            self.assertEqual(tr.resolve_share(url), "https://www.instagram.com/reel/Abc123/")
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            for bad in ("https://instagram.com.invalid/reel/Abc123/", url, "/accounts/login/"):
                resp.headers["Location"] = bad
                with self.assertRaises(tr.Problem):
                    tr.resolve_share(url)
            self.assertEqual(get.call_count, 4)

    def test_links(self):
        for kind in ("p", "reel", "reels"):
            self.assertEqual(
                tr.instagram_link(f"https://instagram.com/{kind}/A_b-123/?igsh=abc"),
                "https://www.instagram.com/"
                + ("p" if kind == "p" else "reel")
                + "/A_b-123/",
            )
        for bad in [
            "https://instagram.com.bad.com/reel/Abcdef",
            "https://www.instagram.com/reel/../",
            "https://instagram.com/username/",
        ]:
            self.assertIsNone(tr.instagram_link(bad))

    def test_queue(self):
        db = sqlite3.connect(":memory:")
        db.execute("create table cursor_state(offset integer)")
        tr.init(db)
        m = {
            "from": {"id": 1},
            "chat": {"id": 1},
            "message_id": 44,
            "text": "https://www.instagram.com/reel/Abc123/?igsh=private",
        }
        u = dict(update_id=3, message=m)
        self.assertFalse(tr.handle(db, Mock(), u, 2))
        self.assertTrue(tr.handle(db, Mock(), u, 1))
        m["message_id"] = 45
        tr.handle(db, Mock(), u, 1)
        self.assertEqual(
            db.execute("select state,fid from translations").fetchall(),
            [("queued", "ig:https://www.instagram.com/reel/Abc123/")],
        )

    def test_media(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as d, patch.object(
            tr, "direct_media", return_value="https://invalid.com/video"
        ), patch.object(
            tr, "reserve_media", return_value="https://s.cdninstagram.com/video"
        ), patch.object(
            tr.requests, "get"
        ) as get:
            r = get.return_value.__enter__.return_value
            r.status_code = 200
            r.iter_content.return_value = [b"0000ftypisom"]
            p = Path(d) / "test"
            tr.instagram_download("https://www.instagram.com/reel/Abc123/", p)
            self.assertEqual(p.read_bytes(), b"0000ftypisom")
            self.assertEqual(get.call_count, 1)


class InstagramDraft(unittest.TestCase):
    def test_edit_schedule_and_send(self):
        import mlbb_news as news
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            news, "DB", str(Path(tmp) / "draft.db")
        ), patch.object(news, "CONFIG") as config:
            config.read_text.return_value = '{"channel":"@test"}'
            api = Mock(return_value={"message_id": 77, "video": {"file_id": "ru"}})
            news.translated_video(1, api, "https://www.instagram.com/reel/Abc123/", Mock())
            keys = api.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"]
            db = news.connect()
            self.addCleanup(db.close)
            msg = {"chat": {"id": 1}, "message_id": 77, "video": {"file_id": "ru"}}

            def press(data):
                query = {"message": msg, "from": {"id": 1}, "data": data}
                return news.decide(db, query, 1, api, "@test")

            api.return_value = {"message_id": 78}
            press(keys[0][0]["callback_data"])
            old = keys[1][0]["callback_data"]
            press(old)
            reply = {"from": {"id": 1}, "chat": {"id": 1}, "text": "Новая подпись",
                     "reply_to_message": {"message_id": 78}}
            self.assertTrue(news.edit_reply(db, reply, 1, api, "@test"))
            press(old)
            self.assertFalse(db.execute("SELECT * FROM schedule").fetchall())
            press(old + ":78")
            press(old + ":78")
            [(slot,)] = db.execute("SELECT slot FROM schedule").fetchall()
            api.reset_mock()
            news.dispatch(db, 1, api, "@test", slot)
            [post] = [c.kwargs["json"] for c in api.call_args_list if c.args[0] == "sendVideo"]
            self.assertEqual((post["chat_id"], post["video"], post["caption"]),
                             ("@test", "ru", "Новая подпись"))
