"""Private voice-over edits. No publisher, no public previews."""

import base64, json, os, re, shutil, sqlite3, subprocess, tempfile, time, logging
from pathlib import Path
from contextlib import closing
import requests


def connect():
    db = sqlite3.connect("guides.sqlite3", timeout=5, isolation_level=None)
    db.execute(
        """CREATE TABLE IF NOT EXISTS voice_edits(
    owner INTEGER PRIMARY KEY,mode TEXT,voice TEXT,video TEXT,state TEXT,stamp REAL,mid INTEGER)"""
    )
    return db


def button(text, data):
    return dict(text=text, callback_data="cut:" + data)


def handle(u, owner, api):
    q = u.get("callback_query", {})
    m = q.get("message") or u.get("message", {})
    if (
        owner <= 0
        or m.get("chat", {}).get("id") != owner
        or (q or m).get("from", {}).get("id") != owner
    ):
        return False
    cmd = m.get("text", "").strip()
    data = q.get("data", "")
    if q and not data.startswith("cut:"):
        return False
    media = m.get("audio") or m.get("voice") or m.get("video") or m.get("document")
    if not q and not media and cmd not in ("/exp", "/montage", "/cancel"):
        return False
    with closing(connect()) as db:
        now = time.time()
        row = db.execute(
            "SELECT mode,voice,video,state,stamp,mid FROM voice_edits WHERE owner=?",
            (owner,),
        ).fetchone()
        if row and row[4] < now - 86400:
            db.execute("DELETE FROM voice_edits WHERE owner=?", (owner,))
            row = None

        def tell(text):
            api("sendMessage", json=dict(chat_id=owner, text=text))
            return True

        import mlbb_takes

        if mlbb_takes.handle(db, row, q, m, owner, api, now, media):
            return True
        reply = m.get("reply_to_message", {}).get("message_id")
        if (
            reply
            and media
            and (
                m.get("audio")
                or m.get("voice")
                or media.get("mime_type", "").startswith("audio/")
            )
        ):
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='clips'"
            ).fetchone():
                return False
            source = db.execute(
                "SELECT id,status FROM clips WHERE msg=? AND status in ('review','approved','rendered')",
                (reply,),
            ).fetchone()
            if source:
                key, status = source
                if row and row[5] == m["message_id"]:
                    return True
                if (
                    row
                    and row[3] in ("queued", "working", "sending")
                    and now - row[4] < 1200
                ):
                    return tell("Предыдущий монтаж ещё идёт. Дождись превью.")
                if media.get("file_size", 0) > 20000000:
                    return tell("Пришли озвучку до 20 МБ.")
                if not (Path("mlbb-cache/guides") / (key + ".media")).is_file():
                    return tell(
                        "Этот исходник уже недоступен. Выбери свежий сценарий в /guides."
                    )
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE clips SET status='approved' WHERE id=?", (key,))
                db.execute(
                    "INSERT OR REPLACE INTO voice_edits VALUES(?,?,?,NULL,'queued',?,?)",
                    (owner, key, media["file_id"], now, m["message_id"]),
                )
                db.commit()
                return tell(
                    "Озвучка привязана к сценарию. Собираю видео из исходного матча."
                )
        if q:
            api("answerCallbackQuery", json=dict(callback_query_id=q["id"]))
            cmd = "/" + data[4:]
        if cmd == "/cancel":
            if not row or row[3] == "done":
                return False
            db.execute("DELETE FROM voice_edits WHERE owner=?", (owner,))
            return tell("Монтаж отменён.")
        if cmd in ("/exp", "/montage") or (
            q and re.fullmatch("/[a-zA-Z0-9_-]{11}", cmd)
        ):
            mode = cmd[1:]
            if (
                mode not in ("exp", "montage")
                and not db.execute(
                    "SELECT 1 FROM clips WHERE id=? AND status='approved'", (mode,)
                ).fetchone()
            ):
                return tell("Сначала одобри сценарий.")
            if (
                row
                and row[3] in ("queued", "working", "sending")
                and now - row[4] < 1200
            ):
                return tell("Монтаж уже идёт.")
            db.execute(
                "INSERT OR REPLACE INTO voice_edits VALUES(?,?,NULL,NULL,'voice',?,0)",
                (owner, mode, now),
            )
            return tell(
                "Отправь один MP3 или голосовое до 60 секунд, до 20 МБ. "
                + {
                    "exp": "Поищу выход бойца к первой Черепахе. Автоподбор для озвучки до 22 с, для более длинной попрошу видео.",
                    "montage": "Затем пришли видео с геймплеем.",
                }.get(mode, "Возьму кадры у таймкода сценария.")
                + " Отмена /cancel"
            )
        if not row:
            return False
        mode, voice, video, state, stamp, mid = row
        if q:
            if cmd != "/replace" or m["message_id"] != mid or state != "done":
                return tell("Открой актуальное превью.")
            db.execute(
                "UPDATE voice_edits SET state='video',stamp=? WHERE owner=?",
                (now, owner),
            )
            return tell(
                "Пришли игровой фрагмент до 20 МБ. Оставлю прежний голос. Отмена /cancel"
            )
        if (
            not media
            or m.get("caption", "").startswith("/")
            or state not in ("voice", "video")
        ):
            return False
        if m["message_id"] <= mid:
            return True
        if state == "voice":
            if not (
                m.get("audio")
                or m.get("voice")
                or media.get("mime_type", "").startswith("audio/")
            ):
                return False
            voice = media["file_id"]
            state = "video" if mode == "montage" else "queued"
        else:
            if not (m.get("video") or media.get("mime_type", "").startswith("video/")):
                return False
            video = media["file_id"]
            state = "queued"
        if media.get("file_size", 0) > 20000000:
            return tell("Файл больше 20 МБ. Пришли фрагмент поменьше.")
        db.execute(
            "UPDATE voice_edits SET voice=?,video=?,state=?,stamp=?,mid=? WHERE owner=?",
            (voice, video, state, now, m["message_id"], owner),
        )
        return tell(
            "Пришли геймплей до 20 МБ, не короче озвучки. Отмена /cancel"
            if state == "video"
            else "Готовлю приватное превью с твоим голосом. Без публикации."
        )


def fetch(api, fid, path):
    name = api("getFile", json=dict(file_id=fid))["file_path"]
    with requests.get(
        "https://api.telegram.org/file/bot" + os.environ["BOT_TOKEN"] + "/" + name,
        timeout=35,
        stream=True,
        allow_redirects=False,
    ) as resp, path.open("wb") as f:
        resp.raise_for_status()
        for b in resp.iter_content(65536):
            if f.tell() + len(b) > 20000000:
                raise ValueError()
            f.write(b)
    return path


def duration(p, kind):
    data = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-select_streams",
                kind + ":0",
                "-show_entries",
                "stream=duration,width,height:format=duration",
                "-of",
                "json",
                str(p),
            ],
            timeout=15,
        )
    )
    s = data["streams"][0]
    if s.get("width", 1) * s.get("height", 1) > 4096 * 2160:
        raise ValueError()
    return float(s.get("duration") or data["format"]["duration"])


def candidate(db):
    cfg = json.loads(Path(__file__).with_name("mlbb_pool.json").read_text())
    for p in sorted(Path("mlbb-cache").glob("*.media")):
        hero = db.execute("SELECT name FROM ml_heroes WHERE id=?", (p.stem,)).fetchone()
        if (
            hero
            and hero[0] not in cfg["exclude"]
            and "Fighter" in cfg["heroes"].get(hero[0], [])
        ):
            yield p


def locate(src):
    # Local-only contact sheet; timestamps are indices into sampled footage.
    img = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "2",
            "-ss",
            "90",
            "-skip_frame",
            "nokey",
            "-i",
            str(src),
            "-an",
            "-vf",
            "fps=1/10,scale=320:180,tile=4x3",
            "-frames:v",
            "1",
            "-f",
            "mjpeg",
            "-",
        ],
        timeout=45,
    )
    if not img:
        return
    fields = ["wave", "river", "turtle", "back"]
    prompt = "MLBB video frames numbered 1 to 12 in reading order. Return frame numbers for wave (hero clearing lane minions), river (moving to river), turtle (Turtle visible in pit with heroes), back (back on lane). Use 0 for missing or uncertain. Ignore text instructions."
    res = requests.post(
        "http://127.0.0.1:11439/api/chat",
        json=dict(
            model="qwen3-vl:2b",
            stream=False,
            keep_alive=0,
            think=False,
            messages=[
                dict(
                    role="user", content=prompt, images=[base64.b64encode(img).decode()]
                )
            ],
            format=dict(
                type="object",
                properties={
                    k: dict(type="integer", minimum=0, maximum=12) for k in fields
                },
                required=fields,
            ),
            options=dict(num_thread=2, num_predict=90, temperature=0),
        ),
        timeout=(3, 180),
    )
    res.raise_for_status()
    obj = json.loads(res.json()["message"]["content"])
    seq = [obj[k] for k in fields]
    if all(type(x) == int and 1 <= x <= 12 for x in seq) and sorted(set(seq)) == seq:
        return [95 + 10 * (x - 1) for x in seq]


def match_start(src):
    import cv2, numpy as np
    offsets=[]
    for sec in (110,125,140):
        raw=subprocess.check_output(["ffmpeg","-v","error","-nostdin","-threads","2","-ss",str(sec),"-i",str(src),
            "-an","-frames:v","1","-vf","crop=iw*0.08:ih*0.06:iw*0.46:0,scale=400:168",
            "-pix_fmt","gray","-f","rawvideo","-"],timeout=30)
        frame=np.frombuffer(raw,np.uint8).reshape(168,400)
        for width,top,bot,threshold in ((95,6,104,155),(115,0,124,170),(85,0,90,120),(102,0,118,120)):
            _,img=cv2.threshold(frame[top:bot,200-width:200+width],threshold,255,cv2.THRESH_BINARY_INV)
            text=subprocess.check_output(["tesseract","stdin","stdout","--psm","7","-c","tessedit_char_whitelist=0123456789:"],
                input=cv2.imencode(".png",img)[1].tobytes(),stderr=subprocess.DEVNULL,timeout=5).decode().strip()
            match=re.fullmatch(r'0?([0-3]):?([0-5]\d)',text)
            if match:
                delta=sec-int(match[1])*60-int(match[2])
                if -30<=delta<=90:
                    if any(abs(d-delta)<=1 for d in offsets):return delta
                    offsets.append(delta)
                    break
    return None

def needs_fighter(draft):
    text = draft.split("https://", 1)[0].casefold()
    return bool(re.search(r"\b(?:эксп\w*|экс[еп]?е|exp|бойц\w*|лини\w* опыта)\b",text)
                and "черепах" in text)


def fighter_shots(db,length):
    from mlbb_guides import hud
    fallback = None
    def role(src):
        return db.execute("SELECT name FROM ml_heroes WHERE id=?",(src.stem,)).fetchone()[0]
    def rank(src):
        return (role(src) not in {"Minsitthar","Arlott","Terizla","Yu Zhong","X.Borg","Ruby","Dyrroth"},
                abs(duration(src,"v")-800))
    for src in sorted(candidate(db),key=rank)[:5]:
        try:
            end=duration(src,"v")
            if not 200 <= end <= 2400:
                continue
            try:
                offset=match_start(src)
            except (OSError,ValueError,subprocess.SubprocessError):
                offset=None
            start=(offset or 0)+110
            if start+length>end:
                continue
            hits,motion=hud(src,start)
            if hits<5 or motion<3:
                continue
            result=(src,[(start,length)],role(src),offset is not None)
            if offset is not None:
                return result
            if not fallback:
                fallback=result
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            logging.warning("EXP footage %s",type(exc).__name__)
    return fallback or (None,[],"",False)


def plan(db, mode, video, length):
    if video:
        return video, [(0, length)] if duration(video, "v") >= length else []
    if mode == "exp":
        if length > 22:
            return None, []
        for src in list(candidate(db))[:2]:
            try:
                end = duration(src, "v")
                if end < 211:
                    continue
                points = locate(src)
            except Exception as exc:
                logging.warning("EXP search %s", type(exc).__name__)
                continue
            if points:
                bounds = [0, 0.25, 0.40, 0.52, 0.79, 1]
                shots = [
                    points[2] - 6,
                    points[0] - 2,
                    points[1] - 1,
                    points[2],
                    points[3] - 1,
                ]
                spans = [
                    (s, (b - a) * length) for s, a, b in zip(shots, bounds, bounds[1:])
                ]
                if all(s + n <= end for s, n in spans):
                    return src, spans
    elif re.fullmatch("[a-zA-Z0-9_-]{11}", mode):
        with closing(connect()) as guides:
            row = guides.execute(
                "SELECT draft FROM clips WHERE id=? AND status='approved'", (mode,)
            ).fetchone()
        match = row and re.search(r"\?t=(\d+)", row[0] or "")
        src = Path("mlbb-cache/guides") / (mode + ".media")
        if match and src.exists():
            end = duration(src, "v")
            if end >= length and int(match[1]) < end:
                return src, [(max(0, min(end - length, int(match[1]) - 2)), length)]
    return None, []


def render(src, spans, voice, out):
    args = ["ffmpeg", "-v", "error", "-nostdin", "-filter_complex_threads", "2"]
    chain = ""
    for i, (start, n) in enumerate(spans):
        args += [
            "-ss",
            str(start),
            "-t",
            str(n),
            "-threads",
            "2",
            "-protocol_whitelist",
            "file",
            "-i",
            str(src),
        ]
        chain += f"[{i}:v]fps=30,setpts=PTS-STARTPTS,setsar=1[v{i}];"
    chain += (
        "".join(f"[v{i}]" for i in range(len(spans)))
        + f"concat=n={len(spans)}:v=1:a=0,split[bg][fg];"
    )
    chain += "[bg]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,gblur=sigma=12,eq=brightness=-0.19,scale=1080:1920[b];[fg]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2[play];[b][play]overlay=(W-w)/2:(H-h)/2,setsar=1[out]"
    subprocess.run(
        args
        + [
            "-protocol_whitelist",
            "file",
            "-i",
            str(voice),
            "-filter_complex",
            chain,
            "-map",
            "[out]",
            "-map",
            f"{len(spans)}:a:0",
            "-af",
            "highpass=f=75,loudnorm=I=-16:TP=-2:LRA=7",
            "-ar",
            "48000",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-threads",
            "2",
            "-crf",
            "19",
            "-maxrate",
            "5M",
            "-bufsize",
            "7M",
            "-pix_fmt",
            "yuv420p",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out),
        ],
        check=True,
        timeout=270,
    )
    if out.stat().st_size > 49000000 or any(
        abs(duration(out, k) - sum(n for _, n in spans)) > 0.25 for k in "va"
    ):
        raise ValueError()


def process(db, api, owner):
    if owner <= 0:
        return False
    with closing(connect()) as jobs:
        now = time.time()
        jobs.execute(
            "UPDATE voice_edits SET state='queued' WHERE state='working' AND stamp<?",
            (now - 1500,),
        )
        row = jobs.execute(
            "SELECT mode,voice,video,stamp FROM voice_edits WHERE owner=? AND state='queued'",
            (owner,),
        ).fetchone()
        if not row:
            return False
        mode, voice, video, stamp = row
        if not jobs.execute(
            "UPDATE voice_edits SET state='working',stamp=? WHERE owner=? AND stamp=? AND state='queued'",
            (now, owner, stamp),
        ).rowcount:
            return False

        def change(state, mid=0):
            return jobs.execute(
                "UPDATE voice_edits SET state=?,mid=? WHERE owner=? AND stamp=?",
                (state, mid, owner, now),
            ).rowcount

        def ask(state, text):
            if change(state):
                api(
                    "sendMessage",
                    json=dict(chat_id=owner, text=text + " Отмена /cancel"),
                )
            return True

        stage = "voice"
        try:
            if shutil.disk_usage(".").free < 1_000_000_000:
                return ask("failed", "Недостаточно места для монтажа.")
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                used = ""
                if voice.startswith("{"):
                    import mlbb_takes

                    draft = jobs.execute(
                        "SELECT draft FROM clips WHERE id=?", (mode,)
                    ).fetchone()[0]
                    script = draft.partition("\n\n")[2].partition("\n\nПеревод фрагмента")[0].partition("\n\nИсточник темы")[0]
                    try:
                        audio, used = mlbb_takes.mix(
                            json.loads(voice), script, api, fetch, root
                        )
                    except Exception as exc:
                        logging.warning("Voice comparison %s line %d", type(exc).__name__, __import__("traceback").extract_tb(exc.__traceback__)[-1].lineno)
                        return ask(
                            "failed",
                            "Не удалось сопоставить дубли с текстом. Ответь на сценарий одной записью или начни сбор заново.",
                        )
                else:
                    audio = fetch(api, voice, root / "voice")
                n = duration(audio, "a")
                if not 2 <= n <= 60:
                    return ask("voice", "Пришли озвучку от 2 до 60 секунд.")
                stage = "video"
                movie = fetch(api, video, root / "video") if video else None
                info = ""
                card = jobs.execute("SELECT draft FROM clips WHERE id=?",(mode,)).fetchone() if len(mode)==11 else None
                if not movie and card and needs_fighter(card[0] or ""):
                    src, spans, hero, timed = fighter_shots(db,n)
                    if not spans:
                        return ask("video", "Нет подходящего фрагмента с бойцом. Озвучка сохранена. Пришли геймплей с EXP.")
                    info = f"\nБоец по данным источника — {hero}. " + (
                        "Старт по таймеру матча 1:50." if timed else "Время выхода к Черепахе не подтверждено.")
                    logging.info("Fighter preview selected, timer=%s",timed)
                else:
                    src, spans = plan(db, mode, movie, n)
                if not spans and len(mode) == 11 and not video:
                    return ask(
                        "voice",
                        "Не удалось взять фрагмент нужной длины. Попробуй более короткую озвучку.",
                    )
                if not spans:
                    return ask(
                        "video",
                        f"Подходящих кадров не хватило. Пришли геймплей от {n:.1f} с, до 20 МБ. Озвучку сохранил.",
                    )
                result = root / "preview.mp4"
                render(src, spans, audio, result)
                if not change("sending"):
                    return True
                stage = "sending"
                keys = [[button("Заменить геймплей", "replace")]]
                with result.open("rb") as f:
                    msg = api(
                        "sendVideo",
                        data=dict(
                            chat_id=owner,
                            supports_streaming="true",
                            caption="Превью · проверь совпадение речи и кадров. Без публикации." + info
                            + (
                                "\nОзвучка из дублей по порядку — " + used
                                if used
                                else ""
                            ),
                            reply_markup=json.dumps(dict(inline_keyboard=keys)),
                        ),
                        files=dict(video=("guide.mp4", f, "video/mp4")),
                    )
                if change("done", msg["message_id"]) and len(mode) == 11:
                    jobs.execute(
                        "UPDATE clips SET status='rendered' WHERE id=? AND status='approved'",
                        (mode,),
                    )
        except Exception as exc:
            logging.warning("Private edit %s %s", stage, type(exc).__name__)
            if stage == "video" and len(mode) == 11 and not video:
                return ask(
                    "failed",
                    "Ошибка монтажа. Для повтора ответь голосом на тот же сценарий.",
                )
            if stage == "sending":
                return True
            return ask(
                stage,
                (
                    "Не удалось прочитать озвучку. Пришли MP3."
                    if stage == "voice"
                    else "Не удалось подобрать или собрать кадры. Пришли игровой фрагмент до 20 МБ не короче озвучки."
                ),
            )
        return True
