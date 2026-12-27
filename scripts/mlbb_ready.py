"""One analysis writer, persistent staged masters and previews, one delivery worker."""

import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import time
from zoneinfo import ZoneInfo
import cv2
import numpy as np
import metro_mix as mix
from mlbb_counter import inspect

CFG = json.loads(
    Path(
        os.environ.get("MLBB_POOL_FILE", Path(__file__).with_name("mlbb_pool.json"))
    ).read_text()
)
ACTIVE = CFG["active"] is True
HEROES = tuple(
    n
    for n, roles in CFG["heroes"].items()
    if "Assassin" in roles and n not in CFG["exclude"]
)
WEIGHTS = CFG["weights"]
ROOT = Path("mlbb-ready-v2")
MSK = ZoneInfo("Europe/Moscow")
DEADLINE = dt.time.fromisoformat(CFG["ready_by"])
if (
    not HEROES
    or not 1 <= CFG["target"] <= CFG["capacity"] <= 200
    or any(WEIGHTS.get(h, 1) <= 0 for h in HEROES)
):
    raise ValueError("Invalid MLBB pool or reserve")


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS ml_shown(uid TEXT PRIMARY KEY,stamp REAL,msg INTEGER);
    CREATE TABLE IF NOT EXISTS ml_selection(
      uid TEXT PRIMARY KEY, source TEXT, hero TEXT, start REAL, end REAL, tier INTEGER,
      state TEXT, score INTEGER, reason TEXT, fingerprint TEXT, created REAL,
      clip_id INTEGER, version TEXT DEFAULT 'kda-v2', UNIQUE(source,start));
    CREATE INDEX IF NOT EXISTS ml_selection_state ON ml_selection(state,score);
    CREATE TABLE IF NOT EXISTS ml_evidence(
      source TEXT,event REAL,tier INTEGER,details TEXT,PRIMARY KEY(source,event));
    CREATE TABLE IF NOT EXISTS ml_reserve_day(day TEXT PRIMARY KEY, ready INTEGER,target INTEGER);
    """)


def files(uid):
    return ROOT / (uid + ".mp4"), ROOT / (uid + ".preview.mp4")


def count(db, state="ready"):
    return db.execute(
        "SELECT count(*) FROM ml_selection WHERE state=?", (state,)
    ).fetchone()[0]


def check_target(db, now=None):
    now = now or dt.datetime.now(MSK)
    n = count(db)
    if now.time() >= DEADLINE:
        with db:
            if (
                db.execute(
                    "INSERT OR IGNORE INTO ml_reserve_day VALUES(?,?,?)",
                    (str(now.date()), n, CFG["target"]),
                ).rowcount
                and n < CFG["target"]
            ):
                logging.warning(
                    "MLBB reserve shortfall at first check after deadline: %s/%s",
                    n,
                    CFG["target"],
                )
    next_due = dt.datetime.combine(now.date(), DEADLINE, MSK)
    if now >= next_due:
        next_due += dt.timedelta(days=1)
    return (
        CFG["capacity"] if (next_due - now).total_seconds() < 10800 else CFG["target"]
    )


def room():
    return shutil.disk_usage(".").free > CFG["min_free_gb"] * 10**9


def cleanup(db):
    ROOT.mkdir(exist_ok=True)
    live = set()
    for uid, state, source, hero in db.execute(
        "SELECT uid,state,source,hero FROM ml_selection WHERE state IN ('ready','review','sending')"
    ).fetchall():
        paths = files(uid)
        if state != "sending" and (
            hero not in HEROES
            or not all(p.is_file() for p in paths)
            or db.execute(
                "SELECT 1 FROM rejected_recordings WHERE source=?", (source,)
            ).fetchone()
        ):
            with db:
                db.execute(
                    "UPDATE ml_selection SET state='invalid' WHERE uid=? AND state=?",
                    (uid, state),
                )
        else:
            live.update(paths)
    for p in ROOT.glob("*.mp4"):
        try:
            if p not in live and time.time() - p.stat().st_mtime > 3600:
                p.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def choose(db):
    recent = [
        r[0]
        for r in db.execute(
            "SELECT h.name FROM batches b JOIN ml_heroes h ON h.id=b.source ORDER BY b.stamp DESC LIMIT 10"
        )
    ]
    rows = db.execute(
        """SELECT uid,source,hero,start,end,tier,score,reason FROM ml_selection
      WHERE state='ready' AND source NOT IN (SELECT source FROM holds)
      AND source NOT IN (SELECT source FROM rejected_recordings)
      AND source IN (SELECT id FROM ml_dates WHERE uploaded>='20260101')
      ORDER BY created"""
    ).fetchall()
    rows = [r for r in rows if r[2] in HEROES and all(p.is_file() for p in files(r[0]))]
    if not rows:
        return None
    if recent:
        rows = [r for r in rows if r[2] != recent[0]] or rows
    return max(
        rows, key=lambda r: r[6] + 5 * WEIGHTS.get(r[2], 1) - 10 * recent.count(r[2])
    )


def fingerprint(frames):
    values = []
    for f in frames:
        a = cv2.resize(f, (9, 8), interpolation=cv2.INTER_AREA)
        values.append(np.packbits(a[:, 1:] > a[:, :-1]).tobytes().hex())
    return "".join(values)


def similar(a, b):
    if not a or not b or len(a) != len(b):
        return False
    return (int(a, 16) ^ int(b, 16)).bit_count() <= len(a) * 0.35


def score(tier, times, motion, height, coverage):
    span = times[-1] - times[0] if times else 99
    parts = {
        "серия": tier * 9,
        "темп": round(max(0, 18 - span)),
        "динамика": min(13, int(np.median(motion) * 0.8)),
        "старт": min(8, int(np.mean(motion[:6]) * 0.6)),
        "исходник": (
            12
            if height >= 1440
            else 10 if height >= 1080 else 6 if height >= 720 else 0
        ),
        "OCR": round(4 * coverage),
        "паузы": -round(12 * np.mean(np.array(motion) < 3)),
    }
    return min(100, max(0, sum(parts.values()))), ", ".join(
        f"{k} {v:+}" for k, v in parts.items()
    )


def frames_present(path, start, changes, times, thumbs, source):
    # Compare each confirmed kill against the same instant in the encoded master.
    cap = cv2.VideoCapture(str(path))
    try:
        for t in changes:
            cap.set(cv2.CAP_PROP_POS_MSEC, (t - start) * 1000)
            ok, frame = cap.read()
            if not ok:
                return False
            h, w = frame.shape[:2]
            fh = min(h, round(w * source["height"] / source["width"]))
            top = (h - fh) // 2
            gray = cv2.cvtColor(
                cv2.resize(frame[top : top + fh], (1280, 720)), cv2.COLOR_BGR2GRAY
            )
            thumb = cv2.resize(
                gray[100:620, 180:1100], (48, 27), interpolation=cv2.INTER_AREA
            )
            ref = thumbs[min(range(len(times)), key=lambda i: abs(times[i] - t))]
            if cv2.absdiff(thumb, ref).mean() > 26:
                return False
        return True
    finally:
        cap.release()


def prepare(
    db,
    key,
    path,
    offset,
    span,
    start,
    stop,
    last,
    pulse,
    banners,
    fights,
    checkpoint=False,
):
    """No mutation of the legacy pending queue. Checkpoint each candidate independently."""
    hero = db.execute("SELECT name FROM ml_heroes WHERE id=?", (key,)).fetchone()
    if not hero or hero[0] not in HEROES:
        return (0, last, stop) if checkpoint else (0, last)
    source = next(v for v in mix.probe(path)["streams"] if v["codec_type"] == "video")
    height = source["height"]
    ROOT.mkdir(exist_ok=True)
    added = 0
    for event, tier in fights(banners(path, offset, span, pulse)):
        if not start <= event < stop:
            continue
        if not room() or count(db) >= CFG["capacity"]:
            stop = event
            break
        if db.execute(
            "SELECT 1 FROM ml_evidence WHERE source=? AND event=?", (key, event)
        ).fetchone():
            continue
        evidence, ts, motion, thumbs, reads = inspect(path, event, tier, pulse)
        state = evidence.state
        first = (
            evidence.times[0]
            if evidence.times
            else max(0, event - (41 if tier >= 4 else 9 * (tier - 1) + 2))
        )
        a = max(0, last + 1, first - 4)
        b = min(
            max(event, evidence.times[-1] if evidence.times else event) + 5,
            offset + span,
        )
        a = max(0, last + 1, min(a, b - 12.4))
        reason = evidence.reason
        if state == "review" and a > max(0, first - 4):
            a = max(0, first - 4)
        if b - a > 55 or b - a < 12 or a > max(0, first - 4) + 0.01 or b - event < 2:
            state, reason = "reject", "недостаточно контекста"
        if state != "reject":
            motion = [m for t, m in zip(ts, motion) if a < t < b]
            if not motion:
                raise ValueError("Missing KDA frames")
            points, why = score(
                tier, evidence.times, motion, height, evidence.confidence
            )
            sig = fingerprint(
                [
                    thumbs[min(range(len(ts)), key=lambda i: abs(ts[i] - event - j))]
                    for j in (-3, -1, 1)
                ]
            )
            if (
                any(
                    similar(sig, r[0])
                    for r in db.execute(
                        "SELECT fingerprint FROM ml_selection WHERE fingerprint IS NOT NULL"
                    )
                )
                or db.execute(
                    """SELECT 1 FROM clips c JOIN batches b ON c.id IN (b.first_id,b.second_id,b.third_id)
                   WHERE b.source=? AND c.sent=1 AND c.start<? AND c.end>?""",
                    (key, b, a),
                ).fetchone()
            ):
                state, reason = "reject", "повтор"
            elif height < 720 or (state == "ready" and points < CFG["min_score"]):
                state, reason = "reject", "порог качества"
            elif state == "review" and count(db, "review") >= CFG["review_limit"]:
                state, reason = "deferred", "лимит проверки"
        details = dict(
            state=state,
            reason=reason,
            layout=evidence.layout,
            coverage=evidence.confidence,
            changes=evidence.times,
            ts=ts,
            kda=reads,
        )
        if state in ("ready", "review"):
            uid = hashlib.sha256(f"{key}:{event}".encode()).hexdigest()[:24]
            full, preview = files(uid)
            pulse()
            if not mix.render(path, full, a, b - a, lead_in=4, long_series=True):
                raise ValueError("bad MLBB cut")
            if full.stat().st_size > 49_000_000:
                temp = full.with_suffix(".limited.mp4")
                mix.join([full], temp, flexible=True, long_series=True)
                temp.replace(full)
            if not 0 < full.stat().st_size <= 49_000_000:
                raise ValueError("bad master size")
            if state == "ready" and not frames_present(
                full, a, evidence.times, ts, thumbs, source
            ):
                state = "review"
                reason = "Кадры серии требуют проверки после монтажа"
                details.update(state=state, reason=reason)
                if count(db, "review") >= CFG["review_limit"]:
                    details["state"] = "deferred"
                    with db:
                        db.execute(
                            "INSERT INTO ml_evidence VALUES(?,?,?,?)",
                            (key, event, tier, json.dumps(details)),
                        )
                    continue
            pulse()
            mix.make_preview(full, preview)
            if not 0 < preview.stat().st_size < 49_000_000:
                raise ValueError("bad MLBB preview")
            for output in (full, preview):
                info = mix.probe(output)
                if abs(float(info["format"]["duration"]) - (b - a)) > 0.35:
                    raise ValueError("truncated MLBB series")
            with db:
                db.execute(
                    """INSERT INTO ml_selection(uid,source,hero,start,end,tier,state,score,reason,fingerprint,created)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        uid,
                        key,
                        hero[0],
                        a,
                        b,
                        tier,
                        state,
                        points,
                        reason + " · " + why,
                        sig,
                        time.time(),
                    ),
                )
                db.execute(
                    "INSERT INTO ml_evidence VALUES(?,?,?,?)",
                    (key, event, tier, json.dumps(details)),
                )
            last = b
            added += state == "ready"
        else:
            with db:
                db.execute(
                    "INSERT INTO ml_evidence VALUES(?,?,?,?)",
                    (key, event, tier, json.dumps(details)),
                )
    return (added, last, stop) if checkpoint else (added, last)


def offered(db):
    return db.execute(
        """SELECT (SELECT count(*) FROM reels)+count(*) FROM ml_shown h
        JOIN ml_selection s ON s.uid=h.uid WHERE h.msg IS NOT NULL AND s.state!='sent'"""
    ).fetchone()[0]


def remaining(db):
    goal = db.execute("SELECT target FROM video_requests WHERE id=1").fetchone()
    return max(0, goal[0] - offered(db)) if goal else 0


def send_review(db, api, owner, *, batch=False):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if batch and not remaining(db):
            return False
        recent = [
            h
            for h, in db.execute(
                """SELECT hero FROM ml_selection JOIN ml_shown USING(uid)
            WHERE msg IS NOT NULL ORDER BY stamp DESC LIMIT 10"""
            )
        ]
        rows = db.execute(
            """SELECT uid,hero,tier,reason,score FROM ml_selection WHERE state='review'
            AND uid NOT IN (SELECT uid FROM ml_shown)
            AND source NOT IN (SELECT source FROM holds)
            AND source NOT IN (SELECT source FROM rejected_recordings)
            AND source IN (SELECT id FROM ml_dates WHERE uploaded>='20260101')
            ORDER BY created DESC"""
        ).fetchall()
        rows = [
            r for r in rows if r[1] in HEROES and all(p.is_file() for p in files(r[0]))
        ]
        if not rows:
            if not batch:
                api(
                    "sendMessage",
                    json=dict(
                        chat_id=owner,
                        text="Новых спорных сцен пока нет. Проверь ранее присланные сообщения.",
                    ),
                )
            return False
        if recent:
            rows = [r for r in rows if r[1] != recent[0]] or rows
        uid, hero, tier, why, _ = max(
            rows, key=lambda r: r[4] - 10 * recent.count(r[1])
        )
        db.execute("INSERT INTO ml_shown VALUES(?,?,NULL)", (uid, time.time()))
        number = f"{11-remaining(db)}/10 · " if batch else ""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ml_ai'").fetchone():
        note = db.execute(
            "SELECT answer FROM ml_ai WHERE kind='video' AND ref=?", (uid,)
        ).fetchone()
        if note:
            why += "\nQwen · мнение по трём кадрам\n" + note[0][:400]
    with files(uid)[1].open("rb") as f:
        result = api(
            "sendVideo",
            files={"video": f},
            data={
                "chat_id": owner,
                "caption": f"{number}Проверка · {hero} · серия {tier}? {why}",
                "reply_markup": json.dumps(
                    {
                        "inline_keyboard": [
                            [
                                {"text": t, "callback_data": f"kda:{a}:{uid}"}
                                for t, a in [
                                    ("Подтверждаю", "yes"),
                                    ("Отклонить", "no"),
                                ]
                            ]
                        ]
                    }
                ),
            },
        )

    with db:
        db.execute("UPDATE ml_shown SET msg=? WHERE uid=?", (result["message_id"], uid))
    return True


def decide(db, data):
    _, action, uid = data.split(":")
    if action not in ("yes", "no"):
        return "Недоступно"
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action == "yes" and count(db) >= CFG["capacity"]:
            return "Очередь заполнена"
        changed = db.execute(
            "UPDATE ml_selection SET state=?,reason='Ручная проверка · '||reason WHERE uid=? AND state='review'",
            ("ready" if action == "yes" else "rejected", uid),
        ).rowcount
    return "Решение сохранено" if changed else "Уже обработано"


def deliver(db, bot, owner):
    if not room():
        return False
    row = db.execute(
        """SELECT uid,source,hero,start,end,tier,score,reason,msg FROM ml_selection JOIN ml_shown USING(uid)
       WHERE state='ready' AND msg IS NOT NULL AND source NOT IN (SELECT source FROM rejected_recordings)
       AND source NOT IN (SELECT source FROM holds) ORDER BY stamp LIMIT 1"""
    ).fetchone()
    existing = None
    if row:
        existing = row[-1]
        row = row[:-1]
    else:
        if db.execute("SELECT 1 FROM video_requests WHERE id=1").fetchone():
            if not remaining(db):
                return False
        elif not bot.available(db):
            return False
        row = choose(db)
        if not row:
            return remaining(db) > 0 and send_review(db, bot.api, owner, batch=True)
    uid, source, hero, a, b, tier, score_value, reason = row
    full, preview = files(uid)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "UPDATE ml_selection SET state='sending' WHERE uid=? AND state='ready'",
            (uid,),
        ).rowcount:
            return False
        key = db.execute(
            "INSERT INTO clips(source,features,start,end) VALUES(?,?,?,?)",
            (str(full), json.dumps([(tier - 4) * 0.5, 0, 0, 0]), a, b),
        ).lastrowid
        db.execute("UPDATE ml_selection SET clip_id=? WHERE uid=?", (key, uid))
    title = (
        f"MLBB · {hero} · "
        + {2: "Double Kill", 3: "Triple Kill", 4: "Maniac", 5: "Savage"}[tier]
    )
    keyboard = [
        [
            dict(text=bot.ACTIONS[x], callback_data=f"{x}:{key}")
            for x in ("yes", "no", "why")
        ],
        bot.choices(key, "new"),
        bot.download_row(key),
    ]
    bot.OUT.mkdir(exist_ok=True)
    dest = bot.OUT / f"{key}.mp4"
    try:
        try:
            os.link(full, dest)
        except OSError:
            shutil.copyfile(full, dest)
        stream = preview.open("rb")
    except OSError:
        with db:
            db.execute("DELETE FROM clips WHERE id=? AND sent=0", (key,))
            db.execute(
                "UPDATE ml_selection SET state='ready',clip_id=NULL WHERE uid=?", (uid,)
            )
        raise
    # After the API call starts a timeout is ambiguous. Never retry blindly.
    with stream:
        if existing:
            bot.api(
                "editMessageReplyMarkup",
                json=dict(
                    chat_id=owner,
                    message_id=existing,
                    reply_markup={"inline_keyboard": keyboard},
                ),
            )
            r = {"message_id": existing}
        else:
            r = bot.api(
                "sendVideo",
                files={"video": stream},
                data={
                    "chat_id": owner,
                    "supports_streaming": "true",
                    "caption": f"Превью · файл 1080p ↓\n{title} • {b-a:.1f} с\n{score_value}/100 · {reason}\nhttps://youtu.be/{source}?t={int(a)}",
                    "reply_markup": json.dumps({"inline_keyboard": keyboard}),
                },
            )
    with db:
        db.execute("INSERT INTO video_length VALUES(?,?)", (key, b - a))
        db.execute(
            "INSERT INTO reels(id,msg,state,title) VALUES(?,?,'new',?)",
            (key, r["message_id"], title),
        )
        db.execute("UPDATE clips SET sent=1 WHERE id=?", (key,))
        stamp = time.time()
        db.execute("INSERT INTO deliveries VALUES(?)", (stamp,))
        db.execute("INSERT INTO batches VALUES(?,?,?,NULL,NULL)", (source, stamp, key))
        db.execute("UPDATE ml_selection SET state='sent' WHERE uid=?", (uid,))
    full.unlink(missing_ok=True)
    preview.unlink(missing_ok=True)
    return True
