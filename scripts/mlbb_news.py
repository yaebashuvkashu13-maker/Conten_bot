"""Private owner moderation for MLBB channel posts."""
import datetime as dt
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from difflib import SequenceMatcher

import requests

CONFIG = Path("/etc/metro-news.json")
DB = "news.sqlite3"
MSK = dt.timezone(dt.timedelta(hours=3))
LIMIT = 5


def day():
    return dt.datetime.now(MSK).date().isoformat()


def connect():
    db = sqlite3.connect(DB, timeout=10)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS news(
            code TEXT PRIMARY KEY, created REAL, title TEXT, text TEXT, photo TEXT,
            state TEXT DEFAULT 'ready', msg INTEGER UNIQUE, sent_day TEXT, target TEXT);
        CREATE TABLE IF NOT EXISTS edits(
            post INTEGER PRIMARY KEY, prompt INTEGER UNIQUE, photo INTEGER, version INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS runs(day TEXT PRIMARY KEY, status TEXT);
    """)
    return db


def apify(config, path, **kwargs):
    response = requests.request("POST" if "json" in kwargs else "GET",
        "https://api.apify.com/v2/" + path,
        headers={"Authorization": "Bearer " + config["token"]},
        timeout=(10, 250), allow_redirects=False, **kwargs)
    if response.status_code not in (200, 201):
        raise RuntimeError("API " + str(response.status_code))
    return response.json()


def collect(config, db):
    plan = apify(config, "users/me")["data"]["plan"]
    limits = apify(config, "users/me/limits")["data"]
    if (float(plan["monthlyBasePriceUsd"]) != 0 or
            min(float(plan["monthlyUsageCreditsUsd"]), float(limits["limits"]["maxMonthlyUsageUsd"]))
            - float(limits["current"]["monthlyUsageUsd"]) < .20):
        return "free_limit"
    with db:
        if not db.execute("INSERT OR IGNORE INTO runs VALUES(?, 'started')", (day(),)).rowcount:
            return "already"
    rows = apify(config, "acts/apify~instagram-post-scraper/run-sync-get-dataset-items",
        params={"maxTotalChargeUsd": "0.15", "timeout": 220, "limit": 50},
        json={"username": config["sources"], "resultsLimit": 5, "skipPinnedPosts": True,
              "onlyPostsNewerThan": "1 day", "dataDetailLevel": "detailedData"})
    count = 0
    for row in rows:
        try:
            count += ingest(db, row)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return f"received={len(rows)} selected={count}"


def ingest(db, row):
    code = row["shortCode"]
    created = dt.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
    caption = row["caption"].strip()
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{4,40}", code) or not 0 <= time.time()-created <= 86400
            or row.get("isSponsored") or re.search(
            r"giveaway|top[ -]?up|whatsapp|promo code|joki|wa\.me|link (di|in) bio|купить|реклам|#ad\b",
            caption, re.I)):
        return 0
    title = " ".join(re.sub(r"https?://\S+|[#@]\S+", "", caption).split())[:650]
    if len(title) < 14 or not re.search(
            r"skin|hero|event|patch|buff|nerf|revamp|starlight|update|collab|leak|m[0-9] world|mpl|"
            r"нов|скин|геро|событи|патч|сезон|баланс|облик|турнир|утечк", title, re.I):
        return 0
    for old, in db.execute("SELECT title FROM news WHERE created>?", (time.time()-7*86400,)):
        if SequenceMatcher(None, old.casefold(), title.casefold()).ratio() >= .80:
            return 0
    photo = row.get("displayUrl") or ""
    if not re.fullmatch(r"https://[\w.-]+\.(cdninstagram\.com|fbcdn\.net)/\S+", photo):
        photo = ""
    with db:
        return db.execute("INSERT OR IGNORE INTO news(code,created,title,photo) VALUES(?,?,?,?)",
                          (code, created, title, photo)).rowcount


def render(title, code):
    if not re.search("[а-яА-Я]", title):
        r = requests.get("https://translate.googleapis.com/translate_a/single",
            params=dict(client="gtx", sl="auto", tl="ru", dt="t", q=title), timeout=12)
        r.raise_for_status()
        title = "".join(x[0] for x in r.json()[0] if x[0])
    if not re.search("[а-яА-Я]", title):
        raise ValueError("translation")
    label = "⚠️ Слухи MLBB" if re.search("утеч|слив|слух|инсайд|leak", title, re.I) else "⚡ Mobile Legends"
    return f"{label}\n\n{title[:800]}\n\nИсточник https://www.instagram.com/p/{code}/"


def used(db):
    return db.execute("SELECT count(*) FROM news WHERE sent_day=?", (day(),)).fetchone()[0]


def previews(db, owner, api, channel):
    slots = LIMIT - used(db) - db.execute(
        "SELECT count(*) FROM news WHERE state='review' AND target=?", (channel,)).fetchone()[0]
    if slots <= 0:
        return
    for code, title, photo in db.execute(
            "SELECT code,title,photo FROM news WHERE state='ready' ORDER BY created DESC").fetchall():
        try:
            body = render(title, code)
        except Exception:
            logging.warning("News translation failed")
            continue
        args = dict(chat_id=owner, reply_markup=keyboard(code))
        if photo:
            try:
                msg = api("sendPhoto", json=dict(args, photo=photo, caption=body))
            except RuntimeError as err:
                if "HTTP 400" not in str(err):
                    raise
                photo = ""
        if not photo:
            msg = api("sendMessage", json=dict(args, text=body))
        with db:
            db.execute("UPDATE news SET state='review',msg=?,text=?,target=? WHERE code=?",
                       (msg["message_id"], body, channel, code))
        slots -= 1
        if not slots:
            break
        time.sleep(1.2)


def keyboard(code, version=0):
    suffix = f":{version}" if version else ""
    return {"inline_keyboard": [
        [dict(text="✏️ Изменить описание", callback_data="news:edit:"+code)],
        [dict(text="✅ Опубликовать", callback_data="news:yes:"+code+suffix),
         dict(text="❌ Отклонить", callback_data="news:no:"+code+suffix)]]}


def upgrade_buttons(db, owner, api, channel):
    updated = 0
    rows = db.execute("""SELECT code, msg FROM news WHERE state='review' AND target=?
        AND created>=? AND msg NOT IN (SELECT post FROM edits)""",
        (channel, time.time()-36*3600)).fetchall()
    for code, post in rows:
        try:
            api("editMessageReplyMarkup", json=dict(chat_id=owner, message_id=post,
                reply_markup=keyboard(code)))
            with db:
                db.execute("INSERT OR IGNORE INTO edits(post) VALUES(?)", (post,))
            updated += 1
        except Exception:
            logging.warning("News keyboard refresh failed")
    logging.info("News editor updated=%d pending=%d", updated, len(rows))


def ask_edit(db, msg, owner, api):
    post = msg["message_id"]
    result = api("sendMessage", json=dict(chat_id=owner, reply_parameters={"message_id": post},
        text="Ответь на это сообщение новым описанием. Ссылка на источник останется только в предпросмотре. "
             "Для отмены ответь /cancel.",
        reply_markup=dict(force_reply=True, input_field_placeholder="Новое описание")))
    db.execute("""INSERT INTO edits(post,prompt,photo) VALUES(?,?,?)
        ON CONFLICT(post) DO UPDATE SET prompt=excluded.prompt, photo=excluded.photo""",
        (post, result["message_id"], bool(msg.get("photo"))))
    return "Жду ответ с новым описанием"


def edit_reply(db, msg, owner, api, channel):
    prompt = msg.get("reply_to_message", {}).get("message_id")
    if (not prompt or owner <= 0 or msg.get("from", {}).get("id") != owner
            or msg.get("chat", {}).get("id") != owner):
        return False
    row = db.execute("""SELECT code,post,edits.photo,news.text,state,created
        FROM edits JOIN news ON news.msg=edits.post WHERE prompt=? AND target=?""",
        (prompt, channel)).fetchone()
    if not row:
        return False
    code, post, photo, previous, state, created = row

    def notify(text):
        api("sendMessage", json=dict(chat_id=owner, text=text, reply_parameters={"message_id": post}))
        return True

    if state != "review" or created < time.time()-36*3600:
        return notify("Новость уже обработана или устарела.")
    text = msg.get("text", "").strip()
    if text == "/cancel":
        with db:
            db.execute("UPDATE edits SET prompt=NULL WHERE post=?", (post,))
        return notify("Правка отменена.")
    source = f"Источник https://www.instagram.com/p/{code}/"
    body = text.removesuffix(source).strip()
    if not body or body.startswith("/"):
        return notify("Нужен текст. Ответь ещё раз на запрос описания.")
    body += "\n\n" + source
    if len(body.encode("utf-16-le")) // 2 > (1024 if photo else 4096):
        return notify("Слишком длинно. Сократи текст и ответь на тот же запрос.")
    if body == previous:
        return notify("Текст не изменился.")
    args = dict(chat_id=owner, message_id=post, reply_markup=keyboard(code, prompt))
    args["caption" if photo else "text"] = body
    try:
        api("editMessageCaption" if photo else "editMessageText", json=args)
    except Exception:
        return notify("Не удалось подтвердить правку. Проверь пост и нажми «Изменить описание» ещё раз.")
    with db:
        db.execute("UPDATE news SET text=? WHERE msg=? AND state='review'", (body, post))
        db.execute("UPDATE edits SET prompt=NULL,version=? WHERE post=?", (prompt, post))
    return notify("✅ Описание обновлено. Проверь пост выше и нажми «Опубликовать».")


def decide(db, q, owner, api, channel):
    msg = q.get("message", {})
    match = re.fullmatch(r"news:(yes|no|edit):([\w-]{4,40})(?::([0-9]{1,12}))?", q.get("data", ""))
    if (not match or q.get("from", {}).get("id") != owner or
            msg.get("chat", {}).get("id") != owner or owner <= 0):
        return "Нет доступа"
    action, code, version = match.groups()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state,created,text FROM news WHERE code=? AND msg=? AND target=?",
                         (code, msg.get("message_id"), channel)).fetchone()
        if not row or row[0] != "review":
            return "Уже обработано или устарело"
        if row[1] < time.time()-36*3600:
            action = "expired"
        elif action == "edit":
            return ask_edit(db, msg, owner, api)
        else:
            current = db.execute("SELECT version FROM edits WHERE post=?", (msg["message_id"],)).fetchone()
            if int(version or 0) != (current[0] if current else 0):
                return "Проверь обновлённый пост"
        if action == "yes" and used(db) >= LIMIT:
            return "Сегодня уже 5 публикаций"
        if action == "yes":
            footer = f"\n\nИсточник https://www.instagram.com/p/{code}/"
            body = (row[2] or "").removesuffix(footer).rstrip()
            if not body or not row[2].endswith(footer):
                return "Проверь описание и сохрани его заново"
        db.execute("UPDATE news SET state=?,sent_day=? WHERE code=?",
                   ("sending" if action=="yes" else action, day() if action=="yes" else None, code))
    status = "Отклонено" if action == "no" else "Устарело"
    if action == "yes":
        # Persist reservation before the network call. Never retry ambiguous delivery.
        try:
            if msg.get("photo"):
                api("copyMessage", json=dict(chat_id=channel, from_chat_id=owner,
                    message_id=msg["message_id"], caption=body))
            else:
                api("sendMessage", json=dict(chat_id=channel, text=body))
        except Exception:
            status = "Проверь канал · отправка не подтверждена"
        else:
            with db:
                db.execute("UPDATE news SET state='sent' WHERE code=?", (code,))
            status = "✅ Опубликовано"
    api("editMessageReplyMarkup", json=dict(chat_id=owner, message_id=msg["message_id"],
        reply_markup={"inline_keyboard":[[dict(text=status, callback_data="news:done")]]}))
    return status


def handle(update, owner, api):
    q = update.get("callback_query", {})
    msg = update.get("message", {})
    if not q.get("data", "").startswith("news:") and not msg.get("reply_to_message"):
        return False
    if not CONFIG.exists():
        return False
    try:
        channel = json.loads(CONFIG.read_text())["channel"]
        db = connect()
        try:
            if msg:
                return edit_reply(db, msg, owner, api, channel)
            status = decide(db, q, owner, api, channel)
        finally:
            db.close()
        api("answerCallbackQuery", json=dict(callback_query_id=q["id"], text=status))
    except Exception as exc:
        logging.warning("News callback: %s", type(exc).__name__)
    return True


def loop(owner, api):
    db = connect()
    config = json.loads(CONFIG.read_text())
    if owner <= 0 or not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", config["channel"]):
        return
    logging.info("News moderation started")
    upgrade_buttons(db, owner, api, config["channel"])
    while True:
        try:
            with db:
                db.execute("DELETE FROM news WHERE created<?", (time.time()-7*86400,))
                db.execute("DELETE FROM edits WHERE NOT EXISTS (SELECT 1 FROM news WHERE msg=post)")
                db.execute("UPDATE news SET state='expired' WHERE created<? AND state IN ('review','ready')",
                           (time.time()-36*3600,))
            today = day()
            if not db.execute("SELECT 1 FROM runs WHERE day=?", (today,)).fetchone():
                try:
                    result = collect(config, db)
                except Exception as exc:
                    result = "error " + (str(exc) if type(exc) is RuntimeError else type(exc).__name__)
                with db:
                    db.execute("INSERT OR REPLACE INTO runs VALUES(?,?)", (today, result))
                logging.info("News collection %s", result)
            previews(db, owner, api, config["channel"])
        except Exception as exc:
            logging.warning("News worker: %s", type(exc).__name__)
        time.sleep(60)


def start(owner, api):
    if CONFIG.exists():
        threading.Thread(target=loop, args=(owner, api), daemon=True).start()

