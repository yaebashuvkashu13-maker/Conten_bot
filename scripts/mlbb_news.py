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
        args = dict(chat_id=owner, reply_markup={"inline_keyboard": [[
            dict(text="✅ Опубликовать", callback_data="news:yes:"+code),
            dict(text="❌ Отклонить", callback_data="news:no:"+code)]]})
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


def decide(db, q, owner, api, channel):
    msg = q.get("message", {})
    match = re.fullmatch(r"news:(yes|no):([\w-]{4,40})", q.get("data", ""))
    if (not match or q.get("from", {}).get("id") != owner or
            msg.get("chat", {}).get("id") != owner or owner <= 0):
        return "Нет доступа"
    action, code = match.groups()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state,created FROM news WHERE code=? AND msg=? AND target=?",
                         (code, msg.get("message_id"), channel)).fetchone()
        if not row or row[0] != "review":
            return "Уже обработано или устарело"
        if row[1] < time.time()-36*3600:
            action = "expired"
        if action == "yes" and used(db) >= LIMIT:
            return "Сегодня уже 5 публикаций"
        db.execute("UPDATE news SET state=?,sent_day=? WHERE code=?",
                   ("sending" if action=="yes" else action, day() if action=="yes" else None, code))
    status = "Отклонено" if action == "no" else "Устарело"
    if action == "yes":
        # Persist reservation before the network call. Never retry ambiguous delivery.
        try:
            api("copyMessage", json=dict(chat_id=channel, from_chat_id=owner,
                message_id=msg["message_id"], reply_markup={"inline_keyboard":[]}))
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
    if not q.get("data", "").startswith("news:"):
        return False
    try:
        db = connect()
        status = decide(db, q, owner, api, json.loads(CONFIG.read_text())["channel"])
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
    while True:
        try:
            with db:
                db.execute("DELETE FROM news WHERE created<?", (time.time()-7*86400,))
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
