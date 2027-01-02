"""One hero per long-form YouTube recording. Never enqueue generic streams."""

import re
from collections import OrderedDict
from pathlib import Path
import random
from datetime import date
import subprocess
import time

import cv2
import numpy as np
from yt_dlp import YoutubeDL
from mlbb_kill_banner import classify_banner_text
from metro_mix import render

import mlbb_ready as ready
from mlbb_counter import banner_side

POOL = ready.HEROES
EXCLUDED = set(ready.CFG["exclude"]) | (set(ready.CFG["heroes"]) - set(POOL))
NAME_MAP = {h.casefold(): h for h in POOL}
NAME_PATTERN = re.compile(
    r"\b(?:" + "|".join(map(re.escape, sorted(POOL, key=len, reverse=True))) + r")\b",
    re.I,
)
BLOCK = re.compile(
    r"\b(?:tank\w*|support\w*|roam\w*|танк\w*|саппорт\w*|franco|johnson|tigreal|floryn|angela|estes|diggie|atlas|edith|fredrinn|hylos|grock|khufra|akai|gatotkaca|lolita|minotaur|belerick|carmilla|baxia|chip|rafaela|kaja|faramis|compilation|montage|reaction|shorts|vs|highlights|spectator|mpl|guide|tutorial)\b",
    re.I,
)


def hero(title):
    title = title.replace("_", " ")
    title = re.sub(r"\byi[ -]?sun[ -]?shin\b", "Yi Sun-shin", title, flags=re.I)
    if any(re.search(r"\b" + re.escape(n) + r"\b", title, re.I) for n in EXCLUDED):
        return None
    if BLOCK.search(title) or not re.search(
        r"\b(?:mlbb|mobile legends?|mobilelegends\w*|млбб)\b", title, re.I
    ):
        return None
    names = list(
        dict.fromkeys(
            NAME_MAP[v.casefold()]
            for v in NAME_PATTERN.findall(title)
            if v.casefold() in NAME_MAP
        )
    )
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
    return any(
        re.search(r"(?:^|/)@[^/]+", str(info.get(k) or ""))
        for k in ("uploader_id", "uploader_url", "channel_url")
    )


def verify_date(db, key, info):
    if (
        not info
        or info.get("id") != key
        or not recent(info)
        or blocked(info)
        or not has_handle(info)
    ):
        return False
    with db:
        remember(db, key, info)
        remember_title(db, key, info.get("title"))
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
            (
                state if ok else "skipped",
                "" if ok else ("channel blocked" if blocked(info) else "upload date"),
                key,
            ),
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


def title_score(title):
    """Hints for ordering VODs only. Never establish an actual kill or rank."""
    import unicodedata

    text = (
        unicodedata.normalize("NFKC", title or "")
        .casefold()
        .replace("_", " ")
        .replace("ё", "е")
    )
    immortal = re.search(
        r"\b(?:mythic(?:al)?[\s-]*immortal|мифическ\w*[\s-]+бессмертн\w*)\b", text
    )
    stars = any(
        int(x) > 50
        for x in re.findall(
            r"(?<![\w.,])([0-9]{1,4})\s*\+?\s*(?:stars?\b|звезд\w*\b|bintang\b|[⭐★🌟])",
            text,
        )
    )
    streak = re.search(r"\b(?:savage|maniac|маньяк|беспощадн\w*)\b", text)
    return (4 if immortal else 3 if stars else 0) + (2 if streak else 0)


def remember_title(db, key, title):
    if ready.ACTIVE and title:
        db.execute(
            "INSERT OR REPLACE INTO ml_title_scores(id,points) VALUES(?,?)",
            (key, title_score(title)),
        )


def discover(db, bot):
    if ready.ACTIVE and (
        ready.count(db) >= ready.check_target(db)
        or db.execute(
            "SELECT 1 FROM pauses WHERE platform='YouTube' AND until>?", (time.time(),)
        ).fetchone()
    ):
        return 90, "пауза поиска"
    queued = sum(
        n
        for h, n in db.execute(
            "SELECT h.name,count(*) FROM jobs j JOIN ml_heroes h ON j.id=h.id WHERE state='new' AND j.due<=? GROUP BY h.name",
            (time.time(),),
        )
        if h in POOL
    )
    if queued >= 60:
        return 90, "очередь заполнена"
    n = db.execute("SELECT value FROM ml_state WHERE name='turn'").fetchone()[0]
    with db:
        db.execute("UPDATE ml_state SET value=value+1 WHERE name='turn'")
    name = pick_hero(db, n)
    broaden = ready.ACTIVE and ready.count(db) < ready.CFG["target"] and n % 3 == 2
    term = ("savage", "maniac", "triple kill", "top global")[n // len(POOL) % 4]
    if ready.ACTIVE:
        term = (
            "mythic immortal savage",
            "mythic immortal maniac",
            "mythic immortal",
            "100 stars",
            "savage",
            "maniac",
            "triple kill",
            "top global",
        )[n % 8]
    if broaden:
        term = ("ranked", "gameplay", "pro player")[(n // 3) % 3]
    try:
        with YoutubeDL(
            dict(quiet=True, extract_flat=True, socket_timeout=20, retries=1)
        ) as yt:
            entries = yt.extract_info(
                f"ytsearch20:{name} MLBB {term} full gameplay after:2025-12-31",
                download=False,
            )["entries"]
    except Exception as exc:
        if not ready.ACTIVE or "HTTP Error 403" not in str(exc):
            raise
        with db:
            db.execute(
                """INSERT INTO pauses VALUES('YouTube',?,'HTTP 403')
                ON CONFLICT(platform) DO UPDATE SET until=excluded.until,reason=excluded.reason
                WHERE pauses.until<excluded.until""",
                (time.time() + 600,),
            )
        return 60, "YouTube 403 · пауза 10 мин"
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
            remember_title(db, key, item.get("title"))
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
    if ready.ACTIVE and hit and hit.label == "double":
        return 2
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


# Analysis rotates among up to eight downloads. Keep only the last window
# per file, including negative scans. Never cache pixels or personal KDA.
_banner_windows = OrderedDict()


def banners(path, offset, span, pulse):
    if not ready.ACTIVE:
        return _scan_banners(path, offset, span, pulse)
    stat = Path(path).stat()
    key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    end = offset + span
    cursor = offset
    hits = []
    cached = _banner_windows.get(key)
    if cached:
        left, right, previous = cached
        # A partial last frame or different phase must never shift the 2 Hz grid.
        if (left <= offset < right and (2.0 * (offset - left)).is_integer()
                and (2.0 * (right - left)).is_integer() and right <= end):
            hits.extend((t, level) for t, level in previous if offset <= t < right)
            cursor = right
    while end - cursor > 0.001:
        pulse()
        step = min(end - cursor, 45)
        hits.extend(_scan_banners(path, cursor, step, pulse))
        cursor += step
    # Commit only after every decoder and OCR call succeeded.
    _banner_windows[key] = (offset, end, tuple(hits))
    _banner_windows.move_to_end(key)
    if len(_banner_windows) > 16:
        _banner_windows.popitem(last=False)
    return hits


def _scan_banners(path, offset, span, pulse):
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
        side = banner_side(hsv)
        if side == "red" or (side == "unknown" and (blue < 350 or red > blue)):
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
        if tier >= 3 and (ready.ACTIVE or group[-1][0] - group[0][0] <= 20):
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
        # Extend only the lead-in, preserving the original end and inter-scene gap.
        earlier = max(0, last + 1, a - 4)
        length += a - earlier
        a = earlier
        x = [(tier - 4) * 0.5, 0.0, 0.0, 0.0]
        target = folder / f"ml{len(scenes)}.mp4"
        pulse()
        if render(path, target, a, length, lead_in=4):
            scenes.append((a, a + length, x, target))
            last = a + length
    return scenes


def stats(db, roles):
    counts = dict(db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
    one = lambda sql: db.execute(sql).fetchone()[0]
    lines = [
        f"Mobile Legends · {len(POOL)} героев",
        f"В очереди {counts.get('new',0)} · загружено {counts.get('ready',0)} · обработано {counts.get('done',0)}",
        f"Сцен {one('SELECT coalesce(sum(found),0) FROM jobs')} · отправлено {one('SELECT count(*) FROM deliveries')} · оценок {one('SELECT count(*) FROM clips WHERE sent AND vote!=0')}",
    ]
    if ready.ACTIVE:
        lines.append(
            f"Готово {ready.count(db)}/{ready.CFG['target']} к {ready.CFG['ready_by']} МСК · новых на проверку {ready.unseen(db)}/{ready.CFG['review_limit']} /review_video · уже показано без решения {ready.awaiting(db)} · не подтверждена отправка {ready.count(db,'sending')}"
        )
        lines.append(ready.speed_stats(db))
        lines.append(ready.quality.summary(db))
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


def stocked(db):
    return db.execute(
        """SELECT coalesce(sum(n),0)>=40 FROM (
        SELECT (count(*)+2)/3 n FROM pending p JOIN jobs j ON j.id=p.source
        JOIN ml_dates d ON d.id=p.source AND d.uploaded>='20260101'
        WHERE p.source NOT IN (SELECT source FROM holds)
          AND p.source NOT IN (SELECT source FROM rejected_recordings)
        GROUP BY p.source HAVING count(*)>=3 OR j.state IN ('done','failed'))"""
    ).fetchone()[0]


def remember(db, key, info):
    db.execute(
        """CREATE TABLE IF NOT EXISTS ml_market(id TEXT PRIMARY KEY,author TEXT,hero TEXT,uploaded TEXT,views INTEGER,checked REAL)"""
    )
    name = hero(info.get("title") or "")
    if name:
        db.execute(
            "INSERT OR REPLACE INTO ml_market VALUES(?,?,?,?,?,?)",
            (
                key,
                str(info.get("uploader_id") or info.get("channel") or "")[:60],
                name,
                info["upload_date"],
                info.get("view_count"),
                time.time(),
            ),
        )


def pick_hero(db, n):
    # Legacy mode: half of searches are round-robin. Smoothed like rates and 24h views bias the others.
    default = POOL[n % len(POOL)]
    if ready.ACTIVE:
        # Seed priority heroes early, but keep exploration independent of feedback.
        order = sorted(POOL, key=lambda name: -ready.WEIGHTS.get(name, 1))
        if n % 3 == 0:
            return order[(n // 3) % len(order)]
        recent = [
            name
            for name, in db.execute(
                "SELECT h.name FROM batches b JOIN ml_heroes h ON h.id=b.source ORDER BY b.stamp DESC LIMIT 10"
            )
        ]
        stock = dict(
            db.execute(
                "SELECT hero,count(*) FROM ml_selection WHERE state='ready' GROUP BY hero"
            )
        )
        weights = [
            ready.WEIGHTS.get(h, 1) / (1 + stock.get(h, 0) + recent.count(h))
            for h in POOL
        ]
        return random.choices(POOL, weights)[0]
    if (n // len(POOL)) % 2 == 0:
        return default
    import math, sqlite3

    try:
        votes = db.execute(
            """SELECT h.name,count(*),sum(r.state!='skip') FROM reels r
            JOIN batches b ON b.first_id=r.id JOIN ml_heroes h ON h.id=b.source
            WHERE r.state!='new' AND b.stamp>? GROUP BY h.name""",
            (time.time() - 30 * 86400,),
        ).fetchall()
        weights = {name: 0.6 + (yes + 2) / (total + 5) for name, total, yes in votes}
        if (
            not ready.ACTIVE
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='ml_metrics'"
            ).fetchone()
        ):
            scores = db.execute(
                """SELECT h.name,avg(m.views) FROM ml_metrics m JOIN batches b ON b.first_id=m.id
                JOIN ml_heroes h ON h.id=b.source WHERE m.h=24 AND m.checked>? GROUP BY h.name HAVING count(*)>=3""",
                (time.time() - 30 * 86400,),
            ).fetchall()
            if len(scores) >= 2:
                baseline = 1 + sum(s for _, s in scores) / len(scores)
                for name, score in scores:
                    weights[name] = weights.get(name, 1) * min(
                        1.5, max(0.65, math.sqrt((1 + score) / baseline))
                    )
        for h in POOL:
            weights[h] = weights.get(h, 1) * ready.WEIGHTS.get(h, 1)
        return random.choices(POOL, [weights.get(h, 1) for h in POOL])[0]
    except sqlite3.OperationalError:
        return default
