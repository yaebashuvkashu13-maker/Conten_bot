"""Private voice takes: align spoken words and splice only in shared pauses."""

import array, json, math, os, re, secrets, subprocess, wave
from difflib import SequenceMatcher
from pathlib import Path

MAX = 5
RATE = 48000


def handle(db, row, q, m, owner, api, now, media):
    data = q.get("data", "")
    start = re.fullmatch(r"cut:multi:([\w-]{11})", data, re.ASCII)
    done = data.startswith("cut:mix:")

    def tell(text, token=None):
        body = dict(chat_id=owner, text=text)
        if token:
            body["reply_markup"] = dict(
                inline_keyboard=[
                    [dict(text="🎬 Собрать", callback_data="cut:mix:" + token)]
                ]
            )
        api("sendMessage", json=body)
        return True

    if start or done:
        api("answerCallbackQuery", json=dict(callback_query_id=q["id"]))
    if start:
        key = start[1]
        if (
            row
            and row[3] in ("queued", "working", "sending", "takes")
            and now - row[4] < 1500
        ):
            return tell("Уже есть активный монтаж. Для смены сценария — /cancel.")
        if not db.execute(
            "SELECT 1 FROM clips WHERE id=? AND msg=? AND status IN ('approved','review','rendered')",
            (key, m["message_id"]),
        ).fetchone():
            return tell("Карточка устарела.")
        if not (Path("mlbb-cache/guides") / (key + ".media")).is_file():
            return tell("Исходник уже недоступен.")
        batch = dict(token=secrets.token_hex(8), files=[], source=m["message_id"])
        db.execute(
            "INSERT OR REPLACE INTO voice_edits VALUES(?,?,?,NULL,'takes',?,0)",
            (owner, key, json.dumps(batch), now),
        )
        return tell(
            "Пришли 2–5 полных прочтений этого текста отдельными голосовыми или MP3. До 60 с и 20 МБ каждое. После последнего нажми «Собрать». Отмена /cancel."
        )
    active = row and row[3] == "takes"
    if done and not active:
        return tell("Сбор этих дублей уже закрыт.")
    if not active:
        return False
    key = row[0]
    batch = json.loads(row[1])
    token = batch["token"]
    files = batch["files"]
    if done:
        if data != "cut:mix:" + token:
            return tell("Это кнопка другого монтажа.")
        if len(files) < 2:
            return tell("Нужны хотя бы два дубля.")
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "UPDATE clips SET status='approved' WHERE id=? AND msg=? AND status IN ('review','approved','rendered')",
            (key, batch["source"]),
        ).rowcount:
            db.rollback()
            return tell("Карточка устарела. Отмена /cancel.")
        db.execute(
            "UPDATE voice_edits SET state='queued',stamp=? WHERE owner=?", (now, owner)
        )
        db.commit()
        return tell("Сравню записи и соберу видео. Ничего не публикую.")
    if m.get("text", "").strip() == "/cancel" and not q:
        return False
    if q or m.get("text", "").strip() in ("/exp", "/montage"):
        return tell("Сначала заверши сбор дублей или нажми /cancel.")
    if not media or not (
        m.get("audio")
        or m.get("voice")
        or media.get("mime_type", "").startswith("audio/")
    ):
        return False
    reply = m.get("reply_to_message", {}).get("message_id")
    if (
        reply
        and reply != batch["source"]
        and db.execute("SELECT 1 FROM clips WHERE msg=?", (reply,)).fetchone()
    ):
        return tell("Это другой сценарий. Для смены нажми /cancel.")
    if media.get("file_size", 0) > 20000000 or media.get("duration", 0) > 60:
        return tell("Этот дубль слишком большой. Лимит 60 с и 20 МБ.")
    if m["message_id"] <= row[5]:
        return True
    uid = media.get("file_unique_id") or media["file_id"]
    if any(f[0] == uid for f in files):
        return tell("Этот файл уже принят.")
    if len(files) >= MAX:
        return tell("Уже есть пять дублей.", token)
    files.append([uid, media["file_id"]])
    db.execute(
        "UPDATE voice_edits SET voice=?,stamp=?,mid=? WHERE owner=?",
        (json.dumps(batch), now, m["message_id"], owner),
    )
    return tell(
        f"Дубль {len(files)} принят. "
        + (
            "Пришли следующий."
            if len(files) < 2
            else (
                "Можешь добавить ещё или собрать видео."
                if len(files) < MAX
                else "Пора собирать."
            )
        ),
        token if len(files) >= 2 else None,
    )


ASR = """import json,sys,wave,numpy as np
from faster_whisper import WhisperModel
model=WhisperModel('small',device='cpu',compute_type='int8',cpu_threads=2,download_root='/opt/metro-bot/speech-v1/models',local_files_only=True)
for path in sys.argv[1:]:
    with wave.open(path,"rb") as f:
        data=np.frombuffer(f.readframes(f.getnframes()),dtype="<i2").astype(np.float32)/32768
        data=data[:len(data)//3*3].reshape(-1,3).mean(axis=1)
    parts,_=model.transcribe(data,language='ru',beam_size=1,temperature=0,condition_on_previous_text=False,word_timestamps=True,vad_filter=True)
    print(json.dumps([[w.word,w.start,w.end,w.probability] for s in parts for w in s.words or []]))
"""


def tokens(text):
    return re.findall(r"[а-яa-z0-9]+", text.lower().replace("ё", "е"))


def ratio(a, b):
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def read_take(path, words):
    with wave.open(str(path)) as f:
        samples = array.array("h", f.readframes(f.getnframes()))
    rms = [
        math.sqrt(sum(v * v for v in samples[j : j + 480]) / 480)
        for j in range(0, len(samples), 480)
    ]
    words = [("".join(tokens(w)), a, b, p) for w, a, b, p in words if tokens(w)]
    return dict(
        words=words,
        text=[w[0] for w in words],
        samples=samples,
        rms=rms,
        loud=sorted(rms)[int(0.9 * len(rms))],
    )


def quality(t, a, b, start, end):
    words = t["words"][a:b]
    levels = sorted(t["rms"][int(start * 100) : int(end * 100)])
    if not words or not levels:
        return -100
    clarity = sum(w[3] for w in words) / len(words)
    noise = levels[len(levels) // 10] / max(1, levels[int(0.9 * len(levels))])
    gaps = sum(max(0, y[1] - x[2] - 0.5) for x, y in zip(words, words[1:]))
    chunk = t["samples"][int(start * RATE) : int(end * RATE)]
    clip = sum(abs(v) > 32500 for v in chunk) / max(1, len(chunk))
    return clarity - 1.6 * noise - 0.22 * gaps - min(0.8, clip * 200)


def pause(t, i):
    left, right = t["words"][i - 1][2], t["words"][i][1]
    if right - left < 0.1:
        return
    # Seek a quiet, 80 ms wide cut near the aligned word boundary.
    quiet = max(25, t["loud"] * 0.045)
    for j in range(int(left * 100) + 4, int(right * 100) - 3):
        if max(t["rms"][j - 4 : j + 4], default=1e6) < quiet:
            return j / 100


def choose(takes, script):
    target = tokens(script)
    valid = {}
    for i, t in takes.items():
        score = ratio(target, t["text"])
        if score >= 0.54 and len(t["words"]) >= len(target) * 0.62 and t["loud"] > 40:
            valid[i] = score
    if not valid:
        raise ValueError("no matching speech")

    def length(i):
        return len(takes[i]["samples"]) / RATE

    best = max(
        valid, key=lambda i: 3 * valid[i] + quality(takes[i], 0, None, 0, length(i))
    )
    base = takes[best]
    spans = [(best, 0, length(best))]
    # Replace complete phrases only when the boundary words agree on both sides.
    anchors = (
        [0]
        + [k for k in range(4, len(base["words"]) - 3) if pause(base, k) is not None]
        + [len(base["words"])]
    )
    boundaries = [0]
    for k in anchors[1:-1]:
        if k - boundaries[-1] >= 4 and len(base["words"]) - k >= 4:
            boundaries.append(k)
    boundaries.append(anchors[-1])
    if len(boundaries) == 2:
        return spans
    spans = []
    for a, b in zip(boundaries, boundaries[1:]):
        options = []
        for i in valid:
            t = takes[i]

            def match(k):
                if k == 0:
                    return 0, 0
                if k == len(base["words"]):
                    return len(t["words"]), length(i)
                hits = [
                    j
                    for j in range(2, len(t["words"]) - 1)
                    if t["text"][j - 2 : j + 2] == base["text"][k - 2 : k + 2]
                ]
                if len(hits) == 1:
                    return hits[0], pause(t, hits[0])
                return None, None

            l, start = match(a)
            r, end = match(b)
            if start is None or end is None or end <= start or l >= r:
                continue
            if t["text"][l:r] != base["text"][a:b]:
                continue
            options.append(
                (
                    quality(t, l, r, start, end) + (0.075 if i == best else 0),
                    i,
                    start,
                    end,
                )
            )
        if not options:
            return [(best, 0, length(best))]
        _, i, start, end = max(options)
        if spans and spans[-1][0] == i:
            spans[-1] = (i, spans[-1][1], end)
        else:
            spans.append((i, start, end))
    if not 2 <= sum(b - a for _, a, b in spans) <= 60:
        return [(best, 0, length(best))]
    return spans


def assemble(takes, spans, out):
    with wave.open(str(out), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        for i, a, b in spans:
            t = takes[i]
            if a == 0:
                a = max(0, t["words"][0][1] - 0.12)
            b = min(b, t["words"][-1][2] + 0.16)
            z = t["samples"][round(a * RATE) : round(b * RATE)]
            # Duck long inter-word gaps with ramps. Retain the consonants at either end.
            for left, right in zip(t["words"], t["words"][1:]):
                lo = max(0, round((left[2] + 0.045 - a) * RATE))
                hi = min(len(z), round((right[1] - 0.045 - a) * RATE))
                if hi - lo < 0.15 * RATE:
                    continue
                for pos in range(lo, hi):
                    z[pos] = int(
                        z[pos]
                        * (1 - 0.96 * min(1, (pos - lo) / 1600, (hi - pos) / 1600))
                    )
            gain = min(2.5, 3400 / t["loud"], 31000 / max(1, max(map(abs, z))))
            z = array.array("h", (int(v * gain) for v in z))
            for j in range(min(480, len(z) // 2)):
                z[j] = int(z[j] * j / 480)
                z[-1 - j] = int(z[-1 - j] * j / 480)
            f.writeframes(z.tobytes())


def whole_take(takes, script):
    """No word-level edits when alignment with the card is unreliable."""
    target = tokens(script)
    pool = {i: t for i, t in takes.items()
            if t["loud"] > 40 and len(t["text"]) >= 6 and len(set(t["text"])) >= 5}
    if not pool:
        raise ValueError("insufficient speech")
    def agreement(i, j):
        a, b = pool[i]["text"], pool[j]["text"]
        return max(ratio(a, b), ratio(" ".join(a), " ".join(b)))
    def score(i):
        t = pool[i]
        peers = [agreement(i, j) for j in pool if i != j]
        close = sum(x >= .66 for x in peers)
        coverage = len(t["text"]) / max(len(v["text"]) for v in pool.values())
        clarity = quality(t, 0, None, 0, len(t["samples"]) / RATE)
        return (int(close > 0), sum(peers) / max(1,len(peers)) +
                .65 * coverage + .45 * ratio(target,t["text"]) + clarity)
    return max(pool, key=score)


def mix(batch, script, api, fetch, root):
    paths = {}
    for i, (_, fid) in enumerate(batch["files"], 1):
        try:
            src = fetch(api, fid, root / f"in{i}")
            dest = root / f"{i}.wav"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file",
                    "-i",
                    str(src),
                    "-t",
                    "61",
                    "-vn",
                    "-af",
                    "highpass=f=75",
                    "-ac",
                    "1",
                    "-ar",
                    str(RATE),
                    str(dest),
                ],
                timeout=25,
                check=True,
            )
            with wave.open(str(dest)) as f:
                if 2 * RATE <= f.getnframes() <= 60 * RATE:
                    paths[i] = dest
        except (OSError, ValueError, subprocess.SubprocessError, wave.Error):
            continue
    if not paths:
        raise ValueError("no usable audio")
    result = subprocess.check_output(
        [
            "/opt/metro-bot/speech-v1/env/bin/python",
            "-c",
            ASR,
            *map(str, paths.values()),
        ],
        env=dict(os.environ, OMP_NUM_THREADS="1"),
        timeout=720,
    )
    takes = {
        i: read_take(paths[i], json.loads(line))
        for i, line in zip(paths, result.splitlines(), strict=True)
    }
    try:
        spans = choose(takes, script)
    except ValueError as exc:
        if str(exc) != "no matching speech":
            raise
        best = whole_take(takes, script)
        return paths[best], f"{best} (целиком). Текст отличается от сценария или речь распознана неточно. Проверь озвучку."
    out = root / "mixed.wav"
    assemble(takes, spans, out)
    return out, " → ".join(str(i) for i, _, _ in spans)


def suppress_breaths(samples):
    """Lower sustained unvoiced gaps without removing time or cutting words."""
    import numpy as np

    hop = RATE // 100
    frames = np.lib.stride_tricks.sliding_window_view(
        np.pad(samples, (2 * hop, 2 * hop)), 4 * hop
    )[::hop]
    # Detect periodic speech in 40 ms windows. Work in small batches on VPS.
    levels, periodic = [], []
    for pos in range(0, len(frames), 128):
        block = frames[pos:pos + 128, ::3].astype(np.float32)
        levels.extend(np.sqrt(np.mean(block**2, axis=1)))
        power = np.abs(np.fft.rfft(block, n=1280))**2
        ac = np.fft.irfft(power, axis=1)
        periodic.extend(ac[:, 40:245].max(axis=1) / np.maximum(ac[:, 0], 1e-10))
    levels = np.asarray(levels)
    ref = max(1e-5, np.percentile(levels, 90))
    speech = (levels > .48 * ref) | ((np.asarray(periodic) > .32) & (levels > .055 * ref))
    if speech.sum() < 10:
        return samples
    gain = np.ones(len(levels))
    edges = np.flatnonzero(np.diff(np.r_[False, ~speech, False]))
    for left, right in edges.reshape(-1, 2):
        # Keep consonants next to vowels. Never gate short inter-syllable pauses.
        if right - left < 26:
            continue
        a = left + 9 if left else 0
        b = right - 10 if right < len(levels) else right
        if b > a:
            gain[a:b] = .08 if np.median(levels[a:b]) < .06 * ref else .18
    ramp = np.hanning(11)
    gain = np.convolve(np.pad(gain, 5, mode="edge"), ramp / ramp.sum(), mode="valid")
    return samples * np.interp(np.arange(len(samples)), np.arange(len(gain))*hop, gain)


def clean_voice(src, out):
    """One bounded cleanup pass for single, whole and spliced takes."""
    import numpy as np

    # afftdn has 25 ms latency at 48 kHz. Flush the tail before trimming it.
    filters = ("aresample=48000,highpass=f=75,apad=pad_len=1200,"
               "afftdn=nr=9:nf=-48:tn=1:gs=5,atrim=start_sample=1200")
    raw = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-i", str(src), "-vn", "-t", "61", "-ac", "1", "-af", filters,
        "-ar", str(RATE), "-f", "f32le", "-"
    ], timeout=45)
    samples = np.frombuffer(raw, dtype="<f4")
    if len(samples) < RATE or not np.isfinite(samples).all():
        raise ValueError("invalid narration")
    signal = suppress_breaths(samples)
    signal = signal * min(1., .97 / max(.001, float(np.max(np.abs(signal)))))
    with wave.open(str(out), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        f.writeframes(np.rint(signal * 32767).astype("<i2").tobytes())
    return out
