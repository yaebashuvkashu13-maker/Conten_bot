"""One hero per long-form YouTube recording. Never enqueue generic streams."""

import re
from datetime import date
import subprocess
import time

import cv2
import numpy as np
from yt_dlp import YoutubeDL
from mlbb_kill_banner import classify_banner_text
from metro_mix import render

# Closed list: fighters, marksmen and assassins only. Never expand via search tags.
POOL = (
    "Argus",
    "Alucard",
    "Moskov",
    "Hanabi",
    "Hayabusa",
    "Ling",
    "Fanny",
    "Lancelot",
    "Gusion",
    "Miya",
)
BLOCK = re.compile(
    r"\b(?:tank\w*|support\w*|roam\w*|танк\w*|саппорт\w*|franco|johnson|tigreal|mathilda|floryn|angela|estes|diggie|atlas|edith|fredrinn|hylos|grock|khufra|akai|gatotkaca|lolita|minotaur|belerick|carmilla|baxia|chip|rafaela|kaja|faramis|khaleed|chou|compilation|montage|reaction|shorts|vs|highlights|spectator|mpl|guide|tutorial)\b",
    re.I,
)


def hero(title):
    title = title.replace("_", " ")
    if BLOCK.search(title) or not re.search(
        r"\b(?:mlbb|mobile legends?|mobilelegends\w*|млбб)\b", title, re.I
    ):
        return None
    names = [h for h in POOL if re.search(r"\b" + h + r"\b", title, re.I)]
    return names[0] if len(names) == 1 else None


def recent(info):
    raw = info.get("upload_date")
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{8}", raw):
        return False
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:])) >= date(2026, 1, 1)
    except ValueError:
        return False


def blocked(info):
    for field in ("uploader_id", "uploader_url", "channel_url", "channel", "uploader"):
        value = str(info.get(field) or "").casefold().split("?")[0].rstrip("/")
        if re.sub(r"[^a-z0-9]", "", value.split("/")[-1]) == "gameplayproplayer":
            return True
    return False


def has_handle(info):
    return any(re.search(r"(?:^|/)@[^/]+", str(info.get(k) or ""))
               for k in ("uploader_id", "uploader_url", "channel_url"))


def verify_date(db, key, info):
    if not info or info.get("id") != key or not recent(info) or blocked(info) or not has_handle(info):
        return False
    with db:
        db.execute(
            "INSERT OR REPLACE INTO ml_dates VALUES(?,?)", (key, info["upload_date"])
        )
    return True


def recheck(db, original, now):
    """Check legacy downloads and unsent material without downloading media again."""
    row = db.execute(
        """
        SELECT id,url,state FROM jobs WHERE platform='YouTube'
        AND (state='ready' OR (state IN ('done','failed') AND id IN (SELECT source FROM pending)))
        AND id NOT IN (SELECT id FROM ml_dates) AND due<=?
        AND NOT EXISTS (SELECT 1 FROM pauses WHERE platform='YouTube' AND until>?)
        ORDER BY state='ready' DESC,rowid LIMIT 1
        """,
        (now, now),
    ).fetchone()
    if not row:
        return False
    key, url, state = row
    with db:
        db.execute(
            "UPDATE jobs SET due=?,error='date check' WHERE id=?", (now + 900, key)
        )
    with YoutubeDL(
        dict(
            quiet=True,
            noplaylist=True,
            skip_download=True,
            socket_timeout=20,
            retries=1,
        )
    ) as yt:
        info = yt.extract_info(url, download=False)
    if not info or info.get("id") != key or not info.get("upload_date"):
        return True
    if not blocked(info) and not has_handle(info):
        return True
    ok = verify_date(db, key, info)
    with db:
        db.execute(
            "UPDATE jobs SET state=?,due=0,error=? WHERE id=?",
            (state if ok else "skipped", "" if ok else ("channel blocked" if blocked(info) else "upload date"), key),
        )
    if not ok and state == "ready":
        original(key).unlink(missing_ok=True)
    return True


def eligible(info):
    return (
        not blocked(info)
        and not info.get("is_live")
        and info.get("live_status") not in ("is_live", "is_upcoming", "post_live")
        and 300 <= (info.get("duration") or 0) <= 14400
        and hero(info.get("title") or "")
    )


def discover(db, bot):
    if db.execute("SELECT count(*) FROM jobs WHERE state='new'").fetchone()[0] >= 60:
        return 90, "очередь заполнена"
    n = db.execute("SELECT value FROM ml_state WHERE name='turn'").fetchone()[0]
    with db:
        db.execute("UPDATE ml_state SET value=value+1 WHERE name='turn'")
    name = POOL[n % len(POOL)]
    term = ("savage", "maniac", "triple kill", "top global")[n // len(POOL) % 4]
    with YoutubeDL(
        dict(quiet=True, extract_flat=True, socket_timeout=20, retries=1)
    ) as yt:
        entries = yt.extract_info(
            f"ytsearch20:{name} MLBB {term} full gameplay after:2025-12-31",
            download=False,
        )["entries"]
    count = 0
    with db:
        for item in entries:
            if (
                not item
                or (item.get("upload_date") and not recent(item))
                or eligible(item) != name
                or not re.fullmatch(r"[\w-]{11}", item.get("id", ""))
            ):
                continue
            key = item["id"]
            count += db.execute(
                "INSERT OR IGNORE INTO jobs(id,platform,url) VALUES(?,'YouTube',?)",
                (key, "https://www.youtube.com/watch?v=" + key),
            ).rowcount
            db.execute("INSERT OR IGNORE INTO ml_heroes VALUES(?,?)", (key, name))
    return 40, f"{name} · добавлено {count}"


def streak(text):
    text = re.sub(r"[^а-яa-zё]", "", text.lower())
    if any(
        w in text
        for w in ("enemy", "враг", "враж", "противник", "legendary", "ultrakill")
    ):
        return 0
    hit = classify_banner_text(text)
    if hit and hit.label in ("triple", "maniac", "savage"):
        return hit.tier
    return 0


def ocr(rows):
    # Batch independently separated banner strips into one OCR invocation.
    sheet = np.vstack([r for _, r in rows])
    out = subprocess.check_output(
        ["tesseract", "stdin", "stdout", "-l", "eng+rus", "--psm", "11", "tsv"],
        input=cv2.imencode(".png", sheet)[1].tobytes(),
        stderr=subprocess.DEVNULL,
        timeout=25,
    )
    lines = [""] * len(rows)
    for line in out.decode(errors="ignore").splitlines()[1:]:
        cols = line.split("\t", 11)
        if len(cols) == 12 and cols[0] == "5":
            i = (int(cols[7]) + int(cols[9]) // 2) // rows[0][1].shape[0]
            if i < len(rows):
                lines[i] += " " + cols[-1]
    return [(t, streak(line)) for (t, _), line in zip(rows, lines) if streak(line)]


def banners(path, offset, span, pulse):
    # Top-center, below the permanent team score. Sample twice per second.
    data = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "3",
            "-filter_threads",
            "1",
            "-ss",
            str(offset),
            "-t",
            str(span),
            "-i",
            str(path),
            "-an",
            "-vf",
            "fps=2,scale=960:540,crop=400:116:280:32",
            "-pix_fmt",
            "bgr24",
            "-f",
            "rawvideo",
            "-",
        ],
        timeout=300,
    )
    if not data:
        raise ValueError("Missing frames")
    rows = []
    hits = []
    for i, f in enumerate(np.frombuffer(data, np.uint8).reshape(-1, 116, 400, 3)):
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        blue = cv2.countNonZero(cv2.inRange(hsv, (88, 72, 65), (132, 255, 255)))
        red = cv2.countNonZero(
            cv2.inRange(hsv, (0, 100, 95), (10, 255, 255))
        ) + cv2.countNonZero(cv2.inRange(hsv, (170, 100, 95), (179, 255, 255)))
        if blue < 350 or red > blue:
            continue
        gray = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        mask = cv2.inRange(gray, 158, 255)
        if max(np.count_nonzero(mask[:, 64:336], axis=1)) < 34:
            continue
        strip = cv2.resize(255 - mask, None, fx=1.5, fy=1.5)
        rows.append(
            (
                offset + (i + 0.5) / 2,
                cv2.copyMakeBorder(strip, 12, 12, 0, 0, cv2.BORDER_CONSTANT, value=255),
            )
        )
        if len(rows) == 12:
            hits.extend(ocr(rows))
            rows = []
            pulse()
    if rows:
        hits.extend(ocr(rows))
    return hits


def fights(hits):
    groups = []
    for t, tier in sorted(hits):
        if not groups or t - groups[-1][-1][0] > 9:
            groups.append([])
        groups[-1].append((t, tier))
    for group in groups:
        t, tier = max(group, key=lambda e: e[1])
        if group[-1][0] - group[0][0] <= 20:
            yield t, tier


def window(
    path, folder, settings, accept, offset, span, start, stop, last, pulse, **kwargs
):
    weights, pre, post = settings
    scenes = []
    for t, tier in fights(banners(path, offset, span, pulse)):
        if not start <= t < stop:
            continue
        length = min(24, 10 + 2 * (tier - 3) + pre + post)
        length = max(12.2, length)
        a = max(0, last + 1, min(t - length + post, offset + span - length))
        if a > t - 6 or a + length > offset + span + 0.01:
            continue
        x = [(tier - 4) * 0.5, 0.0, 0.0, 0.0]
        target = folder / f"ml{len(scenes)}.mp4"
        pulse()
        if render(path, target, a, length):
            scenes.append((a, a + length, x, target))
            last = a + length
    return scenes


def stats(db, roles):
    counts = dict(db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
    one = lambda sql: db.execute(sql).fetchone()[0]
    lines = [
        "Mobile Legends · 10 героев",
        f"В очереди {counts.get('new',0)} · загружено {counts.get('ready',0)} · обработано {counts.get('done',0)}",
        f"Сцен {one('SELECT coalesce(sum(found),0) FROM jobs')} · отправлено {one('SELECT count(*) FROM deliveries')} · оценок {one('SELECT count(*) FROM clips WHERE sent AND vote!=0')}",
    ]
    lines.extend(
        f"{roles[r]} · {note}"
        for r, note in db.execute("SELECT role,note FROM activity")
    )
    lines.extend(
        f"{p} · {reason}"
        for p, reason in db.execute(
            "SELECT platform,reason FROM pauses WHERE until>?", (time.time(),)
        )
    )
    return "\n".join(lines)
