"""One private Telegram chat, four independent workers. Run from the repository root."""

import argparse
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

import metro_guard as guard
import metro_pipeline as pipeline
import sys
import numpy as np
import requests
from metro_mix import collect, join
from pubg_metro_royale_gate import title_metro_hint
from yt_dlp import YoutubeDL

DB = "mlbb-only.sqlite3" if pipeline.MLBB else "metro-visual.sqlite3"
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
if pipeline.MLBB:
    REASONS = {
        "run": "Беготня",
        "hero": "Другой герой",
        "nokill": "Нет серии",
        "enemy": "Чужая серия",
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
    if pipeline.MLBB:
        # Keep callbacks from previous games out of this database.
        with db:
            db.execute(
                "INSERT OR IGNORE INTO clips(id,source) VALUES(1000000000,'mlbb-reserved')"
            )
    pipeline.init(db)
    return db


def profile(db):
    weights = np.zeros(4)
    weights[:3] = pipeline.history.prior(db)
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
    import mlbb_news
    db = connect()
    mlbb_news.start(owner, api)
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
                if mlbb_news.handle(update, owner, api):
                    with db:
                        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"] + 1,))
                    continue
                pipeline.control(db, sys.modules[__name__], update, owner)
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
            distance = np.linalg.norm((point - example) * scale)
            explicit = bool(set(reasons) & {"nokill", "run", "loot", "menu", "npc"})
            if distance < 0.22:
                votes.append((distance, vote, explicit))
        nearest = sorted(votes)[:5]
        if len(nearest) >= 2 and all(
            v < 0 and explicit and d < 0.12 for d, v, explicit in nearest[:2]
        ):
            return False
        return len(nearest) < 3 or sum(v for _, v, _ in nearest) > -3

    return accept


def deliver(db, owner):
    # Give the owner time to rate a video before sending another from that source.
    if pipeline.MLBB:
        rows = db.execute("""
        SELECT * FROM pending WHERE source=(
          SELECT p.source FROM pending p JOIN jobs j ON j.id=p.source
          JOIN ml_dates dates ON dates.id=p.source AND dates.uploaded>='20260101'
          WHERE p.source NOT IN (SELECT source FROM holds)
          AND p.source NOT IN (SELECT source FROM rejected_recordings)
          GROUP BY p.source HAVING count(*)>=3 OR j.state IN ('done','failed')
          ORDER BY min(p.rowid) LIMIT 1)
        ORDER BY start LIMIT 3""").fetchall()
        weights = profile(db)[0]
        rows.sort(
            key=lambda r: json.loads(r[4])[0]
            + 0.15 * np.tanh(weights @ np.array(json.loads(r[4]))),
            reverse=True,
        )
    else:
        rows = db.execute(
            """
        SELECT * FROM pending WHERE source=(
            SELECT source FROM pending WHERE source NOT IN (SELECT source FROM holds)
            AND source NOT IN (SELECT source FROM rejected_recordings)
            AND source NOT IN (
              SELECT b.source FROM batches b JOIN clips a ON a.id=b.first_id
              JOIN clips c ON c.id=b.second_id JOIN clips d ON d.id=b.third_id
              WHERE b.stamp>? AND (a.vote=0 OR c.vote=0 OR d.vote=0))
            GROUP BY source HAVING count(*)>=3
            ORDER BY min(rowid) LIMIT 1
        ) ORDER BY start LIMIT 3
    """,
            (time.time() - 600,),
        ).fetchall()
    for source, file, *_ in rows:
        if not Path(file).is_file():
            with db:
                db.execute("DELETE FROM pending WHERE file=?", (file,))

            return False
    if len(rows) < (1 if pipeline.MLBB else 3):
        return False
    source = rows[0][0]
    origin = db.execute(
        "SELECT platform,url FROM jobs WHERE id=?", (source,)
    ).fetchone()
    accept = (lambda x: True) if pipeline.MLBB else preference_filter(db)
    rejected_files = [(row[1],) for row in rows if not accept(json.loads(row[4]))]
    if rejected_files:
        with db:
            db.executemany("DELETE FROM pending WHERE file=?", rejected_files)
        for (f,) in rejected_files:
            if Path(f).parent == pipeline.QUEUE:
                Path(f).unlink(missing_ok=True)
        return False
    guard.progress("delivery")
    paths = [Path(row[1]) for row in rows]
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "metro.mp4"
        try:
            duration = (
                join(paths, output, flexible=True)
                if pipeline.MLBB
                else join(paths, output)
            )
        except Exception:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO holds VALUES(?,?)",
                    (source, "ошибка монтажа"),
                )
            raise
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
                if not origin or origin[0] == "YouTube":
                    links.append(f"{i}. https://youtu.be/{source}?t={int(start)}")
                else:
                    if i == 1:
                        links.append(origin[1] if origin[0] != "Архив" else "Архив")
                    links.append(f"{i}. {int(start)//60}:{int(start)%60:02d}")
                keyboard.append(
                    [
                        {
                            "text": f"{i} {ACTIONS[action]}",
                            "callback_data": f"{action}:{key}",
                        }
                        for action in ("yes", "no", "why")
                    ]
                )
        if pipeline.rejected(db, source):
            return False
        with db:
            db.execute(
                "INSERT INTO holds VALUES(?,?)", (source, "отправка не подтверждена")
            )
        title = "Metro Royale"
        if pipeline.MLBB:
            hero = db.execute(
                "SELECT name FROM ml_heroes WHERE id=?", (source,)
            ).fetchone()[0]
            series = ", ".join(
                {-0.5: "Triple Kill", 0: "Maniac", 0.5: "Savage"}[json.loads(r[4])[0]]
                for r in rows
            )
            title = f"MLBB · {hero} · {series}"
        with output.open("rb") as stream:
            api(
                "sendVideo",
                files={"video": stream},
                data={
                    "chat_id": owner,
                    "supports_streaming": "true",
                    "caption": f"{title} • {duration:.1f} с\n" + "\n".join(links),
                    "reply_markup": json.dumps({"inline_keyboard": keyboard}),
                },
            )
        with db:
            db.execute("DELETE FROM holds WHERE source=?", (source,))
            db.executemany("UPDATE clips SET sent=1 WHERE id=?", [(k,) for k in keys])
            db.executemany(
                "DELETE FROM pending WHERE file=?", [(str(p),) for p in paths]
            )
            stamp = time.time()
            db.execute("INSERT INTO deliveries VALUES(?)", (stamp,))
            db.execute(
                "INSERT INTO batches VALUES(?,?,?,?,?)",
                (source, stamp, *keys, *([None] * (3 - len(keys)))),
            )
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
    if info.get("is_live") or info.get("live_status") in (
        "is_live",
        "is_upcoming",
        "post_live",
    ):
        return "Только завершённые записи"
    if not incomplete and not 30 <= (info.get("duration") or 0) <= 14400:
        return "Только записи от 30 секунд до 4 часов"


def search():
    queries = [
        "PUBG Mobile Metro Royale gameplay no commentary",
        "ПУБГ Мобайл Метро Рояль соло против сквадов",
        "PUBG Mobile Metro Royale solo vs squad",
        "PUBG Mobile Metro Royale полный стрим",
        "PUBG Mobile Metro Royale stream replay",
    ]
    query = os.getenv("PUBG_QUERY") or queries[int(time.time() // 900) % len(queries)]
    with YoutubeDL({"extract_flat": True, "quiet": True, "socket_timeout": 30}) as ydl:
        entries = ydl.extract_info("ytsearch30:" + query, download=False)["entries"]
    return list(entries)


def check_search():
    if not any(e and title_metro_hint(e.get("title")) for e in search()):
        raise RuntimeError("No matching search results")
    print("Metro search OK")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=pipeline.ROLES)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--local", type=Path, nargs="+")
    logging.basicConfig(level=logging.INFO)
    args = parser.parse_args()
    db = connect()
    if args.check:
        check_search()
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
    if args.stage:
        pipeline.worker(args.stage, db, sys.modules[__name__])
        return
    pipeline.supervise(str(Path(__file__).resolve()), db, sys.modules[__name__], owner)


if __name__ == "__main__":
    main()
