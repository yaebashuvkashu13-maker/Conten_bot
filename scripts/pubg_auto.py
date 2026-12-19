"""One private Telegram chat, one worker. Run from the repository root."""

import argparse
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

import metro_guard as guard
import numpy as np
import requests
from metro_mix import collect, join
from pubg_metro_royale_gate import CLASSIC_MAP_RE, title_metro_hint
from yt_dlp import YoutubeDL

DB = "metro-visual.sqlite3"
ACTIONS = {
    "yes": "👍",
    "no": "👎",
    "late": "Начать раньше",
    "early": "Сократить начало",
    "tail": "Продлить конец",
    "short": "Сократить конец",
}


REASONS = {
    "run": "Беготня",
    "loot": "Лут без боя",
    "nokill": "Без убийства",
    "npc": "Бот или босс",
    "menu": "Меню",
}
ACTIONS.update(REASONS)
ACTIONS["why"] = "Правки"


def connect():
    db = sqlite3.connect(DB, timeout=15)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS clips(id INTEGER PRIMARY KEY, source TEXT UNIQUE,
        features TEXT, start REAL, end REAL, vote INTEGER DEFAULT 0,
        pre INTEGER DEFAULT 0, post INTEGER DEFAULT 0, sent INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS rejection_reasons(
        clip INTEGER, reason TEXT, PRIMARY KEY(clip,reason));
    CREATE TABLE IF NOT EXISTS pending(source TEXT,file TEXT PRIMARY KEY,start REAL,end REAL,features TEXT);
    CREATE TABLE IF NOT EXISTS deliveries(stamp REAL);
    CREATE TABLE IF NOT EXISTS cooldown(source TEXT PRIMARY KEY, expires REAL);
    CREATE TABLE IF NOT EXISTS empty(source TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS cursor_state(id INTEGER PRIMARY KEY, offset INTEGER);
    INSERT OR IGNORE INTO cursor_state VALUES(1,0);
    """)
    return db


def profile(db):
    weights = np.zeros(4)
    for data, vote in db.execute(
        "SELECT features,vote FROM clips WHERE sent AND vote!=0 ORDER BY id"
    ):
        x = np.array(json.loads(data))
        weights += (
            0.45 * vote * x / (1 + np.exp(np.clip(vote * (weights @ x), -30, 30)))
        )
    a, b = db.execute("SELECT total(pre),total(post) FROM clips WHERE sent").fetchone()
    return (
        weights,
        float(np.clip(0.8 + 0.4 * a, 0.2, 3)),
        float(np.clip(3 + 0.5 * b, 1, 6)),
    )


def api(method, **kwargs):
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/{method}"
    try:
        response = requests.post(url, timeout=90, **kwargs)
    except requests.RequestException:
        raise RuntimeError(f"Telegram {method} unavailable") from None
    if not response.ok:
        raise RuntimeError(f"Telegram {method} HTTP {response.status_code}")
    return response.json()["result"]


def feedback(db, update, owner):
    q = update.get("callback_query", {})
    msg = q.get("message", {})
    match = re.fullmatch(r"([a-z]+):(\d{1,15})", q.get("data", ""))
    accepted = False
    with db:
        if (
            match
            and q["from"]["id"] == owner
            and msg["chat"]["id"] == owner
            and match[1] in ACTIONS
            and match[1] != "why"
        ):
            action = match[1]
            reason = action if action in REASONS else None
            if reason:
                action = "no"
            field, value = {
                "yes": ("vote", 1),
                "no": ("vote", -1),
                "late": ("pre", 1),
                "early": ("pre", -1),
                "tail": ("post", 1),
                "short": ("post", -1),
            }[action]
            accepted = (
                db.execute(
                    f"UPDATE clips SET {field}=? WHERE id=?", (value, int(match[2]))
                ).rowcount
                == 1
            )
            if accepted and reason:
                db.execute(
                    "INSERT OR IGNORE INTO rejection_reasons VALUES(?,?)",
                    (int(match[2]), reason),
                )
            elif accepted and action == "yes":
                db.execute(
                    "DELETE FROM rejection_reasons WHERE clip=?", (int(match[2]),)
                )
        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"] + 1,))
    return accepted


def poll(owner):
    db = connect()
    next_allowed = 0
    while True:
        try:
            guard.pulse()
            offset = db.execute("SELECT offset FROM cursor_state").fetchone()[0]
            for update in api(
                "getUpdates",
                json={
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["callback_query", "message"],
                },
            ):
                guard.pulse()
                ok = feedback(db, update, owner)
                if guard.request(update, owner) and time.monotonic() >= next_allowed:
                    next_allowed = time.monotonic() + 30
                    guard.REQUEST.set()
                if "callback_query" in update:
                    try:
                        status = refresh_buttons(
                            db, update["callback_query"], owner, ok
                        )
                    except RuntimeError:
                        status = (
                            "Сохранено, кнопки не обновились"
                            if ok
                            else "Попробуй ещё раз"
                        )
                    api(
                        "answerCallbackQuery",
                        json={
                            "callback_query_id": update["callback_query"]["id"],
                            "text": status,
                        },
                    )
        except Exception as exc:
            logging.warning("Telegram polling: %s", type(exc).__name__)
            time.sleep(10)


def process(db, source, owner, folder):
    start_clock = time.monotonic()
    guard.progress("download", source)
    url = "https://www.youtube.com/watch?v=" + source
    with YoutubeDL(
        {
            "outtmpl": str(folder / "src.%(ext)s"),
            "noplaylist": True,
            "format": "bv[height=720][vcodec^=avc1]+ba/bv[height<=720]+ba/b[height<=720]",
            "quiet": True,
            "socket_timeout": 30,
            "retries": 3,
            "max_filesize": 1_500_000_000,
            "match_filter": limit,
        }
    ) as ydl:
        ydl.extract_info(url, download=True)
    inputs = list(folder.glob("src.*"))
    if len(inputs) != 1 or inputs[0].suffix in (".part", ".ytdl"):
        raise RuntimeError("Download incomplete")
    downloaded = time.monotonic()
    guard.progress("analysis", source)
    stage(db, source, inputs[0], folder)
    logging.info(
        "Timing download=%.1fs processing=%.1fs",
        downloaded - start_clock,
        time.monotonic() - downloaded,
    )
    return deliver(db, owner)


def preference_filter(db):
    # Compare against nearby rated examples, ignoring source length.
    history = db.execute("""
        SELECT c.features,c.vote,group_concat(r.reason)
        FROM clips c LEFT JOIN rejection_reasons r ON c.id=r.clip
        WHERE c.sent AND c.vote!=0 GROUP BY c.id ORDER BY c.id DESC LIMIT 300
    """).fetchall()
    examples = [
        (np.array(json.loads(data)[:3]), vote, (reasons or "").split(","))
        for data, vote, reasons in history
    ]

    def accept(features):
        point = np.array(features[:3])
        votes = []
        for example, vote, reasons in examples:
            scale = np.array([3.0, 1.0, 1.0])
            if "nokill" in reasons:
                scale[0] = 5.0
            if any(reason in reasons for reason in ("run", "loot", "menu")):
                scale[1] = 2.0
            distance = np.linalg.norm((point - example) * scale)
            if distance < 0.22:
                votes.append((distance, vote))
        nearest = sorted(votes)[:5]
        return len(nearest) < 3 or sum(v for _, v in nearest) > -3

    return accept


def stage(db, source, path, folder):
    queue = Path("metro-queue")
    queue.mkdir(exist_ok=True)
    scenes = collect(path, folder, profile(db), accept=preference_filter(db))
    with db:
        # Only persist a complete montage. Incomplete renders expire with folder.
        for start, end, x, video in (
            sorted(scenes, key=lambda x: x[0]) if len(scenes) == 3 else []
        ):
            name = f"{source}-{int(start * 1000)}"
            target = queue / (name + ".mp4")
            shutil.copyfile(video, target.with_suffix(".tmp"))
            target.with_suffix(".tmp").replace(target)
            db.execute(
                "INSERT INTO pending VALUES(?,?,?,?,?)",
                (source, str(target), start, end, json.dumps(x)),
            )
        db.execute("INSERT OR IGNORE INTO empty VALUES(?)", (source,))
    logging.info("Source %s yielded %d scenes", source, len(scenes))


def deliver(db, owner):
    # Older queues may contain fragments from several different videos.
    rows = db.execute("""
        SELECT * FROM pending WHERE source=(
            SELECT source FROM pending GROUP BY source HAVING count(*)=3
            ORDER BY min(rowid) LIMIT 1
        ) ORDER BY start
    """).fetchall()
    for source, file, *_ in rows:
        if not Path(file).is_file():
            with db:
                db.execute("DELETE FROM pending WHERE source=?", (source,))
                db.execute("DELETE FROM empty WHERE source=?", (source,))
            return False
    if len(rows) < 3:
        return False
    guard.protect_delivery()
    guard.progress("delivery")
    paths = [Path(row[1]) for row in rows]
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "metro.mp4"
        duration = join(paths, output)
        keys, keyboard, links = [], [], []
        with db:
            for i, (source, file, start, end, features) in enumerate(rows, 1):
                db.execute(
                    "INSERT OR IGNORE INTO clips(source,features,start,end) VALUES(?,?,?,?)",
                    (file, features, start, end),
                )
                key = db.execute(
                    "SELECT id FROM clips WHERE source=?", (file,)
                ).fetchone()[0]
                keys.append(key)
                links.append(f"{i}. https://youtu.be/{source}?t={int(start)}")
                keyboard.append(
                    [
                        {
                            "text": f"{i} {ACTIONS[action]}",
                            "callback_data": f"{action}:{key}",
                        }
                        for action in ("yes", "no", "why")
                    ]
                )
        with output.open("rb") as stream:
            api(
                "sendVideo",
                files={"video": stream},
                data={
                    "chat_id": owner,
                    "supports_streaming": "true",
                    "caption": f"Metro Royale • {duration:.1f} с\n" + "\n".join(links),
                    "reply_markup": json.dumps({"inline_keyboard": keyboard}),
                },
            )
        with db:
            db.executemany("UPDATE clips SET sent=1 WHERE id=?", [(k,) for k in keys])
            db.executemany(
                "DELETE FROM pending WHERE file=?", [(str(p),) for p in paths]
            )
            db.execute("INSERT INTO deliveries VALUES(?)", (time.time(),))
        for path in paths:
            path.unlink(missing_ok=True)
    return True


def refresh_buttons(db, q, owner, saved):
    msg = q.get("message", {})
    action, _, key = q.get("data", "").partition(":")
    if (
        q.get("from", {}).get("id") != owner
        or msg.get("chat", {}).get("id") != owner
        or not re.fullmatch(r"[0-9]{1,15}", key)
        or (not saved and action not in ("why", "close"))
    ):
        return "Недоступно"
    old = msg.get("reply_markup", {}).get("inline_keyboard", [])
    ids = [
        b["callback_data"][4:]
        for row in old
        for b in row
        if re.fullmatch(r"yes:[0-9]{1,15}", b.get("callback_data", ""))
    ]
    if ids and key not in ids:
        return "Недоступно"
    rows = []
    for i, k in enumerate(ids or [key], 1):
        state = db.execute(
            "SELECT vote,pre,post FROM clips WHERE id=?", (k,)
        ).fetchone()
        if not state:
            return "Недоступно"
        vote, pre, post = state
        chosen = {
            r[0]
            for r in db.execute(
                "SELECT reason FROM rejection_reasons WHERE clip=?", (k,)
            )
        }
        if pre:
            chosen.add("late" if pre > 0 else "early")
        if post:
            chosen.add("tail" if post > 0 else "short")
        expanded = k == key and action not in ("close", "yes", "no")
        if ids:
            rows.append(
                [
                    {
                        "text": f"{i} 👍" + (" ✅" if vote == 1 else ""),
                        "callback_data": f"yes:{k}",
                    },
                    {
                        "text": f"{i} 👎" + (" ✅" if vote == -1 else ""),
                        "callback_data": f"no:{k}",
                    },
                    {
                        "text": f"{i} "
                        + ("Свернуть" if expanded else "Правки")
                        + (" ✅" if chosen else ""),
                        "callback_data": ("close:" if expanded else "why:") + k,
                    },
                ]
            )
        if expanded or not ids:
            buttons = [
                {
                    "text": ("✅ " if a in chosen else "") + label,
                    "callback_data": f"{a}:{k}",
                }
                for a, label in ACTIONS.items()
                if a not in ("yes", "no", "why")
            ]
            rows.extend(buttons[n : n + 2] for n in range(0, len(buttons), 2))
    if rows != old:
        api(
            "editMessageReplyMarkup",
            json={
                "chat_id": owner,
                "message_id": msg["message_id"],
                "reply_markup": {"inline_keyboard": rows},
            },
        )
    return (
        "✅ Сохранено"
        if saved
        else ("Правки открыты" if action == "why" else "Свёрнуто")
    )


def limit(info, *, incomplete=False):
    if incomplete is not True and (
        info.get("is_live") or not 30 <= (info.get("duration") or 0) <= 1800
    ):
        return "Только записи от 30 секунд до 30 минут"


def search():
    queries = [
        "PUBG Mobile Metro Royale gameplay no commentary",
        "ПУБГ Мобайл Метро Рояль соло против сквадов",
        "PUBG Mobile Metro Royale solo vs squad",
    ]
    query = os.getenv("PUBG_QUERY") or queries[int(time.time() // 3600) % len(queries)]
    with YoutubeDL({"extract_flat": True, "quiet": True, "socket_timeout": 30}) as ydl:
        entries = ydl.extract_info("ytsearch30:" + query, download=False)["entries"]
    return list(entries)


def cycle(db, owner, check=False):
    if not check and deliver(db, owner):
        return
    guard.progress("search")
    entries = search()
    attempts = 0
    successes = 0
    entries = [e for e in entries if e]
    if not entries:
        raise RuntimeError("Empty search")
    shift = (int(time.time() // 3600) * 4) % len(entries)
    entries = entries[shift:] + entries[:shift]
    for entry in entries:
        if not entry or not re.fullmatch(r"[\w-]{11}", entry.get("id", "")):
            continue
        title = entry.get("title") or ""
        if not title_metro_hint(title) or CLASSIC_MAP_RE.search(title):
            continue
        source = entry["id"]
        if (
            not check
            and db.execute(
                "SELECT 1 FROM cooldown WHERE source=? AND expires>?",
                (source, time.time()),
            ).fetchone()
        ):
            continue
        if (
            not check
            and db.execute("SELECT 1 FROM empty WHERE source=?", (source,)).fetchone()
        ):
            continue
        if not 30 <= (entry.get("duration") or 60) <= 1800:
            continue
        try:
            with tempfile.TemporaryDirectory() as tmp:
                if check:
                    with YoutubeDL(
                        {
                            "outtmpl": tmp + "/sample.%(ext)s",
                            "test": True,
                            "noplaylist": True,
                            "socket_timeout": 20,
                            "format": "b[height<=720]/bv[height<=720]",
                            "match_filter": limit,
                        }
                    ) as ydl:
                        ydl.extract_info(
                            "https://www.youtube.com/watch?v=" + source, download=True
                        )
                    if any(
                        f.suffix not in (".part", ".ytdl") and f.stat().st_size > 0
                        for f in Path(tmp).glob("sample.*")
                    ):
                        print("YouTube sample OK", source)
                        return
                    raise RuntimeError("Empty sample")
                if process(db, source, owner, Path(tmp)):
                    return
                successes += 1
        except Exception as exc:
            logging.warning("%s: %s", source, type(exc).__name__)
            if not check:
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO cooldown VALUES(?,?)",
                        (source, time.time() + 1800),
                    )
                if db.execute(
                    "SELECT 1 FROM pending GROUP BY source HAVING count(*)=3"
                ).fetchone():
                    raise
        attempts += 1
        if attempts >= 4:
            break
    if check or (attempts and not successes):
        raise RuntimeError("No accessible Metro Royale source")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--local", type=Path, nargs="+")
    logging.basicConfig(level=logging.INFO)
    args = parser.parse_args()
    db = connect()
    if args.check:
        cycle(db, None, check=True)
        return
    if args.local:
        target = Path("metro.highlight.mp4")
        if target.exists():
            parser.error(f"Уже существует {target}")
        with tempfile.TemporaryDirectory() as tmp:
            best = 0
            for i, path in enumerate(dict.fromkeys(p.resolve() for p in args.local)):
                folder = Path(tmp) / str(i)
                folder.mkdir()
                scenes = collect(
                    path,
                    folder,
                    profile(db),
                    3,
                    accept=preference_filter(db),
                )
                paths = [r[3] for r in sorted(scenes, key=lambda r: r[0])]
                best = max(best, len(paths))
                if len(paths) == 3:
                    print(target, join(paths, target))
                    return
            parser.error(f"В лучшем исходнике {best} эпизодов из 3")
    owner = int(os.environ["OWNER_ID"])
    if args.worker:
        try:
            cycle(db, owner)
        except Exception as exc:
            logging.warning("Search: %s", type(exc).__name__)
            raise SystemExit(1)
        return
    if api("getWebhookInfo").get("url"):
        raise RuntimeError("Telegram webhook active")
    guard.supervise(str(Path(__file__).resolve()), db, api, owner, poll)


if __name__ == "__main__":
    main()
