import os, tempfile, unittest, json
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
import mlbb_montage as m, mlbb_guides as g, mlbb_takes as t


class Batch(unittest.TestCase):
    def setUp(self):
        old = os.getcwd()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, old)
        os.chdir(folder.name)
        self.api = Mock()
        with closing(g.connect()) as db:
            db.execute(
                "INSERT INTO clips(id,msg,status,draft) VALUES('abcdefghijk',42,'review','demo')"
            )
        g.cache.GUIDES.mkdir(parents=True)
        (g.cache.GUIDES / "abcdefghijk.media").touch()
        self.send(42, "cut:multi:abcdefghijk")

    def send(self, i, data=None, **kw):
        msg = {"chat": {"id": 1}, "from": {"id": 1}, "message_id": i, **kw}
        u = (
            {
                "callback_query": {
                    "id": "q",
                    "message": msg,
                    "from": {"id": 1},
                    "data": data,
                }
            }
            if data
            else {"message": msg}
        )
        self.assertTrue(m.handle(u, 1, self.api))

    def state(self):
        with closing(m.connect()) as db:
            state, voice = db.execute("select state,voice from voice_edits").fetchone()
            return state, json.loads(voice)

    def test_batch(self):
        self.send(45, voice={"file_id": "a"}, reply_to_message={"message_id": 42})
        self.send(46, audio={"file_id": "a"})
        state, b = self.state()
        self.assertEqual((state, len(b["files"])), ("takes", 1))
        cb = "cut:mix:" + b["token"]
        self.send(47, cb)
        self.assertEqual(self.state()[0], "takes")
        for j in range(6):
            self.send(50 + j, audio={"file_id": str(j)})
        self.send(60, "cut:mix:old")
        self.assertEqual(len(self.state()[1]["files"]), 5)
        self.assertEqual(self.state()[0], "takes")
        self.send(61, cb)
        self.send(61, cb)
        self.assertEqual(self.state()[0], "queued")

    def test_cancel(self):
        self.send(43, text="/cancel")
        with closing(m.connect()) as db:
            self.assertIsNone(db.execute("select * from voice_edits").fetchone())
            self.assertEqual(
                db.execute("select status from clips").fetchone()[0], "review"
            )

    def test_selection(self):
        words = "твой лесник уже здесь держи контроль до конца".split()

        def take(left, right):
            return dict(
                text=words,
                words=[
                    (w, i * 0.4, i * 0.4 + 0.2, left if i < 4 else right)
                    for i, w in enumerate(words)
                ],
                samples=[0] * int(3.2 * t.RATE),
                rms=([0] * 20 + [800] * 20) * 8,
                loud=800,
            )

        takes = {1: take(0.95, 0.5), 2: take(0.5, 0.95)}
        for x in takes.values():
            x["rms"] = [800] * 140 + [0] * 20 + [800] * 160
        self.assertEqual([x[0] for x in t.choose(takes, " ".join(words))], [1, 2])
        for x in takes.values():
            x["rms"] = [800] * 320
        self.assertEqual(len(t.choose(takes, " ".join(words))), 1)
        with self.assertRaises(ValueError):
            t.choose(takes, "совсем другой текст")

    def test_user_rewording(self):
        def sample(text, confidence):
            words = text.split()
            return dict(text=words, words=[(w,i*.3,i*.3+.2,confidence) for i,w in enumerate(words)],
                        samples=[0]*3*t.RATE,rms=[0,800]*150,loud=800)
        line = "на экспе сначала зачисти пачку потом иди к реке"
        takes = {1:sample(line,.55),2:sample(line,.94),
                 3:sample("это тест микрофона один два три четыре пять шесть",.98)}
        self.assertEqual(t.whole_take(takes,"у черепахи пора помочь леснику"),2)
        with self.assertRaises(ValueError):
            t.whole_take({1:sample("шум "*10,.9)},line)

class VoiceCleanup(unittest.TestCase):
    def test_breath_and_consonants(self):
        import numpy as np
        rng = np.random.default_rng(42)
        x = .18 * np.sin(np.arange(t.RATE*3)*2*np.pi*175/t.RATE)
        x[t.RATE:2*t.RATE] = rng.normal(0,.022,t.RATE)
        y = t.suppress_breaths(x)
        self.assertEqual(len(y),len(x))
        self.assertLess(np.std(y[65000:80000]),.005)
        np.testing.assert_allclose(x[:50500],y[:50500],atol=1e-6)
        np.testing.assert_allclose(x[94000:],y[94000:],atol=1e-6)

    def test_timing(self):
        import numpy as np
        import wave
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"test.wav"
            x=np.zeros(t.RATE*2+131,dtype="<i2")
            x[12000]=26000
            with wave.open(str(path),"wb") as w:
                w.setparams((1,2,t.RATE,0,"NONE","not compressed"))
                w.writeframes(x.tobytes())
            out=t.clean_voice(path,path.with_name("clean.wav"))
            with wave.open(str(out)) as w:
                self.assertEqual(w.getnframes(),len(x))
                y=np.frombuffer(w.readframes(len(x)),dtype="<i2")
                self.assertEqual(np.argmax(y),12000)
