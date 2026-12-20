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
        CREATE TABLE IF NOT EXISTS missed(code TEXT, slide INTEGER, PRIMARY KEY(code,slide));
        CREATE TABLE IF NOT EXISTS gallery(
            code TEXT PRIMARY KEY, ids TEXT NOT NULL, mask INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS schedule(
            code TEXT PRIMARY KEY, slot INTEGER UNIQUE NOT NULL, body TEXT NOT NULL, file_id TEXT);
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
    caption = (row.get("caption") or "").strip()
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{4,40}", code) or not 0 <= time.time()-created <= 86400
            or row.get("isSponsored") or re.search(r"#ad\b|giveaway|реклам",caption,re.I)
            or db.execute("SELECT 1 FROM news WHERE code=?", (code,)).fetchone()):
        return 0
    urls = image_urls(row)
    title = " ".join(re.sub(r"https?://\S+|[#@]\S+", "", caption).split())[:650]
    topic = (r"end season sale|m[0-9]+ pass|skin|hero|event|patch|buff|nerf|revamp|starlight|update|"
             r"collab|leak|m[0-9] world|mpl|нов|скин|геро|событи|патч|сезон|баланс|облик|турнир|утечк")
    if (len(title)<14 or not re.search(topic,title,re.I) or PROMOTION.search(title)
            or re.search(r"купить|wa\.me",caption,re.I)):
        # Sale cards can contain the news even when their caption is promotional.
        if not urls or not re.search(r"pass|season|musim|sale|скин|сезон|пропуск",caption,re.I):
            return 0
        descriptions=[]
        try:
            fetch_picture(urls[0],descriptions)
        except Exception:
            return 0
        if not descriptions or not re.search(topic,descriptions[0],re.I):
            return 0
        title=descriptions[0]
    for old, in db.execute("SELECT title FROM news WHERE created>?", (time.time()-7*86400,)):
        if SequenceMatcher(None, old.casefold(), title.casefold()).ratio() >= .80:
            return 0
    photo = json.dumps(urls) if urls else ""
    with db:
        return db.execute("INSERT OR IGNORE INTO news(code,created,title,photo) VALUES(?,?,?,?)",
                          (code, created, title, photo)).rowcount


def translate(title):
    if not re.search("[а-яА-Я]", title):
        r = requests.get("https://translate.googleapis.com/translate_a/single",
            params=dict(client="gtx", sl="auto", tl="ru", dt="t", q=title), timeout=12)
        r.raise_for_status()
        title = "".join(x[0] for x in r.json()[0] if x[0])
    if not re.search("[а-яА-Я]", title):
        raise ValueError("translation")
    return title.strip()


def render(title, code):
    title = translate(title)
    label = "⚠️ Слухи MLBB" if re.search("утеч|слив|слух|инсайд|leak", title, re.I) else "⚡ Mobile Legends"
    return f"{label}\n\n{title[:800]}\n\nИсточник https://www.instagram.com/p/{code}/"


def used(db):
    return db.execute("SELECT count(*) FROM news WHERE sent_day=?", (day(),)).fetchone()[0]


def image_urls(row):
    children = [c.get("displayUrl") for c in row.get("childPosts") or []
                if isinstance(c, dict) and not c.get("videoUrl")]
    urls = row.get("images") or children or [row.get("displayUrl")]
    if not isinstance(urls, list):
        return []
    return list(dict.fromkeys(u for u in urls if isinstance(u, str) and re.fullmatch(
        r"https://[\w.-]+\.(cdninstagram\.com|fbcdn\.net)/\S+", u)))[:20]


def mark_regions(words, width, height):
    """Match small creator labels only. Never remove arbitrary game text."""
    regions = []
    bottom = height
    for i, (word,x,y,w,h) in enumerate(words):
        if not 0.005*height <= h <= 0.055*height:
            continue
        name = word
        right = x+w
        for other,xx,yy,ww,hh in words[i+1:i+2]:
            if 0 <= xx-right <= 2*h and abs(yy-y) < h*.6:
                joined = name + other
                if joined in ("MLDATE","MLUPDATES","OTEPGAMING","STAYCONNECTED"):
                    name, right = joined, xx+ww
        if y > .93*height and name in ("STAYCONNECTED","MOBASUPPLYCOM","MOBASU","OTEPGAMING"):
            bottom = min(bottom, int(height*(.915 if name.startswith("MOBA") else .94)))
        elif name in ("MLDATE","MLUPDATES","OTEPGAMING") and right-x < width*.32:
            # Instagram and video icons precede two of the labels.
            left = x - int((right-x)*{"MLDATE":.51,"OTEPGAMING":.32,"MLUPDATES":.015}[name])
            pad = int(h*(.65 if name=="MLDATE" else .28))+1
            regions.append((max(0,left-2),max(0,y-pad),min(width,right+pad),min(height,y+h+pad)))
    return bottom, regions


def sparse(frame):
    import cv2,subprocess
    h,w = frame.shape[:2]
    scale = min(2, 1600/max(w,h))
    gray = cv2.resize(cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY), None, fx=scale,fy=scale)
    words = []
    for plane in (gray, cv2.threshold(gray,205,255,cv2.THRESH_BINARY)[1]):
        tsv = subprocess.run(["tesseract","stdin","stdout","-l","eng","--psm","11","tsv"],
            input=cv2.imencode(".png",plane)[1].tobytes(),capture_output=True,
            timeout=10,check=True).stdout.decode(errors="replace")
        for line in tsv.splitlines()[1:]:
            parts = line.split("\t",11)
            if len(parts)==12 and parts[0]=="5":
                label = re.sub("[^A-Z0-9]", "", parts[11].upper())
                words.append((label,*(round(int(p)/scale) for p in parts[6:10])))
    return mark_regions(words,w,h)

def clean_image(data):
    import subprocess
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("decode")
    h,w = frame.shape[:2]
    bottom, boxes = sparse(frame)
    if not boxes and bottom==h:
        return data, ""
    mask = np.zeros((h,w),np.uint8)
    for x,y,r,b in boxes:
        mask[y:b,x:r]=255
    if np.count_nonzero(mask) > .035*w*h:
        return data, "⚠️ Проверь водяной знак"
    if boxes:
        frame = cv2.inpaint(frame,mask,3,cv2.INPAINT_TELEA)
    encoded = cv2.imencode(".jpg",frame[:bottom],[cv2.IMWRITE_JPEG_QUALITY,96])[1]
    return encoded.tobytes(), "🧹 Проверь обработку"


def panel_start(gray):
    """Only consider a hard transition to a large white, printed panel."""
    import numpy as np
    h,w = gray.shape
    if w<400 or h<.8*w:
        return None
    white = (gray>230).mean(axis=1)
    for y in np.flatnonzero((white>.94) & (np.roll(white,1)<.70)):
        if not .30*h<y<.82*h or y<.38*w:
            continue
        if white[y:y+4].min()<.9 or white[y-12:y].mean()>.55:
            continue
        if white[y:].mean()<.72 or gray[:y].std()<24:
            continue
        ink = (gray[y:]<110).mean(axis=1)>.05
        if ink.mean()>.80 or np.count_nonzero(ink[1:] & ~ink[:-1])<2:
            continue
        return int(y)
    return None


def read_panel(gray):
    import cv2, subprocess
    if gray.shape[1]>1400:
        scale = 1400/gray.shape[1]
        gray = cv2.resize(gray,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA)
    tsv = subprocess.run(["tesseract","stdin","stdout","-l","eng","--psm","6","tsv"],
        input=cv2.imencode(".png",gray)[1].tobytes(),capture_output=True,timeout=12,
        check=True).stdout.decode(errors="replace")
    words, scores, lines = [], [], set()
    for line in tsv.splitlines()[1:]:
        fields=line.split("\t",11)
        if len(fields)!=12 or fields[0]!="5" or not fields[-1].strip():
            continue
        words.append(fields[-1])
        scores.append(float(fields[10]))
        lines.add(tuple(fields[1:5]))
    if len(words)<6 or len(lines)<2 or sum(scores)/len(scores)<73:
        raise ValueError("uncertain panel")
    return " ".join(words)


PROMOTION = re.compile(
    r"\b(?:whatsapp|giveaway|top[ -]?up|order now|joki|order via|link (?:in|di) bio|"
    r"minsu|mimin|ribu|komentar|like|follow|subscribe|promo code|beli di|dm|wa|"
    r"подписывайтесь|лайк|промокод|закажи|заказать|покупайте|магазине)\b|"
    r"https?://|www\.|\.com\b|@\w|\brp\.?\s*\d",re.I)


def russian_panel(raw):
    sentences = re.split(r"(?<=[.!?])\s+",raw)
    clean = " ".join(s for s in sentences if not PROMOTION.search(s))
    if len(clean)<14 or len(clean)>800:
        raise ValueError("no usable news")
    translated = translate(clean)
    if PROMOTION.search(translated) or len(translated)>780 or len(re.findall("[А-Яа-яЁё]",translated))<10:
        raise ValueError("check translation")
    if re.findall(r"\d+",clean)!=re.findall(r"\d+",translated):
        raise ValueError("numbers changed")
    return translated


# Only an identical, owner-reviewed file may reuse manually verified prices.
REVIEWED = {
    "00c9da31b127fc95243b1de11f4281f24d92da6277576876ae82e17ca8173833": (
        "🔥 Распродажа в конце сезона\n\nСкидки на пропуска M7 и M5 — около 33%.\n\n"
        "💎 M7 Pass — 399 вместо 599 алмазов\n💎 M5 Pass — 599 вместо 899 алмазов\n\n"
        "После покупки сменить выбранную награду нельзя.\n\nКакой пропуск выбрали бы вы?"
    )
}


def adapt_panel(data):
    import cv2, hashlib, numpy as np
    frame = cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR)
    gray = cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
    cut = panel_start(gray)
    if cut is None:
        return None
    text = REVIEWED.get(hashlib.sha256(data).hexdigest())
    if not text:
        text = russian_panel(read_panel(gray[cut:]))
    return cv2.imencode(".jpg",frame[:cut-1],[cv2.IMWRITE_JPEG_QUALITY,97])[1].tobytes(),text


def formatting(body, photo=False):
    if body.split("\n\nИсточник https://www.instagram.com/p/")[0] not in REVIEWED.values():
        return {}
    def units(text):
        return len(text.encode("utf-16-le"))//2
    spans=[]
    for match in re.finditer(r"^[^\n]+|M[57] Pass|(?<=вместо )\d+",body):
        spans.append(dict(type="strikethrough" if match.group().isdigit() else "bold",
                          offset=units(body[:match.start()]),length=units(match.group())))
    return {"caption_entities" if photo else "entities":spans}


def download_picture(url):
    with requests.get(url, timeout=(5,12), allow_redirects=False, stream=True) as resp:
        if resp.status_code!=200 or not resp.headers.get("Content-Type","").startswith("image/"):
            raise ValueError("image unavailable")
        data = resp.raw.read(10_000_001)
    if not data or len(data)>10_000_000:
        raise ValueError("image size")
    return data


def fetch_picture(url, descriptions=None):
    data=download_picture(url)
    originals.data=data
    note=""
    if descriptions is not None:
        try:
            result = adapt_panel(data)
            if result:
                data, text = result
                descriptions.append(text)
                note="🇷🇺 Текст перенесён в описание · "
        except Exception:
            note="⚠️ Проверь текст на фото · "
    try:
        if Path("enable-neural").is_file():
            result,flag=neural(data)
        else:
            result,flag=clean_image(data)
        return result,note+flag
    except Exception:
        return data, "⚠️ Без проверки"


def preview_pictures(urls, owner, api, descriptions=None):
    files = []
    raw=[]
    for url in urls:
        try:
            originals.data=None
            files.append(fetch_picture(url, descriptions if not files else None))
            raw.append(originals.data)
            originals.data=None
        except Exception:
            logging.warning("News photo unavailable")
    ids = []
    for start in range(0,len(files),10):
        group = files[start:start+10]
        media, uploads = [], {}
        for i,(data,flag) in enumerate(group,start+1):
            key = f"img{i}"
            uploads[key]=(key+".jpg",data,"image/jpeg")
            media.append(dict(type="photo", media="attach://"+key,caption=f"№{i} {flag}".strip()))
        if len(media)==1:
            messages = [api("sendPhoto",data=dict(chat_id=owner,caption=media[0]["caption"]),
                            files={"photo":next(iter(uploads.values()))})]
        else:
            messages = api("sendMediaGroup",data=dict(chat_id=owner,media=json.dumps(media)),files=uploads)
        ids.extend(m["photo"][-1]["file_id"] for m in messages)
    for fid,photo in zip(ids,raw):
        if photo:
            PHOTO_DIR.mkdir(exist_ok=True,mode=0o700)
            photo_path(fid).write_bytes(photo)
    return ids


def gallery(db, code):
    row = db.execute("SELECT ids,mask FROM gallery WHERE code=?", (code,)).fetchone()
    return (json.loads(row[0]),row[1]) if row else ([],0)


def selected(ids, mask):
    return [fid for i,fid in enumerate(ids) if mask & (1<<i)]


def buttons(db, code, version=0):
    ids, mask = gallery(db,code)
    markup = keyboard(code,version)
    if ids:
        keys = [dict(text=("✅ " if mask & (1<<i) else "❌ ")+str(i+1),
                     callback_data=f"news:p{i}:{code}:{version}") for i in range(len(ids))]
        markup["inline_keyboard"][:0] = [keys[i:i+5] for i in range(0,len(keys),5)]
        count = len(selected(ids,mask))
        markup["inline_keyboard"][-1][0]["text"] = f"Опубликовать · {count} фото" if count else "Опубликовать без фото"
        show=[dict(text=f"🖼 Оригинал {i+1}",callback_data=f"photo:show:{i}:{code}:{version}")
              for i,fid in enumerate(ids) if photo_path(fid).is_file()]
        markup["inline_keyboard"][0:0]=[show[i:i+3] for i in range(0,len(show),3)]
    return markup


def toggle(db, owner, api, post, code, index, version):
    ids, mask = gallery(db,code)
    if index>=len(ids):
        return "Нет такого фото"
    mask ^= 1<<index
    if len(selected(ids,mask))>10:
        return "Сначала исключи другое фото. Максимум 10."
    revision = max(10_000_000_000,version+1)
    db.execute("UPDATE gallery SET mask=? WHERE code=?", (mask,code))
    db.execute("""INSERT INTO edits(post,version) VALUES(?,?)
        ON CONFLICT(post) DO UPDATE SET version=excluded.version""", (post,revision))
    api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=post,
        reply_markup=buttons(db,code,revision)))
    return "Фото возвращено" if mask & (1<<index) else "Фото исключено"


def previews(db, owner, api, channel):
    slots = LIMIT - db.execute("SELECT count(*) FROM schedule").fetchone()[0] - db.execute(
        "SELECT count(*) FROM news WHERE state='review' AND target=?", (channel,)).fetchone()[0]
    if slots <= 0:
        return
    for code, title, photo, saved in db.execute(
            "SELECT code,title,photo,text FROM news WHERE state='ready' ORDER BY created DESC").fetchall():
        try:
            body = saved or render(title, code)
        except Exception:
            logging.warning("News translation failed")
            continue
        urls = json.loads(photo) if photo.startswith("[") else ([photo] if photo else [])
        ids, _ = gallery(db,code)
        if urls and not ids:
            try:
                descriptions = []
                ids = preview_pictures(urls, owner, api, descriptions)
                if descriptions:
                    text = descriptions[0]
                    if not text.startswith("🔥"):
                        label = "⚠️ Слухи MLBB" if re.search("утеч|слив|слух|инсайд|leak|bocoran",title+" "+text,re.I) else "⚡ Mobile Legends"
                        text = label+"\n\n"+text
                    body = text+f"\n\nИсточник https://www.instagram.com/p/{code}/"
            except Exception:
                logging.warning("News album preview failed")
                continue
            if ids:
                with db:
                    db.execute("UPDATE news SET text=? WHERE code=?", (body,code))
                    db.execute("INSERT OR REPLACE INTO gallery VALUES(?,?,?)",
                               (code,json.dumps(ids),(1<<min(10,len(ids)))-1))
        if len(ids)<len(urls):
            api("sendMessage",json=dict(chat_id=owner,text=f"⚠️ Загружено {len(ids)} из {len(urls)} фото. Проверь источник."))
        msg = api("sendMessage",json=dict(chat_id=owner,text=body,**formatting(body),
            link_preview_options={"is_disabled":True},reply_markup=buttons(db,code)))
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
    rows = db.execute("""SELECT n.code,n.msg,coalesce(e.version,0) FROM news n
        LEFT JOIN edits e ON e.post=n.msg
        WHERE n.state='review' AND n.target=? AND n.created>=? AND n.photo LIKE 'https://%'
        AND NOT EXISTS (SELECT 1 FROM gallery g WHERE g.code=n.code)""",
        (channel, time.time()-36*3600)).fetchall()
    for code, post, version in rows:
        try:
            markup = keyboard(code, version)
            markup["inline_keyboard"].insert(0, [dict(text="✅ 1",callback_data=f"news:p0:{code}:{version}")])
            msg = api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=post,reply_markup=markup))
            if not msg.get("photo"):
                api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=post,reply_markup=keyboard(code,version)))
                continue
            with db:
                db.execute("INSERT OR IGNORE INTO gallery VALUES(?,?,1)",
                           (code,json.dumps([msg["photo"][-1]["file_id"]])))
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
    if len(body.encode("utf-16-le")) // 2 > (1024 if photo or gallery(db,code)[0] else 4096):
        return notify("Слишком длинно. Сократи текст и ответь на тот же запрос.")
    if body == previous:
        return notify("Текст не изменился.")
    args = dict(chat_id=owner, message_id=post, reply_markup=buttons(db,code, prompt))
    if not photo:
        args["link_preview_options"] = {"is_disabled":True}
    args["caption" if photo else "text"] = body
    try:
        api("editMessageCaption" if photo else "editMessageText", json=args)
    except Exception:
        return notify("Не удалось подтвердить правку. Проверь пост и нажми «Изменить описание» ещё раз.")
    with db:
        db.execute("UPDATE news SET text=? WHERE msg=? AND state='review'", (body, post))
        db.execute("UPDATE edits SET prompt=NULL,version=? WHERE post=?", (prompt, post))
    return notify("✅ Описание обновлено. Проверь пост выше и нажми «Опубликовать».")


HOURS = (9, 12, 15, 18, 21)


def slot_label(slot):
    return dt.datetime.fromtimestamp(slot, MSK).strftime("🕒 %d.%m в %H:%M МСК")


def next_slot(db, now):
    # Caller holds BEGIN IMMEDIATE. Count both legacy sends and reservations.
    date = dt.datetime.fromtimestamp(now, MSK).date()
    while True:
        midnight = int(dt.datetime.combine(date, dt.time(), MSK).timestamp())
        occupied = {r[0] for r in db.execute(
            "SELECT slot FROM schedule WHERE slot>=? AND slot<?", (midnight, midnight+86400))}
        sent = db.execute("SELECT count(*) FROM news WHERE sent_day=?", (date.isoformat(),)).fetchone()[0]
        if sent + len(occupied) < LIMIT:
            for hour in HOURS:
                slot = midnight + hour * 3600
                if slot > now and slot not in occupied:
                    return slot
        date += dt.timedelta(days=1)


def mark(api, owner, post, status, slot=None):
    rows = [[dict(text=status, callback_data="news:done")]]
    if slot:
        rows.append([dict(text="↩️ Снять с очереди", callback_data=f"news:undo:{slot}")])
    try:
        api("editMessageReplyMarkup", json=dict(chat_id=owner, message_id=post,
            reply_markup={"inline_keyboard":rows}))
    except Exception:
        logging.warning("News status keyboard unavailable")


def unschedule(db, owner, api, channel, post, slot):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT n.code FROM news n JOIN schedule s ON s.code=n.code
            WHERE n.state='queued' AND n.msg=? AND n.target=? AND s.slot=?""",
            (post, channel, slot)).fetchone()
        if not row:
            return "Запись уже обработана"
        code = row[0]
        db.execute("DELETE FROM schedule WHERE code=?", (code,))
        db.execute("UPDATE news SET state='review' WHERE code=?", (code,))
        db.execute("""INSERT INTO edits(post,version) VALUES(?,?)
            ON CONFLICT(post) DO UPDATE SET version=excluded.version,prompt=NULL""", (post,slot))
    api("editMessageReplyMarkup", json=dict(chat_id=owner, message_id=post,
        reply_markup=buttons(db,code,slot)))
    return "Снято с очереди"


def dispatch(db, owner, api, channel, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute("""SELECT s.code,s.slot,s.body,s.file_id,n.msg FROM schedule s
            JOIN news n ON n.code=s.code WHERE n.state='queued' AND n.target=? AND s.slot<=?
            ORDER BY slot LIMIT 1""", (channel, now)).fetchone()
        if not item:
            return
        code, slot, body, file_id, post = item
        today = dt.datetime.fromtimestamp(now, MSK).date().isoformat()
        sent = db.execute("SELECT count(*) FROM news WHERE sent_day=?", (today,)).fetchone()[0]
        if now-slot >= 300 or sent >= LIMIT:
            db.execute("DELETE FROM schedule WHERE code=?", (code,))
            later = next_slot(db, now)
            db.execute("INSERT INTO schedule VALUES(?,?,?,?)", (code,later,body,file_id))
        else:
            later = None
            # Reserve before network I/O. Never repeat an ambiguous Telegram send.
            db.execute("DELETE FROM schedule WHERE code=?", (code,))
            db.execute("UPDATE news SET state='sending',sent_day=? WHERE code=?", (today,code))
    if later:
        mark(api, owner, post, slot_label(later), later)
        return
    try:
        if file_id and file_id.startswith("["):
            media = [dict(type="photo", media=fid) for fid in json.loads(file_id)]
            media[0]["caption"] = body
            media[0].update(formatting(body,True))
            api("sendMediaGroup", json=dict(chat_id=channel,media=media))
        elif file_id:
            api("sendPhoto", json=dict(chat_id=channel, photo=file_id, caption=body, **formatting(body,True)))
        else:
            api("sendMessage", json=dict(chat_id=channel, text=body, **formatting(body)))
    except Exception:
        mark(api, owner, post, "⚠️ Проверь канал · отправка не подтверждена")
        api("sendMessage", json=dict(chat_id=owner, text="Проверь канал. Отправка не подтверждена.",
            reply_parameters={"message_id": post}))
        return
    with db:
        db.execute("UPDATE news SET state='sent' WHERE code=?", (code,))
    mark(api, owner, post, "✅ Опубликовано")


def publisher(owner, api):
    db = connect()
    channel = json.loads(CONFIG.read_text())["channel"]
    logging.info("News scheduler started")
    while True:
        try:
            dispatch(db, owner, api, channel, time.time())
        except Exception as exc:
            logging.warning("News scheduler: %s", type(exc).__name__)
        time.sleep(5)


def decide(db, q, owner, api, channel):
    msg = q.get("message", {})
    undo = re.fullmatch(r"news:undo:([0-9]{10})", q.get("data", ""))
    if undo and owner > 0 and msg.get("chat", {}).get("id") == q.get("from", {}).get("id") == owner:
        return unschedule(db, owner, api, channel, msg.get("message_id"), int(undo[1]))
    match = re.fullmatch(r"news:(yes|no|edit|p[0-9]{1,2}):([\w-]{4,40})(?::([0-9]{1,12}))?", q.get("data", ""))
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
        if action.startswith("p"):
            return toggle(db,owner,api,msg["message_id"],code,int(action[1:]),int(version or 0))
        slot = None
        if action == "yes":
            footer = f"\n\nИсточник https://www.instagram.com/p/{code}/"
            body = (row[2] or "").removesuffix(footer).rstrip()
            if not body or not row[2].endswith(footer):
                return "Проверь описание и сохрани его заново"
            slot = next_slot(db, time.time())
            file_id = msg["photo"][-1]["file_id"] if msg.get("photo") else None
            ids, mask = gallery(db, code)
            if ids:
                keep = selected(ids, mask)
                file_id = json.dumps(keep) if len(keep)>1 else next(iter(keep),None)
            db.execute("INSERT INTO schedule VALUES(?,?,?,?)", (code, slot, body, file_id))
            db.execute("UPDATE edits SET prompt=NULL WHERE post=?", (msg["message_id"],))
        db.execute("UPDATE news SET state=? WHERE code=?", ("queued" if slot else action, code))
    status = slot_label(slot) if slot else ("Отклонено" if action == "no" else "Устарело")
    mark(api, owner, msg["message_id"], status, slot)
    return status


def handle(update, owner, api):
    q = update.get("callback_query", {})
    msg = update.get("message", {})
    if not q.get("data", "").startswith(("news:","photo:")) and not msg.get("reply_to_message"):
        return False
    if not CONFIG.exists():
        return False
    try:
        channel = json.loads(CONFIG.read_text())["channel"]
        db = connect()
        try:
            if msg:
                return edit_reply(db, msg, owner, api, channel)
            status = (photo_control if q.get("data","").startswith("photo:") else decide)(db,q,owner,api,channel)
        finally:
            db.close()
        api("answerCallbackQuery", json=dict(callback_query_id=q["id"], text=status))
    except Exception as exc:
        logging.warning("News callback: %s", type(exc).__name__)
    return True


def prune_news(db):
    with db:
        db.execute("""UPDATE news SET state='expired' WHERE created<?
                   AND state IN ('review','ready') AND code NOT IN (SELECT code FROM schedule)""",
                   (time.time()-36*3600,))
        # Keep titles for duplicate detection and sent_day for the posting limit.
        db.execute("""UPDATE news SET photo='', text='' WHERE state IN ('sent','no','expired')
                   AND (photo!='' OR text!='') AND code NOT IN (SELECT code FROM schedule)""")
        db.execute("""DELETE FROM news WHERE state IN ('sent','no','expired')
                   AND created<? AND (sent_day IS NULL OR sent_day<date('now','-1 day'))
                   AND code NOT IN (SELECT code FROM schedule)""", (time.time()-7*86400,))
        db.execute("""DELETE FROM gallery WHERE NOT EXISTS (SELECT 1 FROM news n
                   WHERE n.code=gallery.code AND n.state NOT IN ('sent','no','expired'))
                   AND code NOT IN (SELECT code FROM schedule)""")
        db.execute("""DELETE FROM edits WHERE NOT EXISTS (SELECT 1 FROM news n
                   WHERE n.msg=edits.post AND n.state NOT IN ('sent','no','expired'))""")


    if PHOTO_DIR.is_dir():
        keep={photo_path(fid) for (ids,) in db.execute("SELECT ids FROM gallery") for fid in json.loads(ids)}
        for path in PHOTO_DIR.iterdir():
            if path not in keep and re.fullmatch("[0-9a-f]{64}",path.name) and path.stat().st_mtime<time.time()-3600:
                path.unlink(missing_ok=True)


originals=threading.local()


def loop(owner, api):
    db = connect()
    config = json.loads(CONFIG.read_text())
    if owner <= 0 or not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", config["channel"]):
        return
    logging.info("News moderation started")
    upgrade_buttons(db, owner, api, config["channel"])
    while True:
        try:
            prune_news(db)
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
        if owner > 0:
            threading.Thread(target=publisher, args=(owner, api), daemon=True).start()
        threading.Thread(target=loop, args=(owner, api), daemon=True).start()





def vision(data, sources=()):
    import subprocess
    import cv2, numpy as np, onnxruntime as rt
    from rapidocr import RapidOCR
    if not hasattr(vision,"ocr"):
        vision.ocr=RapidOCR()
    image=cv2.imdecode(np.frombuffer(data,np.uint8),1)
    h,w=image.shape[:2]
    allowed={re.sub("[^A-Z0-9]","",s.upper()) for s in sources if len(s)>=6}
    def locate(frame):
        words=[]
        extra=[]
        out=vision.ocr(frame)
        if out.txts:
            for pts,txt,score in zip(out.boxes,out.txts,out.scores):
                x,y,b,d=cv2.boundingRect(np.asarray(pts,np.int32))
                label=re.sub("[^A-Z0-9]","",txt.upper())
                words.append((label,x,y,b,d))
                if (score>.78 and label in allowed and b<w*.33 and d<h*.055
                    and label not in ("MLDATE","OTEPGAMING","MLUPDATES")):
                    extra.append((max(0,x-3),max(0,y-3),min(w,x+b+3),min(h,y+d+3)))
        bottom,boxes=mark_regions(words,w,frame.shape[0])
        return bottom,boxes+extra
    bottom,boxes=locate(image)
    # Complement the neural detector with sparse text on bright backgrounds.
    try:
        y2,more=sparse(image)
    except (OSError, subprocess.SubprocessError):
        y2,more=image.shape[0],[]
    bottom=min(bottom,y2)
    mask=np.zeros((h,w),np.uint8)
    for l,t,r,b in boxes+more:
        mask[t:min(b,bottom),l:r]=255
    if np.count_nonzero(mask)>.035*h*w:
        return data,"Проверь вручную"
    if not mask.any() and bottom==h:
        return data,"Не найдено"
    if mask.any():
        if not hasattr(vision,"net"):
            opts=rt.SessionOptions()
            opts.intra_op_num_threads=2
            vision.net=rt.InferenceSession("/opt/metro-bot/vision/lama.onnx",opts,providers=["CPUExecutionProvider"])
        for x,y,b,d,_ in cv2.connectedComponentsWithStats(mask)[2][1:]:
            side=min(max(b*2,d*2,320),h,w)
            left=max(0,min(w-side,x+b//2-side//2))
            top=max(0,min(h-side,y+d//2-side//2))
            roi=image[top:top+side,left:left+side]
            m=mask[top:top+side,left:left+side]
            inp=cv2.resize(roi,(512,512))[:,:,::-1].transpose(2,0,1)[None].astype('float32')/255
            cut=(cv2.resize(m,(512,512))>0)[None,None].astype('float32')
            pred=vision.net.run(None,{"image":inp,"mask":cut})[0][0]
            if pred.shape[0]==3:
                pred=pred.transpose(1,2,0)
            if pred.max()<=1.5:
                pred=pred*255
            restored=cv2.resize(pred.clip(0,255).astype('uint8')[:,:,::-1],(side,side))
            roi[m>0]=restored[m>0]
    image=image[:bottom]
    y,boxes=locate(image)
    try:
        y2,more=sparse(image)
    except (OSError, subprocess.SubprocessError):
        y2,more=image.shape[0],[]
    if boxes or more or min(y,y2)<bottom:
        return data,"Осталась метка"
    return cv2.imencode(".jpg",image,[cv2.IMWRITE_JPEG_QUALITY,96])[1].tobytes(),"Обработано"


def samples():
    import os
    def api(method,**kw):
        r=requests.post("https://api.telegram.org/bot"+os.environ["BOT_TOKEN"]+"/"+method,timeout=60,**kw)
        if not r.ok: raise RuntimeError("private sample failed")
    config=json.loads(CONFIG.read_text())
    owner=int(os.environ["OWNER_ID"])
    runs=apify(config,"acts/apify~instagram-post-scraper/runs?desc=1&limit=10&status=SUCCEEDED")["data"]["items"]
    count=0
    checked=0
    for run in runs[:3]:
        rows=apify(config,"datasets/"+run["defaultDatasetId"]+"/items?limit=50")
        for row in rows:
            for url in image_urls(row)[:2]:
                try:
                    data=download_picture(url)
                except Exception:
                    continue
                out,flag=vision(data,config["sources"])
                checked+=1
                print("Scan",checked,flag,flush=True)
                if out!=data:
                    media=[dict(type="photo",media="attach://"+k,caption=t) for k,t in
                           (("a","До"),("b","После · тест очистки"))]
                    api("sendMediaGroup",data=dict(chat_id=owner,media=json.dumps(media)),
                        files={"a":("a.jpg",data,"image/jpeg"),"b":("b.jpg",out,"image/jpeg")})
                    count+=1
                if count>=3 or checked>=40:
                    break
            if count>=3 or checked>=40:
                break
        if count>=3 or checked>=40:
            break
    print("Pairs delivered",count)

PHOTO_DIR=Path("news-originals")
VISION="/opt/metro-bot/vision/bin/python"
photo_lock=threading.Lock()


def neural(data):
    import subprocess
    with photo_lock:
        r=subprocess.run([VISION,str(Path(__file__).resolve()),"scan"],input=data,
                          capture_output=True,timeout=85,check=True)
    label,sep,result=r.stdout.partition(b"\n")
    if not sep or not result.startswith(b"\xff\xd8"):
        raise ValueError("invalid result")
    return result,label.decode()


def photo_path(fid):
    import hashlib
    return PHOTO_DIR/hashlib.sha256(fid.encode()).hexdigest()


def photo_control(db,q,owner,api,channel):
    m=re.fullmatch(r"photo:(show|retry|miss|remove):(\d{1,2}):([\w-]{4,40}):(\d+)",q["data"])
    if not m or owner<=0 or q["from"]["id"]!=owner or q["message"]["chat"]["id"]!=owner:
        return "Нет доступа"
    op,i,code,v=m.groups()
    i=int(i)
    row=db.execute("""SELECT n.msg,coalesce(e.version,0) FROM news n LEFT JOIN edits e ON e.post=n.msg
        WHERE code=? AND state='review' AND target=?""",(code,channel)).fetchone()
    ids,mask=gallery(db,code)
    if not row or row[1]!=int(v) or i>=len(ids):
        return "Открой актуальную версию"
    if op=="remove":
        if not mask&(1<<i):
            return "Уже исключено"
        with db:
            return toggle(db,owner,api,row[0],code,i,int(v))
    path=photo_path(ids[i])
    if not path.is_file():
        return "Оригинал недоступен"
    if op=="miss":
        with db:
            db.execute("INSERT OR IGNORE INTO missed VALUES(?,?)",(code,i))
        return "Замечание сохранено"
    if op=="show":
        keys=[[dict(text=t,callback_data=f"photo:{a}:{i}:{code}:{v}")] for a,t in
            (("retry","🧹 Повторить очистку"),("miss","🎯 Пропущен водяной знак"),("remove","❌ Удалить картинку"))]
        api("sendPhoto",data=dict(chat_id=owner,caption=f"Оригинал №{i+1}",reply_markup=json.dumps(dict(inline_keyboard=keys))),
            files={"photo":("original.jpg",path.read_bytes(),"image/jpeg")})
        return "Оригинал"
    def retry():
        try:
            data=path.read_bytes()
            if i==0:
                try:
                    panel=adapt_panel(data)
                    if panel:
                        data=panel[0]
                except Exception:
                    pass
            result,label=neural(data)
            if result==data:
                api("sendMessage",json=dict(chat_id=owner,text=f"№{i+1} · {label}. Фото оставлено без изменений."))
                return
            photo=api("sendPhoto",data=dict(chat_id=owner,caption=f"Новый вариант №{i+1}"),
                      files={"photo":("result.jpg",result,"image/jpeg")})
            fid=photo["photo"][-1]["file_id"]
            conn=connect()
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    current,selected_mask=gallery(conn,code)
                    if current!=ids or not conn.execute("""SELECT 1 FROM news n LEFT JOIN edits e ON e.post=n.msg
                        WHERE code=? AND state='review' AND coalesce(e.version,0)=?""",(code,int(v))).fetchone():
                        raise ValueError("stale")
                    photo_path(fid).write_bytes(path.read_bytes())
                    current[i]=fid
                    conn.execute("UPDATE gallery SET ids=? WHERE code=?",(json.dumps(current),code))
            finally:
                conn.close()
            api("sendMessage",json=dict(chat_id=owner,text=f"Фото №{i+1} заменено в черновике."))
        except Exception:
            api("sendMessage",json=dict(chat_id=owner,text="Проверь черновик. Замену подтвердить не удалось."))
    threading.Thread(target=retry,daemon=True).start()
    return "Повторная обработка началась"


if __name__=="__main__":
    import sys,contextlib
    if sys.argv[1:]==["scan"]:
        with contextlib.redirect_stdout(sys.stderr):
            raw=sys.stdin.buffer.read()
            output,flag=vision(raw,json.loads(CONFIG.read_text())["sources"])
        sys.stdout.buffer.write(flag.encode()+b"\n"+output)
