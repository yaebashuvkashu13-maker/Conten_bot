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
    CREATE TABLE IF NOT EXISTS reels(id INTEGER PRIMARY KEY,msg INTEGER UNIQUE,state TEXT,
        title TEXT,slot INTEGER UNIQUE,ref TEXT,cleaned INTEGER DEFAULT 0);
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
    if pipeline.MLBB:
        vk_start(owner)
    mlbb_news.start(owner, api)
    if pipeline.MLBB:
        with db:
            db.execute("UPDATE reels SET state='check' WHERE state='sending'")
        threading.Thread(target=publisher,args=(owner,),daemon=True).start()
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
                msg=update.get("message",{})
                if (pipeline.MLBB and owner>0 and msg.get("text")=="/vk" and
                        msg.get("from",{}).get("id")==owner==msg.get("chat",{}).get("id")):
                    api("sendMessage",json=dict(chat_id=owner,text="Вход VK ID · ссылка действует 10 минут. Не пересылай её.",
                        reply_markup=dict(inline_keyboard=[[dict(text="Подключить ВК",url=vk_link(owner))]])))
                if mlbb_news.handle(update, owner, api):
                    with db:
                        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"] + 1,))
                    continue
                q=update.get("callback_query",{})
                if q.get("data","").startswith("reel:"):
                    with db:
                        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"]+1,))
                    status=reel_action(db,q,owner)
                    api("answerCallbackQuery",json=dict(callback_query_id=q["id"],text=status))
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
        if not available(db) or shutil.disk_usage(".").free < 5*1024**3:
            return False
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
            OUT.mkdir(exist_ok=True)
            shutil.copyfile(output,OUT/f"{keys[0]}.mp4")
            keyboard.append(choices(keys[0],"new"))
        with output.open("rb") as stream:
            receipt=api(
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
            if pipeline.MLBB:
                db.execute("INSERT INTO reels(id,msg,state,title) VALUES(?,?,'new',?)",
                           (keys[0],receipt['message_id'],title))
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
    rows.extend(r for r in old if r and r[0].get("callback_data","").startswith("reel:"))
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


import datetime as dt
import threading
import shutil
MSK = dt.timezone(dt.timedelta(hours=3))
OUT = Path("social-review")


def available(db):
    n = db.execute("SELECT count(*) FROM reels").fetchone()[0]
    if n and n % 10 == 0:
        last = db.execute("SELECT state FROM reels ORDER BY msg DESC LIMIT 10").fetchall()
        if any(s in ("new","liked") for s, in last):
            return False
    return True


def choices(key, state, slot=None):
    if slot:
        label = "Заявка · " + dt.datetime.fromtimestamp(slot,MSK).strftime("%d.%m %H:%M МСК")
        items = [(label,"info")]
    elif state=="skip":
        items = [("Пропущено","info")]
    elif state=="liked":
        items = [("Опубликовать · YouTube + Instagram","publish"),("Пропустить","skip")]
    else:
        items = [("❤️ Весь ролик","like"),("Пропустить ролик","skip")]
    return [dict(text=t,callback_data=f"reel:{a}:{key}") for t,a in items]


def book(db, now):
    midnight=dt.datetime.fromtimestamp(now,MSK).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    if db.execute("SELECT COUNT(*) FROM reels WHERE slot>=?", (midnight,)).fetchone()[0]>=3:
        return None
    return now


def reel_action(db,q,owner):
    msg=q.get("message",{})
    m=re.fullmatch(r"reel:(like|skip|publish|info):(\d+)",q.get("data",""))
    if not m or owner<=0 or q["from"]["id"]!=owner or msg["chat"]["id"]!=owner:
        return "Недоступно"
    action,k=m.groups()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT state,slot FROM reels WHERE id=? AND msg=?", (k,msg["message_id"])).fetchone()
        if not row:
            return "Видео не найдено"
        state,slot=row
        if state in ("new","liked"):
            if action=="publish" and state=="liked":
                slot=book(db,time.time())
                if slot is None:
                    return "Сегодня уже 3 ролика. Повтори завтра по Москве."
                state="queued"
            elif action=="like":
                state="liked"
            elif action=="skip":
                state="skip"
            db.execute("UPDATE reels SET state=?,slot=? WHERE id=?", (state,slot,k))
    rows=[r for r in msg["reply_markup"]["inline_keyboard"] if not r[0]["callback_data"].startswith("reel:")]
    rows.append(choices(k,state,slot))
    if rows!=msg["reply_markup"]["inline_keyboard"]:
        api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=msg["message_id"],reply_markup=dict(inline_keyboard=rows)))
    return {"queued":"В очереди","liked":"Ролик понравился","skip":"Пропущено","submitted":"Передано в Zernio","check":"Проверь Zernio"}.get(state,"Обрабатывается")


def publish_reel(k,title):
    import mlbb_news
    token=json.loads(mlbb_news.CONFIG.read_text())["zernio"]
    def z(path,body=None):
        response=requests.request("GET" if body is None else "POST","https://zernio.com/api/v1/"+path,
            headers={"Authorization":"Bearer "+token,**({"Idempotency-Key":f"mlbb-reel-{k}"} if path=="posts" else {})},json=body,timeout=90,allow_redirects=False)
        response.raise_for_status()
        return response.json()
    accounts=z("accounts/health")["accounts"]
    targets=[]
    for p in ("youtube","instagram"):
        account,=[a for a in accounts if a["platform"]==p and a.get("canPost") is True
                  and a.get("tokenValid") is not False and not a.get("needsReconnect")]
        target=dict(platform=p,accountId=account["accountId"])
        if p=="youtube":
            target["platformSpecificData"]=dict(title=title[:95],visibility="public")
        targets.append(target)
    path=OUT/f"{k}.mp4"
    media=z("media/presign",dict(filename=path.name,contentType="video/mp4",size=path.stat().st_size))
    with path.open("rb") as f:
        r=requests.put(media["uploadUrl"],data=f,headers={"Content-Type":"video/mp4"},timeout=150,allow_redirects=False)
        if not 200<=r.status_code<300:
            raise ValueError("upload")
    data=z("posts",dict(content=title+" #MLBB #MobileLegends #Shorts",platforms=targets,
        publishNow=True,externalId=f"mlbb-reel-{k}",mediaItems=[dict(type="video",url=media["publicUrl"])]))
    post=data.get("post") or {}
    if not post.get("_id") or post.get("status") in ("failed","partial","draft") or data.get("errors"):
        raise ValueError("verify")
    return post["_id"]


def reconcile(db,owner):
    import mlbb_news
    for k,msg,ref,slot in db.execute("SELECT id,msg,ref,slot FROM reels WHERE state='submitted'").fetchall():
        token=json.loads(mlbb_news.CONFIG.read_text())["zernio"]
        r=requests.get("https://zernio.com/api/v1/posts/"+ref,
                       headers={"Authorization":"Bearer "+token},timeout=12,allow_redirects=False)
        r.raise_for_status()
        post=r.json()["post"]
        targets={a["platform"]:a for a in post["platforms"]}
        done=all(targets.get(p,{}).get("status")=="published" for p in ("youtube","instagram"))
        if not done and post["status"] not in ("failed","partial") and time.time()-slot<3600:
            continue
        lines=[]
        for p in ("youtube","instagram"):
            entry=targets.get(p,{})
            lines.append(p+" · "+(entry.get("platformPostUrl") or "опубликовано"
                         if entry.get("status")=="published" else "проверь Zernio"))
        api("sendMessage",json=dict(chat_id=owner,text="\n".join(lines),reply_parameters=dict(message_id=msg,allow_sending_without_reply=True)))
        with db:
            db.execute("UPDATE reels SET state=? WHERE id=?",("published" if done else "check",k))


def publisher(owner):
    next_check=0
    db=sqlite3.connect(DB,timeout=15)
    while True:
        try:
            for k, in db.execute("SELECT id FROM reels WHERE state IN ('skip','published') AND cleaned=0").fetchall():
                (OUT/f"{k}.mp4").unlink(missing_ok=True)
                with db:
                    db.execute("UPDATE reels SET cleaned=1 WHERE id=?", (k,))
            with db:
                row=db.execute("""UPDATE reels SET state='sending' WHERE id=(
                    SELECT id FROM reels WHERE state='queued' AND slot<=? ORDER BY slot LIMIT 1)
                    RETURNING id,title,msg,slot""",(time.time(),)).fetchone()
            if row:
                k,title,msg,slot=row
                try:
                    if dt.datetime.fromtimestamp(slot,MSK).date()!=dt.datetime.now(MSK).date():
                        raise ValueError("expired")
                    ref=publish_reel(k,title)
                    state,note="submitted","Передано в Zernio · YouTube и Instagram"
                except Exception:
                    ref,state,note=None,"check","⚠️ Проверь Zernio. Отправка не подтверждена, автоматического повтора нет."
                with db:
                    db.execute("UPDATE reels SET state=?,ref=? WHERE id=?", (state,ref,k))
                api("sendMessage",json=dict(chat_id=owner,text=note,reply_parameters=dict(message_id=msg)))
            if time.monotonic()>=next_check:
                next_check=time.monotonic()+60
                reconcile(db,owner)
        except Exception as e:
            logging.warning("Video scheduler %s",type(e).__name__)
        time.sleep(4)


import base64
import hashlib
import secrets
from urllib.parse import urlencode, urlsplit, parse_qs
from http.server import BaseHTTPRequestHandler, HTTPServer

VK_APP="54982475"
VK_RETURN="https://arvicontentbot.duckdns.org/vk/callback"
vk_lock=threading.Lock()
vk_sessions={}


def vk_link(owner):
    state=secrets.token_urlsafe(32)
    verifier=secrets.token_urlsafe(48)
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with vk_lock:
        vk_sessions.clear()
        vk_sessions[state]=(time.monotonic()+600,verifier,owner)
    return "https://id.vk.com/authorize?"+urlencode(dict(client_id=VK_APP,redirect_uri=VK_RETURN,
        response_type="code",scope="video wall",state=state,code_challenge=challenge,code_challenge_method="S256"))


def vk_result(params):
    state=params.get("state","")
    with vk_lock:
        session=vk_sessions.pop(state,None)
    if not session or session[0]<time.monotonic():
        return 400,"Ссылка недействительна. Запроси /vk в боте."
    _,verifier,owner=session
    message="ВК не выдал доступ. Проверь разрешения приложения для видео и стены."
    try:
        if params.get("code") and params.get("device_id") and not params.get("error"):
            token=requests.post("https://id.vk.com/oauth2/auth",timeout=15,allow_redirects=False,data=dict(
                grant_type="authorization_code",client_id=VK_APP,redirect_uri=VK_RETURN,code=params["code"],
                device_id=params["device_id"],state=state,code_verifier=verifier)).json()
            if token.get("access_token") and token.get("state",state)==state:
                errors={}
                def call(method,**kw):
                    result=requests.post("https://api.vk.com/method/"+method,timeout=12,allow_redirects=False,
                        data=dict(access_token=token["access_token"],v="5.199",**kw)).json()
                    code=(result.get("error") or {}).get("error_code")
                    if type(code) is int:
                        errors[method]=code
                        return None
                    return result.get("response")
                perms=call("account.getAppPermissions")
                group=call("groups.getById",group_ids="234820335",fields="admin_level,is_admin")
                groups=group.get("groups",[]) if isinstance(group,dict) else group or []
                admin=any(g.get("id")==234820335 and (g.get("admin_level") or 0)>=2 for g in groups)
                if admin and isinstance(perms,int) and perms & 8208 == 8208:
                    path=Path("vk-session.tmp")
                    with path.open("w") as f:
                        os.fchmod(f.fileno(),0o600)
                        json.dump(dict(access_token=token["access_token"],refresh_token=token.get("refresh_token"),
                            device_id=params["device_id"],expires=time.time()+int(token.get("expires_in",0))),f)
                    path.replace("vk-session.json")
                    message="ВК · Права video и wall и управление сообществом подтверждены. Публикация пока выключена."
                else:
                    def permission(bit):
                        if type(perms) is not int:
                            return "не удалось проверить"
                        return "да" if perms & bit else "нет"
                    role="не удалось проверить"
                    for g in groups:
                        if g.get("id")==234820335 and not admin:
                            if type(g.get("admin_level")) is int or g.get("is_admin")==0:
                                role="нет"
                    if admin:
                        role="да"
                    message=(f"Вход выполнен. Публикация ВК выключена.\n"
                             f"Видео — {permission(16)}. Стена — {permission(8192)}.\n"
                             f"Редактор или администратор клуба 234820335 — {role}.")
                    for method,code in errors.items():
                        message+=f"\n{method} — ошибка ВК {code}."
    except Exception:
        message="Проверка ВК не завершилась. Запроси новую ссылку через /vk."
    api("sendMessage",json=dict(chat_id=owner,text=message))
    return 200,"Результат отправлен в Telegram. Можно закрыть страницу."


class VKCallback(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        try:
            url=urlsplit(self.path)
            if url.path!="/vk/callback":
                return self.send_error(404)
            params=parse_qs(url.query,max_num_fields=20)
            code,msg=vk_result({k:v[0] for k,v in params.items() if len(v)==1})
        except Exception:
            code,msg=400,"Ошибка подключения."
        self.send_response(code)
        self.send_header("Content-Type","text/plain; charset=utf-8")
        self.send_header("Cache-Control","no-store")
        self.end_headers()
        self.wfile.write(msg.encode())


def vk_start(owner):
    server=HTTPServer(("127.0.0.1",18764),VKCallback)
    threading.Thread(target=server.serve_forever,daemon=True).start()


if __name__ == "__main__":
    main()
