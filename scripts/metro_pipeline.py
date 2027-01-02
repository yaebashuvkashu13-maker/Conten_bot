"""One consumer per stage. SQLite is the durable handoff between processes."""

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import requests
from yt_dlp import YoutubeDL
import metro_guard as guard
import metro_history as history
import metro_mix as mix
from pubg_metro_royale_gate import title_metro_hint, CLASSIC_MAP_RE

MLBB = os.getenv("HIGHLIGHT_GAME") == "mlbb"
if MLBB:
    import mlbb_mode

CACHE = Path("mlbb-cache" if MLBB else "metro-cache")
QUEUE = Path("mlbb-queue" if MLBB else "metro-queue")
ARCHIVE = Path("archive-inbox")
GB = 10**9
LIMIT = (16 if MLBB else 40) * GB
MAX_FILE = 12 * GB
STEP = 240
ROLES = {
    "search": "Поиск",
    "download": "Загрузка",
    "analysis": "Анализ",
    "delivery": "Отправка",
}
VIDEOS = {
    "YouTube": r"(?:www\.)?(?:youtube\.com/(?:watch\?v=|live/)|youtu\.be/)([\w-]{11})",
    "Twitch": r"(?:www\.)?twitch\.tv/videos/(\d+)",
    "VK": r"(?:vkvideo\.ru|vk\.com)/video(-?\d+_\d+)",
    "VKPlay": r"(?:vkplay\.live|live\.vk(?:video|play)\.ru)/[\w.-]+/record/([a-f\d-]+)",
    "Kick": r"(?:www\.)?kick\.com/[\w-]+/videos/([a-f\d-]{36})",
}
FEEDS = {
    "Twitch": r"(?:www\.)?twitch\.tv/[\w-]+/videos",
    "Kick": r"(?:www\.)?kick\.com/[\w-]+/videos",
    "VK": r"vkvideo\.ru/(?:@[\w.-]+(?:/all)?|playlist/-?\d+_-?\d+)",
    "YouTube": r"(?:www\.)?youtube\.com/@[\w.-]+/(?:streams|videos)",
}


def init(db):
    history.init(db)
    if MLBB:
        import mlbb_mode
        if mlbb_mode.ready.ACTIVE: mlbb_mode.ready.init(db)
    if MLBB:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS ml_title_scores(id TEXT PRIMARY KEY,points INTEGER);
        CREATE TABLE IF NOT EXISTS ml_dates(id TEXT PRIMARY KEY,uploaded TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ml_state(name TEXT PRIMARY KEY,value INTEGER);
        INSERT OR IGNORE INTO ml_state VALUES('turn',0);
        CREATE TABLE IF NOT EXISTS ml_heroes(id TEXT PRIMARY KEY,name TEXT);
        """)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,platform TEXT,url TEXT UNIQUE,
      state TEXT DEFAULT 'new',due REAL DEFAULT 0,attempts INTEGER DEFAULT 0,
      duration REAL DEFAULT 0,pos INTEGER DEFAULT 0,last_end REAL DEFAULT -1,
      found INTEGER DEFAULT 0,error TEXT DEFAULT '',priority INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS rotation(source TEXT PRIMARY KEY, dry INTEGER, resume REAL);
    CREATE TABLE IF NOT EXISTS feeds(url TEXT PRIMARY KEY,platform TEXT,due REAL DEFAULT 0,error TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS pauses(platform TEXT PRIMARY KEY,until REAL,reason TEXT);
    CREATE TABLE IF NOT EXISTS activity(role TEXT PRIMARY KEY,note TEXT,stamp REAL);
    CREATE TABLE IF NOT EXISTS batches(source TEXT,stamp REAL,first_id INTEGER PRIMARY KEY,second_id INTEGER,third_id INTEGER);
    CREATE VIEW IF NOT EXISTS rejected_recordings AS
      SELECT DISTINCT b.source FROM batches b
      JOIN clips x ON x.id=b.first_id JOIN clips y ON y.id=b.second_id JOIN clips z ON z.id=b.third_id
      WHERE x.vote=-1 AND y.vote=-1 AND z.vote=-1;
    CREATE TABLE IF NOT EXISTS holds(source TEXT PRIMARY KEY,reason TEXT);
    INSERT OR IGNORE INTO feeds(url,platform) VALUES('search','YouTube');
    """)
    if MLBB:
        # Legacy dates carried no author identity. Revalidate unsent sources once.
        with db:
            if db.execute("INSERT OR IGNORE INTO ml_state VALUES('channel_review_v1',1)").rowcount:
                db.execute("""DELETE FROM ml_dates WHERE id IN
                    (SELECT id FROM jobs WHERE platform='YouTube' AND
                    (state='ready' OR id IN (SELECT source FROM pending)))""")
    if os.getenv("VK_VIDEO_TOKEN"):
        with db:
            db.execute(
                "INSERT OR IGNORE INTO feeds(url,platform) VALUES('vksearch','VK')"
            )
    if os.getenv("TWITCH_CLIENT_ID") and os.getenv("TWITCH_CLIENT_SECRET"):
        with db:
            db.execute(
                "INSERT OR IGNORE INTO feeds(url,platform) VALUES('helix','Twitch')"
            )


def parse(url, patterns):
    for platform, pattern in patterns.items():
        m = re.fullmatch("https://" + pattern + r"/?", url)
        if m:
            return platform, m
    return None, None


def twitch_channel(value):
    match = re.fullmatch(
        r"(?:(?:https://)?(?:m\.|www\.)?twitch\.tv/|@?)([a-z0-9_]{3,25})(?:/(?:home|videos))?/?(?:[?#][^\s]*)?",
        value.strip(),
        re.ASCII | re.I,
    )
    if not match or match[1].lower() in {
        "videos",
        "directory",
        "settings",
        "downloads",
        "search",
        "home",
    }:
        return None
    return "https://www.twitch.tv/" + match[1].lower() + "/videos"


def import_channels(db, text):
    items = [s.strip() for s in text.splitlines() if s.strip()]
    urls = [twitch_channel(s) for s in items]
    added = 0
    with db:
        for url in dict.fromkeys(urls):
            if url:
                added += db.execute(
                    "INSERT OR IGNORE INTO feeds(url,platform) VALUES(?,'Twitch')",
                    (url,),
                ).rowcount
    return f"Twitch · добавлено {added}, повторы {len(items)-added-urls.count(None)}, не распознано {urls.count(None)}"


def add(db, url, manual=False):
    if len(url) > 512:
        return "Слишком длинная ссылка"
    url = url.strip().split("#")[0].split("&")[0]
    if "youtube.com/watch?v=" not in url:
        url = url.split("?")[0]
    if re.fullmatch(r"https://(?:www\.)?(?:twitch\.tv|kick\.com)/[\w-]+/?", url):
        url = url.rstrip("/") + "/videos"
    platform, m = parse(url, VIDEOS)
    with db:
        if not m:
            platform, m = parse(url, FEEDS)
            if not m:
                return "Нужна HTTPS-ссылка на запись или список записей."
            db.execute(
                "INSERT OR IGNORE INTO feeds(url,platform) VALUES(?,?)", (url, platform)
            )
            return platform + " • список подключён"
        key = m[1] if platform == "YouTube" else platform + "-" + m[1]
        if db.execute("SELECT 1 FROM empty WHERE source=?", (key,)).fetchone():
            return "Уже обработано"
        inserted = db.execute(
            "INSERT OR IGNORE INTO jobs(id,platform,url,priority) VALUES(?,?,?,?)",
            (key, platform, url, int(manual)),
        ).rowcount
        if not inserted and manual:
            db.execute("UPDATE jobs SET priority=1 WHERE id=? AND state='new'", (key,))
    return platform + (" • в очереди" if inserted else " • уже добавлено")


def helix():
    client = os.environ["TWITCH_CLIENT_ID"]
    token = requests.post(
        "https://id.twitch.tv/oauth2/token",
        data=dict(
            client_id=client,
            client_secret=os.environ["TWITCH_CLIENT_SECRET"],
            grant_type="client_credentials",
        ),
        timeout=15,
    ).json()["access_token"]

    def get(path, **params):
        res = requests.get(
            "https://api.twitch.tv/helix/" + path,
            params=params,
            headers={"Client-Id": client, "Authorization": "Bearer " + token},
            timeout=20,
        )
        res.raise_for_status()
        return res.json()["data"]

    game = get("games", name="PUBG Mobile")[0]["id"]
    return get(
        "videos", game_id=game, type="archive", first=100, period="week", sort="time"
    )


def discover(db, bot):
    # Only import completed files. Archive never gets deleted or renamed.
    for p in ARCHIVE.glob("*"):
        if (
            p.is_symlink()
            or not p.is_file()
            or p.suffix.lower() not in (".mp4", ".mkv", ".webm", ".mov")
        ):
            continue
        st = p.stat()
        if st.st_mtime > time.time() - 60:
            continue
        key = (
            "local-"
            + hashlib.sha256(
                f"{p.name}:{st.st_size}:{st.st_mtime_ns}".encode()
            ).hexdigest()[:24]
        )
        with db:
            db.execute(
                "INSERT OR IGNORE INTO jobs(id,platform,url,state,priority) VALUES(?, 'Архив',?,'ready',2)",
                (key, str(p)),
            )
    row = db.execute(
        """SELECT url,platform FROM feeds WHERE due<=? AND platform NOT IN
      (SELECT platform FROM pauses WHERE until>?) ORDER BY due,rowid LIMIT 1""",
        (time.time(), time.time()),
    ).fetchone()
    if not row:
        return 30, "ожидание списка"
    url, platform = row
    with db:
        db.execute("UPDATE feeds SET due=? WHERE url=?", (time.time() + 900, url))
    try:
        if url == "search":
            entries = bot.search()
        elif url == "vksearch":
            response = requests.post(
                "https://api.vk.com/method/video.search",
                data={
                    "access_token": os.environ["VK_VIDEO_TOKEN"],
                    "v": "5.199",
                    "q": "PUBG Mobile Metro Royale",
                    "count": 50,
                    "sort": 2,
                },
                timeout=20,
            )
            response.raise_for_status()
            entries = response.json()["response"]["items"]
            for e in entries:
                e["url"] = (
                    f"https://vkvideo.ru/video{int(e['owner_id'])}_{int(e['id'])}"
                )
        elif url == "helix":
            entries = helix()
        else:
            with YoutubeDL(
                dict(
                    quiet=True,
                    extract_flat=True,
                    playlistend=30,
                    socket_timeout=20,
                    retries=1,
                )
            ) as ydl:
                entries = list(ydl.extract_info(url, download=False)["entries"])
        for e in entries:
            if not e:
                continue
            title = e.get("title") or ""
            if not title_metro_hint(title) or CLASSIC_MAP_RE.search(title):
                continue
            if e.get("is_live") or e.get("live_status") in (
                "is_live",
                "is_upcoming",
                "post_live",
            ):
                continue
            if isinstance(e.get("duration"), (float, int)) and bot.limit(e):
                continue
            link = e.get("url") or e.get("webpage_url") or ""
            if platform == "YouTube":
                link = "https://youtu.be/" + str(e.get("id", ""))
            if platform == "Twitch" and str(e.get("id", "")).isdigit():
                link = "https://www.twitch.tv/videos/" + str(e["id"])
            if parse(link.split("?")[0], VIDEOS)[0] == platform:
                add(db, link)
        error = ""
    except Exception as exc:
        error = type(exc).__name__
    with db:
        db.execute("UPDATE feeds SET error=? WHERE url=?", (error, url))
    return (2 if platform == "Twitch" else 5), platform + " " + (error or "проверен")


def used(folder):
    if MLBB and folder==CACHE:
        import mlbb_guide_cache
        return mlbb_guide_cache.size(folder)
    total = 0
    for p in folder.glob("**/*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except FileNotFoundError:
            pass
    return total


def stats(db):
    if MLBB:
        return mlbb_mode.stats(db, ROLES)
    counts = dict(db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
    one = lambda sql: db.execute(sql).fetchone()[0] or 0
    loaded = one("SELECT count(*) FROM jobs WHERE duration>0 AND platform!='Архив'")
    best = one("""SELECT max(n) FROM (SELECT count(*) n FROM pending
        WHERE source NOT IN (SELECT source FROM holds)
        AND source NOT IN (SELECT source FROM rejected_recordings) GROUP BY source)""")
    lines = [
        f"Для следующего ролика · {min(best,3)}/3 из одной записи",
        history.status(db),
        f"Отклонено исходников {one('SELECT count(*) FROM rejected_recordings')}",
        f"Найдено {sum(counts.values())} • ждут загрузки {counts.get('new',0)}",
        f"Загружено {loaded} • в запасе {counts.get('ready',0)}",
        f"Обработано {counts.get('done',0)} • сцен {one('SELECT sum(found) FROM jobs')}",
        f"Отправлено всего {one('SELECT count(*) FROM deliveries')} • оценок {one('SELECT count(*) FROM clips WHERE sent AND vote!=0')}",
        f"Кэш {used(CACHE)/GB:.1f}/40 ГБ • ошибок {counts.get('failed',0)}",
    ]
    channels = one(
        "SELECT count(*) FROM feeds WHERE platform='Twitch' AND url!='helix'"
    )
    if channels:
        matched = one("SELECT count(*) FROM jobs WHERE platform='Twitch'")
        scanned = one(
            "SELECT count(*) FROM feeds WHERE platform='Twitch' AND url!='helix' AND due>0"
        )
        lines.append(
            f"Twitch · опрошено {scanned}/{channels} • записей в базе {matched}"
        )
    lines.extend(
        f"{ROLES[role]} · {note}"
        for role, note in db.execute("SELECT role,note FROM activity")
    )
    lines.append(
        "Источники · "
        + ", ".join(
            r[0]
            for r in db.execute(
                "SELECT platform FROM feeds UNION SELECT platform FROM jobs"
            )
        )
    )
    for platform, until, reason in db.execute(
        "SELECT * FROM pauses WHERE until>?", (time.time(),)
    ):
        lines.append(
            f"{platform} · {reason}, повтор через {int((until-time.time())/60)+1} мин"
        )
    for platform, error in db.execute(
        "SELECT DISTINCT platform,error FROM feeds WHERE error!=''"
    ):
        lines.append(f"{platform} · ошибка списка {error}")
    for source, reason in db.execute("SELECT * FROM holds LIMIT 3"):
        lines.append(f"{source} · {reason}")
    for platform, pos, duration in db.execute(
        "SELECT platform,pos,duration FROM jobs WHERE state='ready' AND pos>0 LIMIT 2"
    ):
        lines.append(f"{platform} · {pos//60}/{int(duration//60)} мин")
    return "\n".join(lines)


def control(db, bot, update, owner):
    msg = update.get("message", {})
    if (
        msg.get("from", {}).get("id") != owner
        or msg.get("chat", {}).get("id") != owner
        or msg.get("chat", {}).get("type") != "private"
    ):
        return
    text = msg.get("text", "").strip()
    if text in (guard.STATS, "/stats"):
        reply = stats(db)
    elif MLBB:
        if text not in ("/start", "/help"):
            return
        reply = (
            "Mobile Legends · поиск Triple Kill, Maniac и Savage. /stats — состояние."
        )
    elif text.startswith("/twitch ") or text.startswith("/twitch\n"):
        reply = import_channels(db, text[8:])
    elif ("\n" in text and any(twitch_channel(s) for s in text.splitlines())) or (
        text.startswith(("https://", "@")) and twitch_channel(text)
    ):
        reply = import_channels(db, text)
    elif text.startswith("https://"):
        reply = add(db, text, True)
    elif text in ("/start", "/help"):
        reply = "Пришли ссылку на запись Metro Royale или на список записей Twitch, Kick, VK Видео, YouTube. /stats — состояние."
    else:
        return
    guard.send(bot.api, owner, reply)


def note(db, role, text):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO activity VALUES(?,?,?)", (role, text, time.time())
        )


def media(path):
    data = mix.probe(path)
    seconds = float(data["format"]["duration"])
    if not 30 <= seconds <= 14400 or not {"audio", "video"} <= {
        s["codec_type"] for s in data["streams"]
    }:
        raise ValueError("Invalid media")
    return seconds


def original(key):
    return CACHE / (key + ".media")


def download(db, bot):
    now = time.time()
    room = min(LIMIT - used(CACHE), shutil.disk_usage(".").free - 8 * GB)
    if MLBB and mlbb_mode.ready.ACTIVE:
        ready=mlbb_mode.ready
        if ready.count(db)>=ready.check_target(db):return 30,"резерв готов"
        if db.execute("SELECT 1 FROM pauses WHERE platform='YouTube' AND until>?",(now,)).fetchone():return 60,"пауза YouTube"
    if MLBB and mlbb_mode.recheck(db, original, now):
        return 3, "проверка даты загрузки"
    if not MLBB:
        history.schedule(db, now, room)
    # Do not consume excluded jobs, even those discovered before the migration.
    allowed=""
    title_order=""
    args=(now,now)
    if MLBB and mlbb_mode.ready.ACTIVE:
        allowed=" AND id IN (SELECT id FROM ml_heroes WHERE name IN ("+",".join("?" for _ in mlbb_mode.POOL)+")) "
        args+=tuple(mlbb_mode.POOL)
        title_order="coalesce((SELECT points FROM ml_title_scores t WHERE t.id=jobs.id),0) DESC,"
    pick = db.execute(
        f"""SELECT id,platform,url FROM jobs WHERE state='new'  AND due<=? AND platform NOT IN
    (SELECT platform FROM pauses WHERE until>?) {allowed} ORDER BY priority DESC,attempts,{title_order} rowid LIMIT 1""",
        args,
    ).fetchone()
    if not pick:
        return 15, "нет доступных записей"
    key, platform, url = pick
    dest = original(key)
    if MLBB and platform=="YouTube" and CACHE==Path("mlbb-cache") and not dest.exists():
        import mlbb_guide_cache
        mlbb_guide_cache.adopt(key,dest,db,mlbb_mode)
    replay = db.execute("SELECT 1 FROM replay WHERE id=?", (key,)).fetchone()
    if (
        db.execute(
            f"SELECT count(*) FROM jobs WHERE state='ready' AND priority=0 {allowed}", args[2:]
        ).fetchone()[0]
        >= 8
        and not db.execute("SELECT priority FROM jobs WHERE id=?", (key,)).fetchone()[0]
    ):
        return 30, "запас заполнен, идёт анализ"
    if room < 2 * GB and not dest.exists():
        return 60, "мало места"
    note(db, "download", platform)
    with db:
        db.execute(
            "UPDATE jobs SET due=?,attempts=attempts+1 WHERE id=?", (now + 900, key)
        )
    try:
        if (
            MLBB
            and dest.exists()
            and not db.execute("SELECT 1 FROM ml_dates WHERE id=?", (key,)).fetchone()
        ):
            with db:
                db.execute(
                    "UPDATE jobs SET state='ready',due=0,error='' WHERE id=?", (key,)
                )
            return 1, "проверка кэша"
        if not dest.exists():
            with tempfile.TemporaryDirectory(dir=CACHE, prefix="part-") as tmp:
                folder = Path(tmp)
                budget = min(MAX_FILE, room // 2)
                if replay:
                    budget = min(
                        budget,
                        history.CAP
                        - int(
                            db.execute("SELECT total(bytes) FROM replay").fetchone()[0]
                        ),
                    )
                last = [0]

                def hook(info):
                    if time.monotonic() - last[0] > 2:
                        last[0] = time.monotonic()
                        if (
                            used(folder) > budget
                            or shutil.disk_usage(".").free < 6 * GB
                        ):
                            raise OSError("capacity")
                        guard.progress("download", key)

                verified = [False]

                def filter_record(info, *, incomplete=False):
                    error = bot.limit(info, incomplete=incomplete)
                    if error or incomplete:
                        return error
                    if MLBB:
                        if mlbb_mode.blocked(info):
                            return "MLBB channel blocked"
                        if not mlbb_mode.recent(info):
                            return "MLBB upload date"
                        expected = db.execute(
                            "SELECT name FROM ml_heroes WHERE id=?", (key,)
                        ).fetchone()
                        if not expected or mlbb_mode.eligible(info) != expected[0]:
                            return "MLBB hero mismatch"
                        return None
                    verified[0] = history.valid(key, info)
                    if replay and not verified[0]:
                        return "Archive source mismatch"

                opts = dict(
                    quiet=True,
                    noplaylist=True,
                    socket_timeout=25,
                    retries=2,
                    fragment_retries=2,
                    skip_unavailable_fragments=False,
                    match_filter=filter_record,
                    max_filesize=budget,
                    format=(
                        # Prefer faster decoding at the 1080p output resolution.
                        f"bv[height=1080][fps>=50][vcodec^=avc1][filesize<?{int(budget*.85)}]+ba/"
                        f"bv[height=1080][fps>=50][vcodec^=vp9][filesize<?{int(budget*.85)}]+ba/"
                        f"bv[height>=1080][height<=1440][fps>=50][filesize<?{int(budget*.85)}]+ba/"
                        f"bv[height=1080][vcodec^=avc1][filesize<?{int(budget*.85)}]+ba/"
                        f"bv[height>=1080][height<=1440][filesize<?{int(budget*.85)}]+ba/"
                        "bv[height<=720]+ba/b[height<=1080]"
                        if MLBB else "bv[height=720][vcodec^=avc1]+ba/b[height<=720]/bv[height<=720]+ba"
                    ),
                    progress_hooks=[hook],
                    outtmpl=str(folder / "src.%(ext)s"),
                )
                started = time.monotonic()
                with YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                if MLBB and mlbb_mode.ready.ACTIVE:
                    mlbb_mode.ready.measured(db, "скачивание", started)
                if MLBB and (
                    not info
                    or not mlbb_mode.eligible(info)
                    or info.get("id") != key
                    or db.execute(
                        "SELECT name FROM ml_heroes WHERE id=?", (key,)
                    ).fetchone()
                    != (mlbb_mode.eligible(info),)
                    or not mlbb_mode.verify_date(db, key, info)
                ):
                    with db:
                        db.execute("UPDATE jobs SET state='skipped' WHERE id=?", (key,))
                    return 2, "не подходит герой или дата"
                if replay and (not verified[0] or not history.valid(key, info or {})):
                    with db:
                        db.execute(
                            "UPDATE jobs SET state='skipped',error='archive mismatch' WHERE id=?",
                            (key,),
                        )
                    return 10, "архив не подтверждён"
                files = list(folder.glob("src.*"))
                if (
                    len(files) != 1
                    or files[0].suffix in (".part", ".ytdl")
                    or files[0].stat().st_size > budget
                ):
                    raise ValueError("Incomplete")
                media(files[0])
                if verified[0]:
                    with db:
                        if replay:
                            db.execute(
                                "UPDATE replay SET verified=1,bytes=? WHERE id=?",
                                (files[0].stat().st_size, key),
                            )
                        else:
                            db.execute(
                                "INSERT OR IGNORE INTO verified_vods VALUES(?)", (key,)
                            )
                files[0].replace(dest)
        duration = media(dest)
        with db:
            db.execute(
                "UPDATE jobs SET state='ready',duration=?,attempts=0,due=0,error='' WHERE id=?",
                (duration, key),
            )
        return 10, platform + " загружено"
    except Exception as exc:
        blocked = "sign in to confirm" in str(exc).lower()
        reason = "нужно подтверждение" if blocked else type(exc).__name__
        with db:
            if (
                isinstance(exc, (ValueError, subprocess.CalledProcessError))
                and dest.exists()
            ):
                dest.unlink(missing_ok=True)
            if blocked:
                db.execute(
                    "INSERT OR REPLACE INTO pauses VALUES(?,?,?)",
                    (platform, time.time() + 3600, reason),
                )
            db.execute(
                """UPDATE jobs SET state=CASE WHEN attempts>=3 AND ?=0 THEN 'failed' ELSE 'new' END,
               due=?,error=? WHERE id=?""",
                (int(blocked), time.time() + 3600, reason, key),
            )
            if replay and not blocked:
                db.execute("UPDATE jobs SET state='failed' WHERE id=?", (key,))
        logging.warning("Download %s %s", platform, reason)
        return 10, platform + " " + reason


def load_batches(db):
    # Old versions inserted one delivery timestamp for each three sent clips.
    clips = db.execute("SELECT id,source FROM clips WHERE sent ORDER BY id").fetchall()
    stamps = db.execute("SELECT stamp FROM deliveries ORDER BY rowid").fetchall()
    if len(clips) != 3 * len(stamps):
        return
    with db:
        for i, (stamp,) in enumerate(stamps):
            triple = clips[3 * i : 3 * i + 3]
            sources = {Path(name).stem.rsplit("-", 1)[0] for _, name in triple}
            if len(sources) == 1:
                db.execute(
                    "INSERT OR IGNORE INTO batches VALUES(?,?,?,?,?)",
                    (sources.pop(), stamp, *[key for key, _ in triple]),
                )


def rejected(db, key):
    return (
        db.execute(
            "SELECT 1 FROM rejected_recordings WHERE source=?", (key,)
        ).fetchone()
        is not None
    )


def next_recording(db, now):
    if MLBB:
        import mlbb_mode
    dated = (
        "AND j.id IN (SELECT id FROM ml_dates WHERE uploaded>='20260101')"
        if MLBB
        else ""
    )
    names=()
    title_order=""
    if MLBB and mlbb_mode.ready.ACTIVE:
        names=tuple(mlbb_mode.POOL)
        # Keep manual priority and rotation. Prefer readable personal HUDs
        # while exploring unknown recordings before revisiting poor OCR.
        title_order="""coalesce((SELECT CASE
            WHEN json_extract(details,'$.readable') >= .75 THEN 1
            WHEN json_extract(details,'$.readable') < .25 THEN -1 ELSE 0 END
            FROM ml_evidence WHERE source=j.id AND json_valid(details)
            ORDER BY event DESC LIMIT 1),0) DESC,
            coalesce((SELECT points FROM ml_title_scores t WHERE t.id=j.id),0) DESC,"""
        dated+=" AND j.id IN (SELECT id FROM ml_heroes WHERE name IN ("+",".join("?" for _ in names)+"))"
    # A cooldown changes order only. A lone stream can continue immediately.
    return db.execute(
        f"""
        SELECT id,platform,url,pos,duration,last_end,attempts
        FROM jobs j LEFT JOIN rotation r ON r.source=j.id
        WHERE state='ready' AND due<=? AND id NOT IN (SELECT source FROM rejected_recordings)
        {dated}
        ORDER BY coalesce(r.resume,0)>?,
          priority DESC, {title_order}
          (SELECT count(*) FROM pending p WHERE p.source=j.id) % 3 DESC,
          CASE WHEN duration>0 AND duration-pos<=1800 THEN 0 ELSE 1 END,
          CASE WHEN duration>0 THEN duration-pos ELSE 999999 END,
          j.rowid LIMIT 1
    """,
        (now, *names, now),
    ).fetchone()


def rotate(db, key, found, now):
    # Three consecutive empty 4-minute windows yield to another source.
    db.execute(
        """
        INSERT INTO rotation VALUES(?,?,0)
        ON CONFLICT(source) DO UPDATE SET
          dry=CASE WHEN excluded.dry=0 THEN 0 ELSE (rotation.dry+1)%3 END,
          resume=CASE WHEN excluded.dry=1 AND rotation.dry>=2 THEN ? ELSE 0 END
    """,
        (key, int(not found), now + 1800),
    )


def analyze(db, bot):
    active=MLBB and mlbb_mode.ready.ACTIVE
    if active:
        ready=mlbb_mode.ready
        ready.cleanup(db)
        if not ready.room():return 30,"мало места"
        if ready.remaining(db) and not ready.count(db):
            try:
                if ready.reread(db,lambda: guard.progress("analysis")):
                    return 1,"личная серия подтверждена повторно"
            except Exception as exc:
                logging.warning("Recheck %s",type(exc).__name__)
        hour = ready.dt.datetime.now(ready.MSK).hour
        if hour >= 23 or hour < 9:
            try:
                ready.night.backfill(db, ready)
            except Exception as exc:
                logging.warning("Visual archive skipped %s",type(exc).__name__)
        if ready.count(db)>=ready.check_target(db):return 10,"резерв готов"
    if MLBB and not active and mlbb_mode.stocked(db):
        return 60, "запас на 40 роликов собран"
    for blocked, platform in db.execute(
        "SELECT id,platform FROM jobs WHERE state='ready' AND id IN (SELECT source FROM rejected_recordings)"
    ).fetchall():
        with db:
            db.execute("UPDATE jobs SET state='rejected' WHERE id=?", (blocked,))
        if platform != "Архив":
            original(blocked).unlink(missing_ok=True)
    if shutil.disk_usage(".").free < 5 * GB or (not active and used(QUEUE) > 6 * GB):
        return 30, "ожидание места для монтажа"
    row = next_recording(db, time.time())
    if not row:
        return 8, "нет исходников"
    key, platform, url, pos, duration, last, tries = row
    path = Path(url) if platform == "Архив" else original(key)
    note(db, "analysis", f"{platform} с {pos//60} мин")
    with db:
        db.execute(
            "UPDATE jobs SET attempts=attempts+1,due=? WHERE id=?",
            (time.time() + 900, key),
        )
    try:
        duration = duration or media(path)
        replay = db.execute("SELECT verified FROM replay WHERE id=?", (key,)).fetchone()
        verified = (replay and replay[0]) or db.execute(
            "SELECT 1 FROM verified_vods WHERE id=?", (key,)
        ).fetchone()
        if replay and not verified:
            raise ValueError("unverified")
        if replay:
            upcoming = [
                int(t // STEP) * STEP for t, _ in history.INDEX[key] if t >= pos
            ]
            if upcoming:
                pos = min(upcoming)
        # Cover the longest extended scene on both sides.
        left = max(0, pos - (50 if active else mix.MAX_SCENE))
        stop = min(duration, pos + (120 if active else STEP))
        span = min(duration, stop + (45 if active else mix.MAX_SCENE)) - left
        with tempfile.TemporaryDirectory() as tmp:

            def record(t, x):
                if pos <= t < stop:
                    history.observe(db, key, t, x)

            options = {"observe": record, "training": bool(replay)} if verified else {}
            window = mlbb_mode.window if MLBB else mix.window
            if active:
                n,last,stop=ready.prepare(db,key,path,left,span,pos,stop,last,
                    lambda:guard.progress("analysis",key),mlbb_mode.banners,mlbb_mode.fights,checkpoint=True)
                rows=[]
            else:
                scenes = window(
                    path,
                    Path(tmp),
                    bot.profile(db),
                    bot.preference_filter(db),
                    left,
                    span,
                    pos,
                    stop,
                    last,
                    lambda: guard.progress("analysis", key),
                    **options,
                )
                if rejected(db, key):
                    return 1, "исходник отклонён"
                rows = []
                for start, end, features, file in scenes:
                    target = QUEUE / f"{key}-{round(start*1000)}.mp4"
                    tmpfile = target.with_suffix(".tmp")
                    shutil.copyfile(file, tmpfile)
                    tmpfile.replace(target)
                    rows.append((key, str(target), start, end, json.dumps(features)))
                    last = end
                n=len(rows)
            finished = stop >= duration or bool(
                replay and stop > history.INDEX[key][-1][0]
            )
            with db:
                db.executemany("INSERT INTO pending VALUES(?,?,?,?,?)", rows)
                db.execute(
                    """UPDATE jobs SET state=?,pos=?,duration=?,last_end=?,found=found+?,
                   attempts=0,due=0,error='' WHERE id=?""",
                    (
                        "done" if finished else "ready",
                        stop,
                        duration,
                        last,
                        n,
                        key,
                    ),
                )
                if not finished:
                    rotate(db, key, n, time.time())
                else:
                    db.execute("DELETE FROM rotation WHERE source=?", (key,))
                if finished and not replay:
                    db.execute("INSERT OR IGNORE INTO empty VALUES(?)", (key,))
        logging.info("Window completed %d scenes", n)
    except Exception as exc:
        with db:
            db.execute(
                "UPDATE jobs SET error=?,due=?,state=? WHERE id=?",
                (
                    type(exc).__name__,
                    time.time() + 300,
                    "failed" if tries >= 2 else "ready",
                    key,
                ),
            )
        if not active and tries >= 2 and platform != "Архив":
            path.unlink(missing_ok=True)
        logging.warning("Window failed %s", type(exc).__name__)
        return 5, "ошибка " + type(exc).__name__
    if finished and platform != "Архив":
        path.unlink(missing_ok=True)
    return 1, f"отобрано {n}"


def cleanup(db):
    # Only the delivery process removes pending rows. Wait for the final commit.
    # Keep held sends intact for manual reconciliation. Never delete user archives.
    for (key,) in db.execute(
        "SELECT DISTINCT source FROM pending WHERE source IN (SELECT source FROM rejected_recordings) AND source NOT IN (SELECT source FROM holds)"
    ).fetchall():
        with db:
            files = db.execute(
                "DELETE FROM pending WHERE source=? RETURNING file", (key,)
            ).fetchall()
        for (f,) in files:
            if Path(f).parent == QUEUE:
                Path(f).unlink(missing_ok=True)
    if MLBB:
        return
    leftovers = db.execute("""SELECT source FROM pending JOIN jobs ON source=jobs.id
        WHERE jobs.state IN ('done','failed') AND source NOT IN (SELECT source FROM holds)
        GROUP BY source HAVING count(*)<3""").fetchall()
    for (key,) in leftovers:
        files = db.execute("SELECT file FROM pending WHERE source=?", (key,)).fetchall()
        with db:
            db.execute("DELETE FROM pending WHERE source=?", (key,))
        for (file,) in files:
            Path(file).unlink(missing_ok=True)


def send_next(db, bot):
    if os.environ.get("VIDEO_DELIVERY_PAUSED") == "1":
        return 15, "отправка видео приостановлена"
    if MLBB and mlbb_mode.ready.ACTIVE:
        sent=mlbb_mode.ready.deliver(db,bot,int(os.environ["OWNER_ID"]))
        return (1,"отправлено" if sent else "ожидание запроса или пополнения")
    cleanup(db)
    if MLBB:
        sent = bot.deliver(db, int(os.environ["OWNER_ID"]))
        return (5, "отправлено") if sent else (10, "ожидание серий")
    if not db.execute(
        """SELECT 1 FROM pending WHERE source NOT IN (SELECT source FROM holds)
        GROUP BY source HAVING count(*)>=3"""
    ).fetchone():
        return 10, "нет полной тройки"
    note(db, "delivery", "монтаж и отправка")
    sent = bot.deliver(db, int(os.environ["OWNER_ID"]))
    return (5, "отправлено") if sent else (10, "пауза для оценки или повторный отбор")


def delivery_cycle(db, bot):
    # Pace successful sends start-to-start. Keep idle, pause and error delays.
    start = time.monotonic()
    delay, status = send_next(db, bot)
    if MLBB and mlbb_mode.ready.ACTIVE and status == "отправлено":
        delay = max(0, delay - (time.monotonic() - start))
    return delay, status


def worker(role, db, bot):
    if MLBB and mlbb_mode.ready.ACTIVE and role=="analysis":
        os.nice(7)
        os.environ["OMP_THREAD_LIMIT"]="1"
        mlbb_mode.cv2.setNumThreads(1)
    if role == "analysis":
        for p in QUEUE.glob("*.mp4"):
            if (
                not db.execute(
                    "SELECT 1 FROM pending WHERE file=?", (str(p),)
                ).fetchone()
                and db.execute(
                    "SELECT 1 FROM clips WHERE sent AND source=?", (str(p),)
                ).fetchone()
            ):
                p.unlink(missing_ok=True)
        for p in QUEUE.glob("*.tmp"):
            p.unlink(missing_ok=True)
    if role == "download":
        for p in CACHE.glob("part-*"):
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
    note(db, role, "запуск")
    functions = {
        "search": mlbb_mode.discover if MLBB else discover,
        "download": download,
        "analysis": analyze,
        "delivery": delivery_cycle,
    }
    next_cleanup = 0
    while True:
        guard.progress(role)
        try:
            if role == "delivery" and time.monotonic() >= next_cleanup:
                next_cleanup = time.monotonic() + 3600
                sweep_finished(db)
            if MLBB and mlbb_mode.ready.ACTIVE and role in ("analysis","download","search"):
                import mlbb_agent
                delay,message=mlbb_agent.run_stage(role,db,bot,functions[role])
            else:
                delay, message = functions[role](db, bot)
        except Exception as exc:
            logging.warning("Stage %s failed %s", role, type(exc).__name__)
            delay, message = 30, "ошибка " + type(exc).__name__
        note(db, role, message)
        guard.progress(role)
        if MLBB and mlbb_mode.ready.ACTIVE and message in ("дневная пауза", "дневной редактор", "смена задач"):
            for _ in range(delay):
                time.sleep(1)
                try:
                    if mlbb_mode.ready.remaining(db):
                        break
                except sqlite3.OperationalError:
                    pass
        else:
            time.sleep(delay)

def sweep_finished(db):
    for p in CACHE.glob("*.media"):
        if p.is_symlink() or not p.is_file():
            continue
        if db.execute("""SELECT 1 FROM jobs WHERE id=? AND state IN ('done','failed')
                      AND platform!='Архив' AND id NOT IN (SELECT source FROM holds)
                      AND id NOT IN (SELECT source FROM pending)""", (p.stem,)).fetchone():
            p.unlink(missing_ok=True)


def supervise(script, db, bot, owner):
    import threading
    import sys

    for folder in (CACHE, ARCHIVE, QUEUE):
        folder.mkdir(exist_ok=True)
    db.execute("PRAGMA journal_mode=WAL")
    if not MLBB:
        load_batches(db)
    sweep_finished(db)
    guard.pulse()
    threading.Thread(target=bot.poll, args=(owner,), daemon=True).start()
    children = {}
    with tempfile.TemporaryDirectory() as tmp:
        first = True
        while True:
            guard.tick()
            manual = guard.REQUEST.is_set()
            if manual:
                guard.REQUEST.clear()
                with db:
                    db.execute("UPDATE feeds SET due=0")
            for role in ROLES:
                path = Path(tmp) / role
                proc = children.get(role)
                if proc and proc.poll() is None:
                    last, _, key = json.loads(path.read_text())
                    stale = time.monotonic() - last > guard.timeout(role)
                    if not stale and not (manual and role == "search"):
                        continue
                    guard.stop(proc)
                    if stale:
                        logging.warning("Worker timeout during %s", role)
                elif proc:
                    guard.stop(proc)
                    logging.warning("Restart stage %s", role)
                if role in ("download", "analysis"):
                    state = "new" if role == "download" else "ready"
                    with db:
                        db.execute(
                            """UPDATE jobs SET due=0,state=CASE WHEN attempts>=3 THEN 'failed' ELSE state END
                            WHERE state=? AND due>0 AND error=''""",
                            (state,),
                        )
                path.write_text(json.dumps([time.monotonic(), role, ""]))
                env = dict(
                    os.environ, METRO_PROGRESS=str(path), OPENBLAS_NUM_THREADS="1"
                )
                env.pop("NOTIFY_SOCKET", None)
                children[role] = subprocess.Popen(
                    [sys.executable, script, "--stage", role],
                    env=env,
                    start_new_session=True,
                )
                logging.info("Metro worker started %s", role)
            if first or manual:

                guard.send(
                    bot.api,
                    owner,
                    (
                        "✅ Mobile Legends · Triple Kill, Maniac, Savage. PUBG на паузе. /stats"
                        if MLBB
                        else "✅ Поиск запущен. Анализ и отправка идут отдельно. Состояние — /stats."
                    ),
                    guard.RUNNING if manual else guard.BUTTON,
                )
                first = False
            guard.REQUEST.wait(2)
