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
