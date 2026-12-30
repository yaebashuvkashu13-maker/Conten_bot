"""Owner-only, single pending input and persistent clip-specific work queue."""

import json
import logging
from pathlib import Path
import re
import subprocess
import tempfile
import time
import mlbb_ready as ready


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS trim_input(singleton INTEGER PRIMARY KEY,clip INTEGER,msg INTEGER,action TEXT,prompt INTEGER,expires REAL);
    CREATE TABLE IF NOT EXISTS trim_work(clip INTEGER PRIMARY KEY,msg INTEGER,action TEXT,seconds REAL,a REAL,b REAL,previous TEXT,phase TEXT);
    """)


def bounds(action, a, b, n):
    if action == "late":
        a -= n
    elif action == "early":
        a += n
    elif action == "tail":
        b += n
    elif action == "short":
        b -= n
    else:
        raise ValueError
    if n <= 0 or a < 0 or not 1 <= round(b - a, 6) <= 55:
        raise ValueError
    return round(a, 6), round(b, 6)


def current(db, k, mid):
    return db.execute(
        """SELECT s.start,s.end,r.state FROM reels r JOIN ml_selection s ON s.clip_id=r.id
        WHERE r.id=? AND r.msg=? AND r.state IN ('new','liked') AND r.slot IS NULL AND s.state='sent'
        AND r.id NOT IN (SELECT id FROM vk_queue) AND r.id NOT IN (SELECT id FROM tiktok_queue)""",
        (k, mid),
    ).fetchone()


def handle(db, bot, update, owner):
    q = update.get("callback_query", {})
    msg = q.get("message", update.get("message", {}))
    if (
        owner <= 0
        or msg.get("chat", {}).get("id") != owner
        or (q or msg).get("from", {}).get("id") != owner
    ):
        return False

    def advance():
        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"] + 1,))

    def tell(text, **kwargs):
        return bot.api("sendMessage", json=dict(chat_id=owner, text=text, **kwargs))

    if q:
        m = re.fullmatch(r"(early|late|short|tail):(\d{1,15})", q.get("data", ""))
        if not m:
            return False
        action, k = m.groups()
        mid = msg["message_id"]
        row = current(db, k, mid)
        with db:
            advance()
            db.execute("DELETE FROM trim_input")
        bot.api(
            "answerCallbackQuery",
            json=dict(
                callback_query_id=q["id"],
                text=(
                    "Укажи секунды"
                    if row
                    else "Правки доступны только для одиночных роликов до публикации и постановки в очередь"
                ),
            ),
        )
        if row:
            a, b, _ = row
            prompt = tell(
                f"{bot.ACTIONS[action]} · ролик №{k} ({b-a:.2f} с). На сколько секунд? Введи число, например 3 или 1,5. Отмена — /cancel",
                reply_to_message_id=mid,
                reply_markup={
                    "force_reply": True,
                    "input_field_placeholder": "Секунды",
                },
            )
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO trim_input VALUES(1,?,?,?,?,?)",
                    (k, mid, action, prompt["message_id"], time.time() + 600),
                )
        return True
    text = msg.get("text", "").strip()
    if not text:
        return False
    pending = db.execute(
        "SELECT clip,msg,action,prompt,expires FROM trim_input"
    ).fetchone()
    if not pending:
        return False
    k, mid, action, prompt, expires = pending
    reply = msg.get("reply_to_message", {}).get("message_id")
    if reply and reply != prompt:
        return False
    if not reply and text != "/cancel" and not re.fullmatch(r"[+\d., -]+", text):
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        advance()
        row = current(db, k, mid)
        if text == "/cancel" or time.time() > expires or not row:
            db.execute("DELETE FROM trim_input")
            note = (
                "Правка отменена."
                if text == "/cancel"
                else "Запрос устарел. Открой «Правки» заново."
            )
        else:
            try:
                if not re.fullmatch(r"\d{1,3}(?:[.,]\d{1,2})?", text):
                    raise ValueError
                n = float(text.replace(",", "."))
                a, b = bounds(action, row[0], row[1], n)
            except ValueError:
                note = "Введи положительное число секунд. Итоговая длина от 1 до 55 с, начало в пределах записи. Отмена — /cancel."
            else:
                db.execute(
                    "INSERT INTO trim_work VALUES(?,?,?,?,?,?,?,'pending')",
                    (k, mid, action, n, a, b, row[2]),
                )
                db.execute("UPDATE reels SET state='editing' WHERE id=?", (k,))
                db.execute("DELETE FROM trim_input")
                note = f"Ролик №{k} · {bot.ACTIONS[action]} на {n:g} с. Готовлю новую версию."
    tell(note)
    return True


def render(src, start, duration, out, preview):
    if (
        start < 0
        or start + duration > float(ready.mix.probe(src)["format"]["duration"]) + 0.07
    ):
        raise ValueError("outside recording")
    rate = min(16000, int(350000 / duration))
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(src),
            "-t",
            str(duration),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            "scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1",
            "-c:v",
            "libx264",
            "-threads",
            "3",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-crf",
            "16",
            "-maxrate",
            f"{rate}k",
            "-bufsize",
            f"{rate}k",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out),
        ],
        timeout=360,
        check=True,
    )
    ready.mix.make_preview(out, preview)
    for path in (out, preview):
        streams = ready.mix.probe(path)["streams"]
        if (
            not 0 < path.stat().st_size < 49_000_000
            or len(streams) != 2
            or any(abs(float(s["duration"]) - duration) > 0.12 for s in streams)
        ):
            raise ValueError("invalid render")


def process(db, bot, owner):
    job = db.execute(
        """SELECT w.clip,w.msg,w.action,w.seconds,w.a,w.b,w.previous,w.phase,s.uid,s.source,s.hero,s.start,s.end,r.title
        FROM trim_work w JOIN reels r ON r.id=w.clip JOIN ml_selection s ON s.clip_id=w.clip
        WHERE r.state='editing' ORDER BY w.rowid LIMIT 1"""
    ).fetchone()
    if not job:
        return False
    k, mid, action, n, a, b, previous, phase, uid, key, hero, old_a, old_b, title = job
    master = bot.OUT / f"{k}.mp4"
    staged = bot.OUT / f".edit-{k}.mp4"
    preview = bot.OUT / f".edit-{k}.preview.mp4"
    try:
        if phase == "pending":
            if not ready.room():
                raise OSError("disk")
            if db.execute(
                "SELECT 1 FROM ml_selection WHERE source=? AND start=? AND uid!=?",
                (key, a, uid),
            ).fetchone():
                raise ValueError("overlap")
            with tempfile.TemporaryDirectory(dir=bot.OUT) as tmp:
                folder = Path(tmp)
                rendered=False
                if a >= old_a and b <= old_b and master.exists():
                    src, start = master, a - old_a
                else:
                    if db.execute("SELECT source FROM rejected_recordings WHERE source=? UNION SELECT source FROM holds WHERE source=?", (key,key)).fetchone():
                        raise ValueError("blocked")
                    cached=ready.local_handle(uid,a,b)
                    if cached:
                        try:
                            render(*cached,b-a,staged,preview)
                        except (ValueError,OSError,subprocess.SubprocessError):
                            pass
                        else:
                            rendered=True
                    if not rendered:
                        src, start = ready.recut_source(db, key, hero, folder), a
                if not rendered:
                    render(src, start, b - a, staged, preview)
                with db:
                    db.execute("UPDATE trim_work SET phase='upload' WHERE clip=?", (k,))
            phase = "upload"
        if phase == "upload":
            keyboard = [
                [
                    dict(text=bot.ACTIONS[x], callback_data=f"{x}:{k}")
                    for x in ("yes", "no", "why")
                ],
                ready.bots_row(uid),
                bot.choices(k, previous),
                bot.download_row(k),
            ]
            caption = f"Превью · файл 1080p ↓\n{title} • {b-a:.2f} с\n✂️ {bot.ACTIONS[action]} на {n:g} с\nhttps://youtu.be/{key}?t={int(a)}"
            if not preview.exists():
                ready.mix.make_preview(staged, preview)
            with preview.open("rb") as stream:
                bot.api(
                    "editMessageMedia",
                    data=dict(
                        chat_id=owner,
                        message_id=mid,
                        media=json.dumps(
                            dict(
                                type="video",
                                media="attach://clip",
                                caption=caption,
                                supports_streaming=True,
                            )
                        ),
                        reply_markup=json.dumps(dict(inline_keyboard=keyboard)),
                    ),
                    files={"clip": stream},
                )
            with db:
                db.execute("UPDATE trim_work SET phase='replace' WHERE clip=?", (k,))
            phase = "replace"
        with db:
            db.execute("BEGIN IMMEDIATE")
            ready.quality.log_edit(db,uid,action,old_a,old_b,a,b)
            db.execute("UPDATE ml_selection SET start=?,end=? WHERE uid=?", (a, b, uid))
            db.execute("UPDATE clips SET start=?,end=? WHERE id=?", (a, b, k))
            db.execute("UPDATE video_length SET seconds=? WHERE id=?", (b - a, k))
            db.execute("UPDATE reels SET state=? WHERE id=?", (previous, k))
            db.execute("DELETE FROM trim_work WHERE clip=?", (k,))
            if staged.exists():
                staged.replace(master)
            elif not master.exists():
                raise OSError("missing master")
        note = f"Готово. Ролик №{k} заменён, длина {b-a:.2f} с."
    except Exception as exc:
        logging.warning("MLBB manual edit %s", type(exc).__name__)
        if phase == "replace":
            raise
        staged.unlink(missing_ok=True)
        with db:
            db.execute("UPDATE reels SET state=? WHERE id=?", (previous, k))
            db.execute("DELETE FROM trim_work WHERE clip=?", (k,))
        if type(exc).__name__=="DownloadError":
            why="Не удалось скачать исходник с YouTube. Попробуй позже."
        elif str(exc)=="outside recording":
            why="Запрошенный отрезок выходит за границы записи."
        elif phase=="upload":
            why="Telegram не подтвердил замену превью."
        elif str(exc)=="disk":
            why="На сервере недостаточно места."
        else:
            why="Не удалось подготовить новую версию."
        note = f"Ролик №{k}. {why} Прежний MP4 сохранён."
    preview.unlink(missing_ok=True)
    bot.api("sendMessage", json=dict(chat_id=owner, text=note, reply_to_message_id=mid))
    return True
