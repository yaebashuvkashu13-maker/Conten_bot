"""Private owner moderation for MLBB channel posts."""
import datetime as dt
import json
import unicodedata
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
        CREATE TABLE IF NOT EXISTS manual_sources(code TEXT PRIMARY KEY);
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


def collect(config, db, extra=False):
    plan = apify(config, "users/me")["data"]["plan"]
    limits = apify(config, "users/me/limits")["data"]
    if (float(plan["monthlyBasePriceUsd"]) != 0 or
            min(float(plan["monthlyUsageCreditsUsd"]), float(limits["limits"]["maxMonthlyUsageUsd"]))
            - float(limits["current"]["monthlyUsageUsd"]) < .20):
        return "free_limit"
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS ig_refresh(id INTEGER PRIMARY KEY,stamp REAL)")
        now=time.time()
        if extra and db.execute("SELECT 1 FROM ig_refresh WHERE stamp>?",(now-3600,)).fetchone():
            return "recent"
        if not extra and not db.execute("INSERT OR IGNORE INTO runs VALUES(?, 'started')", (day(),)).rowcount:
            return "already"
        db.execute("INSERT OR REPLACE INTO ig_refresh VALUES(1,?)",(now,))
    rows = apify(config, "acts/apify~instagram-post-scraper/run-sync-get-dataset-items",
        params={"maxTotalChargeUsd": "0.15", "timeout": 220, "limit": 50},
        json={"username": config["sources"], "resultsLimit": max(1,50//max(1,len(config["sources"]))), "skipPinnedPosts": True,
              "onlyPostsNewerThan": "1 day", "dataDetailLevel": "detailedData"})
    count=empty=duplicate=invalid=0
    for row in rows:
        if not isinstance(row,dict) or not row.get("shortCode") or not row.get("timestamp"):
            empty+=1
            continue
        try:
            if db.execute("SELECT 1 FROM news WHERE code=?",(row["shortCode"],)).fetchone():
                duplicate+=1
                continue
            count+=ingest(db,row)
        except (ValueError,TypeError,KeyError,AttributeError):
            invalid+=1
    return (f"received={len(rows)} selected={count} empty={empty} duplicate={duplicate} "
            f"invalid={invalid} filtered={len(rows)-empty-count-duplicate-invalid}")


# Public Telegram previews only. No account session, invites or arbitrary URLs.
TG_BASE = ('eternal_mlbb','warbarbie_mlbb','infomlbb','RedMoon_MLBB','cayen_mlb','mlbbcis','mlbbesports','AuroraMLBB','Aurevia_MLBB')
TG_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{2,21}[A-Za-z0-9]')
NO_CODES = re.compile(r'промо[\s_-]*код|код[ыа]?\s+(?:на наград|активац|обмен)|(?:promo|redeem|redemption|gift|bonus|kode)[\s_-]*(?:code|redeem)|\bredeem\b|cdkey',re.I)
TG_AD = re.compile(r'донат|алмаз\w* (?:дешев|со скидк)|ставк[аиу]|букмекер|казино|розыгрыш|разыгр|конкурс|реклам|партн[её]р|призов[а-я]* за|скидк|закаж|оплат|подписывай|переходи|покупай|рефераль|пополни|топап|store\b|giveaway|sponsor|top[ -]?up|shop now|join now|#ad\b|realme|1xbet|\.ru\b|\.com\b',re.I)
PLAY = re.compile(r'стратег|тактик|сборк|механик|комбо|контрпик|контрить|ротаци|драфт(?!ы)|strategy|rotation|combo|build\b',re.I)
TG_TOPIC = re.compile(PLAY.pattern+r'|скин|облик|геро|событи|патч|сезон|баланс|турнир|утечк|обновлен|коллаб|бафф|нерф|анонс|чемпионат|жеребь|плей-офф|финал|результат|трансфер|состав|\b[mм]\d+\b|wild card|драфт|skin|hero|event|patch|buff|nerf|revamp|starlight|update|collab|leak|season|playoff|roster',re.I)
TG_IMAGE = re.compile(r"https://cdn\d+\.(?:telesco\.pe|cdn-telegram\.org)/file/[\w.=-]+")
def origin_url(code):
    if code.startswith("IGV_"):
        return "https://www.instagram.com/p/"+code[4:]+"/"
    match=re.fullmatch(r"M8_([0-9]+)_[1-5]",code)
    if match and int(match[1]) in M8_MATCHES:
        return "https://youtu.be/"+M8_RU[M8_MATCHES[int(match[1])][0]]
    m=re.fullmatch(r'TG_(\w+)_(\d+)',code)
    if m:
        return f"https://t.me/{m[1]}/{m[2]}"
    return f"https://www.instagram.com/p/{code}/"


def telegram_feed(name):
    if not TG_NAME.fullmatch(name):
        raise ValueError('channel')
    with requests.get('https://t.me/s/'+name,timeout=(4,10),allow_redirects=False,stream=True) as r:
        if r.status_code!=200:
            raise ValueError('public preview unavailable')
        html=r.raw.read(2_000_001,decode_content=True)
        if len(html)>2_000_000: raise ValueError('size')
    return parse_feed(name,html)


def parse_feed(name,html):
    from bs4 import BeautifulSoup
    soup=BeautifulSoup(html,'html.parser',from_encoding='utf-8')
    title=unicodedata.normalize('NFKC',soup.title.get_text(' ')) if soup.title else ''
    known_blog=name.lower()=='k1son25' and 'Кисона' in title
    if not known_blog and not re.search(r'mlbb|mobile\s*legends|мобайл\s*легенд',title,re.I):
        raise ValueError('unrelated channel')
    found=set()
    rows=[]
    for msg in soup.select('.tgme_widget_message[data-post]'):
        match=re.fullmatch(re.escape(name)+r'/(\d{1,10})',msg['data-post'],re.I)
        text=msg.select_one('.tgme_widget_message_text')
        stamp=msg.select_one('time[datetime]')
        if not (match and stamp and text): continue
        caption=' '.join(text.get_text(' ',strip=True).split())
        if name.lower()=='warbarbie_mlbb':
            if not PLAY.search(caption[:180]) or re.search('spirit|яндекс|yandex|спирит',caption,re.I):
                continue
        if name.lower() in ('eternal_mlbb','redmoon_mlbb'):
            marker = (r'\s+#EternalMLBB\b' if name.lower()=='eternal_mlbb'
                      else r'\s+🌕\s*RedMoon\s*[—–-]\s*новости по MLBB')
            clean=re.split(marker,caption,1,flags=re.I)[0].strip()
            if clean!=caption:
                for link in text.select('a[href]'):
                    label=link.get_text(' ',strip=True)
                    if label and label not in clean and re.search('алмаз|донат|только здесь|#EternalMLBB',label,re.I):
                        link.decompose()
                caption=clean
        if name.lower()=='k1son25':
            if NO_CODES.search(caption) or TG_AD.search(caption) or re.search('стрим|twitch|розыгрыш|донат',caption,re.I):
                continue
            caption=re.sub(r'🔵 TG 🔵 ЧАТ 🔵 VK 🔵 YouTube$','',caption).strip()
        if name.lower()=='redmoon_mlbb':
            if re.search('экзамен|пойду|мой стрим',caption,re.I): continue
            caption=re.split(r'\s+Выгодно оформить пополнение алмазов',caption,1,flags=re.I)[0]
        if name.lower()=='cayen_mlb':
            caption=re.split(r'\s+❤️?\s*Дайтимчик\b',caption,1,flags=re.I)[0]
        if name.lower() in ('redmoon_mlbb','cayen_mlb') and re.search(
                r'буст\b|hornybox|пополнен|выгодно|продаж|вступай|магазин|прайс',caption,re.I):
            continue
        if name.lower()=='infomlbb':
            # A recurring giveaway link is appended to otherwise unrelated news.
            for link in text.select('a[href^="https://t.me/TelegCombine_bot/joinDraw"]'):
                if re.fullmatch(r'Новогодний розыгрыш на [\d. ]+',link.get_text(' ',strip=True),re.I):
                    link.decompose()
            caption=' '.join(text.get_text(' ',strip=True).split()).rstrip(' 💎')
            if text.select_one('a[href]') or re.search(
                    r'мини[ -]?игр|угадай|угадать|победител|раздач|подпи[сш]|вступай|'
                    r'гарант|продаж|выгодн|https?://|t\.me/|@\w+|стрим|поиграем',caption,re.I):
                continue
        if NO_CODES.search(caption) or TG_AD.search(caption): continue
        for link in text.select('a[href]'):
            m=re.fullmatch(r'https://t.me/([a-zA-Z0-9_]+)(?:/\d+)?',link['href'])
            if m and TG_NAME.fullmatch(m[1]) and 'mlbb' in m[1].lower() and not m[1].lower().endswith('bot'):
                found.add(m[1].lower())
        if msg.select_one('.tgme_widget_message_video_player,.tgme_widget_message_forwarded_from'): continue
        if any(re.search(r"donat|betting|casino|promo|topup|shop|1xbet",a["href"],re.I) for a in text.select("a[href]")): continue
        caption=re.split(r'(?:\s*#\w+\s*){2,}|\s+(?:Подписаться|Наши соцсети|Наш чат)\b',caption,1,flags=re.I)[0]
        if not TG_TOPIC.search(caption) or len(caption)>1150: continue
        photos=[]
        for photo in msg.select('.tgme_widget_message_photo_wrap[style]'):
            url=TG_IMAGE.search(photo['style'])
            if url: photos.append(url[0])
        if not photos:
            if (len(caption)<65 or text.select_one('a[href]') or
                    msg.select_one('.tgme_widget_message_document_wrap,.tgme_widget_message_voice_player,.tgme_widget_message_poll') or
                    re.search(r'https?://|t\.me/|@\w+|стрим|угада|чат\b|прода[жт]|магазин|подар[ок]|буст|раздач|выгодн|приглаша|ставьте|подпиш',caption,re.I) or
                    not re.search(r'патч|обновлен|дата выход|на тестовом сервере|изменени[яе] баланса|анонс|нерф|бафф|расписание матчей|новый геро|нового геро|revamp|patch notes',caption,re.I)):
                continue
        if len(caption)>650 or re.search(r"бесплатн.{0,12}алмаз|реклам|промо[ -]?код",caption,re.I): continue
        rows.append(dict(shortCode='TG_'+name.lower()+'_'+match[1],timestamp=stamp['datetime'],
                         caption=caption,images=photos[:10]))
    return rows,found


def tg_schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS tg_sources(name TEXT PRIMARY KEY COLLATE NOCASE, enabled INTEGER, seen REAL);
    CREATE TABLE IF NOT EXISTS tg_checks(bucket INTEGER PRIMARY KEY, checked INTEGER, added INTEGER);
    INSERT OR IGNORE INTO tg_sources VALUES('k1son25',0,strftime('%s','now'));
    DELETE FROM tg_sources WHERE name IN ('tspiritmlbb','mlbb','team_yandex_mlbb');
    CREATE TABLE IF NOT EXISTS daily_notes(day TEXT PRIMARY KEY);
    """)


def scan_tg(db, channel, manual=False):
    tg_schema(db)
    bucket=int(time.time()//1800)
    if not manual:
        with db:
            if not db.execute("INSERT OR IGNORE INTO tg_checks VALUES(?,0,0)",(bucket,)).rowcount: return
    active=list(TG_BASE)+[x for x, in db.execute("SELECT name FROM tg_sources WHERE enabled=1")]
    active=list({x.lower():x for x in active}.values())
    skip={"tspiritmlbb","mlbb","team_yandex_mlbb"}|{n.lower() for n in active}|{channel.lstrip('@').lower()}
    added=checked=0
    candidates=set()
    for name in active:
        if name.lower()==channel.lstrip('@').lower(): continue
        try:
            rows,others=telegram_feed(name)
            checked+=1
            candidates.update(others-skip)
            for row in reversed(rows):
                if name.lower() in ('mlbbesports','auroramlbb','aurevia_mlbb') and not re.search('скин|облик|патч|бафф|нерф|обновлен',row['caption'],re.I):
                    count=db.execute("""SELECT count(*) FROM news WHERE created>? AND
                        (code GLOB 'TG_mlbbesports_*' OR code GLOB 'TG_auroramlbb_*'
                        OR code GLOB 'TG_aurevia_mlbb_*')""",(time.time()-86400,)).fetchone()[0]
                    if count>=2: continue
                added+=ingest(db,row)
        except Exception as exc:
            logging.warning("TG public feed %s",type(exc).__name__)
    if manual: return checked
    for name in sorted(candidates)[:5 if bucket%8==0 else 0]:
        if db.execute("SELECT 1 FROM tg_sources WHERE name=?",(name,)).fetchone(): continue
        try:
            rows,_=telegram_feed(name)
            if any(0<=time.time()-dt.datetime.fromisoformat(r['timestamp']).timestamp()<7*86400 for r in rows):
                with db: db.execute("INSERT OR IGNORE INTO tg_sources VALUES(?,0,?)",(name,time.time()))
        except Exception: continue
    with db:
        db.execute("UPDATE tg_checks SET checked=?,added=? WHERE bucket=?",(checked,added,bucket))
        db.execute("DELETE FROM tg_checks WHERE bucket<?",(bucket-1440,))


def tg_status(db):
    tg_schema(db)
    last=db.execute("SELECT checked,added,bucket FROM tg_checks ORDER BY bucket DESC LIMIT 1").fetchone()
    active=list(TG_BASE)+[n for n, in db.execute("SELECT name FROM tg_sources WHERE enabled=1")]
    proposed=[n for n, in db.execute("SELECT name FROM tg_sources WHERE enabled=0 ORDER BY seen DESC LIMIT 8")]
    lines=['Источники Telegram · '+str(len(active)), ' '.join('@'+n for n in active)]
    if last:
        stamp=dt.datetime.fromtimestamp(last[2]*1800,MSK).strftime("%d.%m %H:%M")
        lines.append(f'Проверка каждые 30 мин · окно {stamp} МСК · открыто {last[0]}, добавлено {last[1]}')
    if proposed: lines.extend(['Кандидаты · '+' '.join('@'+n for n in proposed),'Добавить канал · /tgadd @имя'])
    return '\n'.join(lines)


VIDEO_URL = re.compile(r"https://[a-zA-Z0-9.-]+\.(?:cdninstagram\.com|fbcdn\.net)/[^\s\\]+")


def preview_video(url, owner, api, body, markup, clean_marks=False):
    import subprocess
    import tempfile
    if not VIDEO_URL.fullmatch(url):
        raise ValueError("Invalid media origin")
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp)/"source.mp4", Path(tmp)/"news.mp4"
        deadline = time.monotonic()+80
        with requests.get(url, stream=True, allow_redirects=False, timeout=(5,15)) as r, src.open("wb") as f:
            if r.status_code != 200:
                raise ValueError("Media unavailable")
            for chunk in r.iter_content(262144):
                if f.tell()+len(chunk)>100_000_000 or time.monotonic()>deadline:
                    raise ValueError("Download limit")
                f.write(chunk)
        with src.open("rb") as f:
            if b"ftyp" not in f.read(64):
                raise ValueError("Expected MP4")
        args = ["-protocol_whitelist","file","-f","mov","-i",str(src)]
        info = json.loads(subprocess.check_output(["ffprobe","-v","error",*args,
            "-show_entries","stream=codec_type,codec_name,width,height:format=duration",
            "-of","json"],stderr=subprocess.DEVNULL,timeout=10))
        duration = float(info["format"]["duration"])
        video = next(s for s in info["streams"] if s["codec_type"]=="video")
        if not 0 < duration <= 600 or video["width"]*video["height"]>9000000:
            raise ValueError("Video limits")
        codec = ["-c","copy"]
        mark = None
        if clean_marks:
            try:
                mark = static_mark(src)
            except Exception:
                logging.warning("No confirmed static label")
            api("sendMessage",json=dict(chat_id=owner,text="Проверь обработку метки." if mark else "Постоянную метку не распознал. Видео без ретуши."))
        if mark or src.stat().st_size>48_000_000 or video["codec_name"]!="h264" or any(
                s["codec_type"]=="audio" and s["codec_name"]!="aac" for s in info["streams"]):
            rate = min(3500,int(350000/duration)-100)
            codec = ["-c:v","libx264","-threads","2","-preset","veryfast","-pix_fmt","yuv420p",
                     "-b:v",f"{rate}k","-c:a","aac","-b:a","96k"]
        if mark:
            codec = ["-vf",mark]+codec
        subprocess.run(["ffmpeg","-nostdin","-loglevel","error",*args,"-map","0:v:0","-map","0:a:0?",
                        "-map_metadata","-1",*codec,"-movflags","+faststart","-fs","50000000",str(dst)],
                       stderr=subprocess.DEVNULL,timeout=180,check=True)
        if not 0 < dst.stat().st_size < 49_000_000:
            raise ValueError("Telegram size limit")
        with dst.open("rb") as f:
            return api("sendVideo",data=dict(chat_id=owner,caption=body,supports_streaming="true",
                       reply_markup=json.dumps(markup)),files={"video":("news.mp4",f,"video/mp4")})


def ingest(db, row):
    code = row["shortCode"]
    created = dt.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
    caption = (row.get("caption") or "").strip()
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{4,40}", code) or not 0 <= time.time()-created <= 86400
            or NO_CODES.search(caption) or row.get("isSponsored") or re.search(r"#ad\b|giveaway|реклам",caption,re.I)
            or db.execute("SELECT 1 FROM news WHERE code=?", (code,)).fetchone()):
        return 0
    video = None
    if not code.startswith("TG_"):
        video = next((p["videoUrl"] for p in [row]+(row.get("childPosts") or [])
                      if isinstance(p,dict) and VIDEO_URL.fullmatch(p.get("videoUrl") or "")),None)
        if (row.get("type")=="Video" or row.get("videoUrl")) and not video:
            return 0
    if video and not PROMOTION.search(caption):
        try:
            import mlbb_strategies as ideas
            from contextlib import closing
            with closing(ideas.connect()) as cache:
                ideas.instagram_item(cache,row)
        except Exception as exc:
            logging.warning("Instagram ideas %s",type(exc).__name__)
    urls = [] if video else image_urls(row)
    title = " ".join(re.sub(r"https?://\S+|[#@]\S+", "", caption).split())[:650]
    topic = (r"end season sale|m[0-9]+ pass|skin|hero|event|patch|buff|nerf|revamp|starlight|update|"
             r"collab|leak|m[0-9] world|mpl|нов|скин|геро|событи|патч|сезон|баланс|облик|турнир|утечк")
    topic += "|" + PLAY.pattern
    if video:
        topic += r"|showcase|skill|mechanic|trailer|ability|efek|обзор|механик|навык"
    if (len(title)<(5 if video else 14) or not (re.search(topic,title,re.I) or (code.startswith("TG_") and TG_TOPIC.search(title))) or PROMOTION.search(title)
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
        norm=lambda x:set(re.findall(r"[a-zа-яё0-9]{3,}",x.lower()))
        a,b=norm(old),norm(title)
        if min(len(a),len(b))>=6 and len(a&b)/min(len(a),len(b))>=.72: return 0
        if SequenceMatcher(None, old.casefold(), title.casefold()).ratio() >= .80:
            return 0
    photo = "video:"+video if video else (json.dumps(urls) if urls else "")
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
    return f"{label}\n\n{title[:800]}\n\nИсточник {origin_url(code)}"


def used(db):
    return db.execute("SELECT count(*) FROM news WHERE sent_day=?", (day(),)).fetchone()[0]


def image_urls(row):
    children = [c.get("displayUrl") for c in row.get("childPosts") or []
                if isinstance(c, dict) and not c.get("videoUrl")]
    urls = row.get("images") or children or [row.get("displayUrl")]
    if not isinstance(urls, list):
        return []
    return list(dict.fromkeys(u for u in urls if isinstance(u, str) and (TG_IMAGE.fullmatch(u) or re.fullmatch(
        r"https://[\w.-]+\.(cdninstagram\.com|fbcdn\.net)/\S+", u))))[:20]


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


def translated_video(owner, api, url, stream):
    channel = json.loads(CONFIG.read_text())["channel"]
    code = "IGV_"+url.rstrip("/").split("/")[-1]
    db = connect()
    try:
        row = db.execute("SELECT text FROM news WHERE code=? AND state='review'", (code,)).fetchone()
        body = row[0] if row else "🎮 Mobile Legends: Bang Bang\n\nИсточник "+origin_url(code)
        result = api("sendVideo", data=dict(chat_id=owner, caption=body, supports_streaming="true"),
                     files={"video": ("ru.mp4", stream, "video/mp4")})
        post = result["message_id"]
        with db:
            saved = db.execute("""INSERT INTO news(code,created,title,text,photo,state,msg,target)
                VALUES(?,?,?,?,?,'review',?,?)
                ON CONFLICT(code) DO UPDATE SET created=excluded.created, photo=excluded.photo,
                msg=excluded.msg, state='review', text=excluded.text
                WHERE news.target=excluded.target AND news.state IN ('review','expired','no')
                AND (news.state!='review' OR news.text=excluded.text)""",
                (code,time.time(),"Перевод "+code,body,"video_id:"+result["video"]["file_id"],post,channel))
        if saved.rowcount:
            api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=post,reply_markup=buttons(db,code)))
        else:
            api("sendMessage",json=dict(chat_id=owner,text="Этот пост уже обработан или изменён. Повторно в очередь не добавлен."))
    finally:
        db.close()


def buttons(db, code, version=0):
    if code.startswith("IGV_"):
        suffix = f":{version}" if version else ""
        return {"inline_keyboard":[
            [dict(text="✏️ Редактировать описание",callback_data="news:edit:"+code)],
            [dict(text="✅ Опубликовать",callback_data="news:yes:"+code+suffix)]]}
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


def previews(db, owner, api, channel, manual=False, instagram=False):
    slots = LIMIT - db.execute("SELECT count(*) FROM schedule").fetchone()[0] - db.execute(
        "SELECT count(*) FROM news WHERE state='review' AND target=?", (channel,)).fetchone()[0]
    if manual or instagram: slots=5
    if slots <= 0:
        return 0
    sent=0
    candidates = db.execute(
            "SELECT code,title,photo,text FROM news WHERE state='ready' AND code NOT GLOB 'TG_tspiritmlbb_*' AND code NOT GLOB 'TG_mlbb_[0-9]*' AND code NOT GLOB 'TG_team_yandex_mlbb_*' AND (?=0 OR ((code GLOB 'TG_*')=? AND created>=?)) ORDER BY created DESC",(manual or instagram,not instagram,time.time()-86400)).fetchall()
    if manual or instagram:
        candidates.sort(key=lambda r: bool(PLAY.search(r[1] or "")), reverse=True)
    for code, title, photo, saved in candidates:
        try:
            if NO_CODES.search(title): continue
            body = saved or render(title, code)
            if NO_CODES.search(body): continue
        except Exception:
            logging.warning("News translation failed")
            continue
        if photo and photo.startswith("video:"):
            try:
                msg = preview_video(photo[6:],owner,api,body,buttons(db,code))
                photo = "video_id:"+msg["video"]["file_id"]
            except Exception as exc:
                logging.warning("Video preview unavailable (%s)",type(exc).__name__)
                continue
        else:
            urls = json.loads(photo) if photo and photo.startswith("[") else ([photo] if photo else [])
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
                        body = text+f"\n\nИсточник {origin_url(code)}"
                except Exception:
                    logging.warning("News album preview failed")
                    continue
                if ids:
                    with db:
                        db.execute("UPDATE news SET text=? WHERE code=?", (body,code))
                        db.execute("INSERT OR REPLACE INTO gallery VALUES(?,?,?)",
                                   (code,json.dumps(ids),(1<<min(10,len(ids)))-1))
            if NO_CODES.search(body): continue
            if len(ids)<len(urls):
                api("sendMessage",json=dict(chat_id=owner,text=f"⚠️ Загружено {len(ids)} из {len(urls)} фото. Проверь источник."))
            msg = api("sendMessage",json=dict(chat_id=owner,text=body,**formatting(body),
                link_preview_options={"is_disabled":True},reply_markup=buttons(db,code)))
        with db:
            db.execute("UPDATE news SET state='review',msg=?,text=?,target=?,photo=? WHERE code=?",
                       (msg["message_id"], body, channel, photo, code))
        sent+=1
        slots -= 1
        if not slots:
            break
        time.sleep(1.2)
    return sent


def storyboard(body):
    topic = " ".join(body.split("\n\nИсточник ")[0].split())
    if PLAY.search(topic):
        beats = ("Останови кадр перед решением. «Как бы ты сыграл здесь?»",
                 "Отметь на карте угрозу и два возможных хода.",
                 "Покажи выбор игрока и результат без склеек.",
                 "Повтори ключевой момент и объясни, как этому помешать.")
    elif re.search("патч|бафф|нерф|баланс|buff|nerf|patch|изменени",topic,re.I):
        beats = ("Покажи результат. «Что изменилось в бою?»",
                 "Выдели одну строку патча и версию сервера.",
                 "Сравни до и после на одинаковом уровне и с теми же предметами.",
                 "Назови одно действие, которое стоит изменить в игре.")
    elif re.search("скин|облик|skin",topic,re.I):
        beats = ("Начни с самого заметного эффекта без названия облика.",
                 "Покажи героя и обычную версию навыка.",
                 "Повтори тот же навык в новом облике с того же ракурса.",
                 "Сравни эффекты рядом. «Какой лучше видно в замесе?»")
    else:
        beats = ("Покажи самый важный кадр новости.",
                 "Назови событие и уточни источник.",
                 "Покажи подтверждение крупно, выдели одну деталь.",
                 "Объясни, что это меняет для игрока. Слухи отметь отдельно.")
    return "🎬 Черновик · "+topic[:220]+"\n\n"+"\n".join(
        t+" с · "+v for t,v in zip(("0–2","2–6","6–15","15–20"),beats))


def keyboard(code, version=0):
    suffix = f":{version}" if version else ""
    return {"inline_keyboard": [
        [dict(text="✏️ Изменить описание", callback_data="news:edit:"+code), dict(text="🎬 Сценарий",callback_data="news:script:"+code)],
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
        (post, result["message_id"], bool(msg.get("photo") or msg.get("video"))))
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
    source = f"Источник {origin_url(code)}"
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


PUBLIC_CHANNEL = "@MLKotleta"


def destination(db, api):
    # The configured alias remains a key for existing moderation records only.
    # Pin the real channel once, then verify the bot's permissions by numeric ID.
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS news_destination(id INTEGER PRIMARY KEY CHECK(id=1), chat INTEGER NOT NULL)")
    row = db.execute("SELECT chat FROM news_destination WHERE id=1").fetchone()
    chat = api("getChat", json={"chat_id": row[0] if row else PUBLIC_CHANNEL})
    cid = chat["id"]
    if chat.get("type") != "channel" or type(cid) is not int or cid >= 0:
        raise ValueError("Invalid channel")
    if row and row[0] != cid:
        raise ValueError("Channel changed")
    if not row and ("@" + chat.get("username","")).lower() != PUBLIC_CHANNEL.lower():
        raise ValueError("Unexpected alias")
    bot = api("getMe", json={})
    rights = api("getChatMember", json={"chat_id":cid,"user_id":bot["id"]})
    if rights.get("status") != "administrator" or not rights.get("can_post_messages"):
        raise PermissionError("Channel posting denied")
    with db:
        db.execute("INSERT OR IGNORE INTO news_destination VALUES(1,?)",(cid,))
    if db.execute("SELECT chat FROM news_destination WHERE id=1").fetchone() != (cid,):
        raise ValueError("Conflicting channel")
    return cid


def recover(db, owner, api, channel, post):
    # Explicit owner action only. Restore moderation, never auto-repost.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT code,state FROM news WHERE msg=? AND target=?
            AND state IN ('sending','review') AND text!=''
            AND code NOT IN (SELECT code FROM schedule)""",(post,channel)).fetchone()
        if not row:
            return "Ответь командой /recover на исходный пост с неподтверждённой отправкой."
        code,state = row
        if state == 'sending':
            db.execute("UPDATE news SET state='review',created=? WHERE code=?",(time.time(),code))
            db.execute("INSERT INTO edits(post,version) VALUES(?,1) ON CONFLICT(post) DO UPDATE SET version=version+1,prompt=NULL",(post,))
        edit = db.execute("SELECT version FROM edits WHERE post=?",(post,)).fetchone()
    api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=post,
        reply_markup=buttons(db,code,edit[0] if edit else 0)))
    return "Пост возвращён на проверку. Убедись, что его нет в канале, перед повторным одобрением."


def dispatch(db, owner, api, channel, now, *, destination_id=None):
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
    json_channel = channel
    if destination_id is not None:
        channel = destination_id
    try:
        if file_id and file_id.startswith("["):
            media = [dict(type="photo", media=fid) for fid in json.loads(file_id)]
            media[0]["caption"] = body
            media[0].update(formatting(body,True))
            api("sendMediaGroup", json=dict(chat_id=channel,media=media))
        elif file_id and file_id.startswith("video_id:"):
            api("sendVideo",json=dict(chat_id=channel,video=file_id[9:],caption=body,
                                      supports_streaming=True,**formatting(body,True)))
        elif file_id:
            api("sendPhoto", json=dict(chat_id=channel, photo=file_id, caption=body, **formatting(body,True)))
        else:
            api("sendMessage", json=dict(chat_id=channel, text=body, **formatting(body)))
    except Exception as exc:
        # Only an explicit refusal is known not to have posted anything.
        failure = re.fullmatch(r"Telegram (?:sendMessage|sendPhoto|sendVideo|sendMediaGroup) HTTP (400|403|429)", str(exc))
        if failure:
            with db:
                db.execute("UPDATE news SET sent_day=NULL WHERE code=? AND state='sending'",(code,))
            recover(db, owner, api, json_channel, post)
            explanation = {"400":"Проверь медиа и длину подписи","403":"Проверь права бота в канале","429":"Повтори позднее"}[failure[1]]
            api("sendMessage",json=dict(chat_id=owner,text=f"Telegram отклонил пост (HTTP {failure[1]}). {explanation}. Пост возвращён на проверку.",
                                        reply_parameters={"message_id":post}))
            return
        mark(api, owner, post, "⚠️ Проверь канал · отправка не подтверждена")
        api("sendMessage", json=dict(chat_id=owner, text="Проверь канал. Отправка не подтверждена. Если поста нет, ответь на исходный пост командой /recover.",
            reply_parameters={"message_id": post}))
        return
    with db:
        db.execute("UPDATE news SET state='sent' WHERE code=?", (code,))
    mark(api, owner, post, "✅ Опубликовано")


def publisher(owner, api):
    db = connect()
    channel = json.loads(CONFIG.read_text())["channel"]
    try:
        destination(db, api)
    except Exception as exc:
        logging.warning("Channel binding unavailable %s",type(exc).__name__)
    logging.info("News scheduler started")
    while True:
        try:
            now = time.time()
            if db.execute("""SELECT 1 FROM schedule JOIN news USING(code)
                WHERE slot<=? AND state='queued' AND target=?""",(now,channel)).fetchone():
                cid = destination(db, api)
                dispatch(db, owner, api, channel, time.time(), destination_id=cid)
        except Exception as exc:
            logging.warning("News scheduler: %s", type(exc).__name__)
            time.sleep(25)
        time.sleep(5)


def decide(db, q, owner, api, channel):
    msg = q.get("message", {})
    undo = re.fullmatch(r"news:undo:([0-9]{10})", q.get("data", ""))
    if undo and owner > 0 and msg.get("chat", {}).get("id") == q.get("from", {}).get("id") == owner:
        return unschedule(db, owner, api, channel, msg.get("message_id"), int(undo[1]))
    match = re.fullmatch(r"news:(yes|no|edit|script|p[0-9]{1,2}):([\w-]{4,40})(?::([0-9]{1,12}))?", q.get("data", ""))
    if (not match or q.get("from", {}).get("id") != owner or
            msg.get("chat", {}).get("id") != owner or owner <= 0):
        return "Нет доступа"
    action, code, version = match.groups()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state,created,text,photo FROM news WHERE code=? AND msg=? AND target=?",
                         (code, msg.get("message_id"), channel)).fetchone()
        if not row or row[0] != "review":
            return "Уже обработано или устарело"
        if row[1] < time.time()-36*3600:
            action = "expired"
        elif action == "script":
            draft = storyboard(row[2] or "")
            db.commit()
            api("sendMessage",json=dict(chat_id=owner,text=draft,disable_web_page_preview=True,
                reply_parameters=dict(message_id=msg["message_id"])))
            return "Черновик сценария"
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
            if code.startswith("IGV_") and db.execute(
                    "SELECT 1 FROM edits WHERE post=? AND prompt IS NOT NULL", (msg["message_id"],)).fetchone():
                return "Сначала ответь на запрос описания или отправь в ответ /cancel"
            footer = f"\n\nИсточник {origin_url(code)}"
            body = (row[2] or "").removesuffix(footer).rstrip()
            if not body or not row[2].endswith(footer):
                return "Проверь описание и сохрани его заново"
            if NO_CODES.search(body):
                return "Промокоды исключены"
            slot = next_slot(db, time.time())
            file_id = msg["photo"][-1]["file_id"] if msg.get("photo") else None
            ids, mask = gallery(db, code)
            if ids:
                keep = selected(ids, mask)
                file_id = json.dumps(keep) if len(keep)>1 else next(iter(keep),None)
            if (row[3] or "").startswith("video_id:"):
                file_id = row[3]
            if db.execute("SELECT 1 FROM manual_sources WHERE code=?",(code,)).fetchone():
                body += footer
            db.execute("INSERT INTO schedule VALUES(?,?,?,?)", (code, slot, body, file_id))
            db.execute("UPDATE edits SET prompt=NULL WHERE post=?", (msg["message_id"],))
        db.execute("UPDATE news SET state=? WHERE code=?", ("queued" if slot else action, code))
    status = slot_label(slot) if slot else ("Отклонено" if action == "no" else "Устарело")
    mark(api, owner, msg["message_id"], status, slot)
    return status


MORE = threading.Event()
IG_MORE = threading.Event()
WAKE = threading.Event()


def instagram_batch(db,owner,api,config):
    def show():
        return previews(db,owner,api,config["channel"],instagram=True)
    if show(): return
    status=collect(config,db,extra=True)
    if status=="free_limit":
        note="Новых постов в запасе нет. Сбор остановлен, чтобы остаться на бесплатном тарифе Apify."
    elif status=="recent":
        stamp=db.execute("SELECT stamp FROM ig_refresh WHERE id=1").fetchone()[0]
        note=dt.datetime.fromtimestamp(stamp+3600,MSK).strftime("Новых постов в запасе нет. Повтори сбор после %H:%M МСК.")
    else:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS ig_extra(day TEXT PRIMARY KEY,status TEXT)")
            db.execute("INSERT OR REPLACE INTO ig_extra VALUES(?,?)",(day(),status))
        if show(): return
        note="Свежих новостей Instagram для показа нет. Проверь /report."
    api("sendMessage",json=dict(chat_id=owner,text=note))

# Completed Wild Card matches from the official M8 archive. One RU broadcast per day.
M8_RU = {17:"r2k1fpL3k3E",18:"4uJbqVTrYM4",19:"DQaRmpNoq-8",20:"HyUL9wp7bXw"}
M8_MATCHES = {1: (17, 'SGP', 'TEC', 1, 0),
 2: (17, 'GZG', 'LYON', 0, 1),
 3: (17, 'SGP', 'TY', 0, 1),
 4: (17, 'TEC', 'GZG', 1, 0),
 5: (17, 'LYON', 'TY', 0, 1),
 6: (17, 'SGP', 'GZG', 0, 1),
 7: (17, 'TEC', 'TY', 0, 1),
 8: (17, 'SGP', 'LYON', 1, 0),
 9: (17, 'GZG', 'TY', 0, 1),
 10: (17, 'TEC', 'LYON', 1, 0),
 11: (18, 'TEN', 'FUT', 0, 1),
 12: (18, 'LEON', 'ARV', 0, 1),
 13: (18, 'TEN', 'DFYG', 0, 1),
 14: (18, 'FUT', 'LEON', 1, 0),
 15: (18, 'ARV', 'DFYG', 0, 1),
 16: (18, 'TEN', 'LEON', 0, 1),
 17: (18, 'FUT', 'DFYG', 1, 0),
 18: (18, 'TEN', 'ARV', 0, 1),
 19: (18, 'LEON', 'DFYG', 1, 0),
 20: (18, 'FUT', 'ARV', 0, 1),
 21: (19, 'SGP', 'LEON', 3, 0),
 22: (19, 'FUT', 'TEC', 3, 2),
 23: (20, 'SGP', 'FUT', 0, 3)}


def m8_menu(owner, api):
    lines = ["🏆 M8 · Wild Card · декабрь 2026"]
    for day_no in M8_RU:
        lines.append(f"\n{day_no} декабря")
        for mid,(date,a,b,x,y) in M8_MATCHES.items():
            if date == day_no:
                lines.append(f"№{mid}  {a}  {x}–{y}  {b}")
    lines.append("\nДля черновика пришли одно фото со сборкой и подписью вида\n"
                 "/mvp 23 1 Ник | Герой | 8/2/5\n"
                 "23 — номер матча, 1 — номер карты. Данные в примере условные. "
                 "Проверь MVP по эфиру. Предметы останутся на фото.")
    keys = [[dict(text=f"▶ {d} декабря · RU",url="https://youtu.be/"+video)]
            for d,video in M8_RU.items()]
    api("sendMessage",json=dict(chat_id=owner,text="\n".join(lines),
                               reply_markup=dict(inline_keyboard=keys)))


def m8_draft(db,msg,owner,api,channel):
    def note(text):
        api("sendMessage",json=dict(chat_id=owner,text=text))
    match=re.fullmatch(r"/mvp +(\d{1,2}) +([1-5]) +([^|\n]{1,40})\|([^|\n]{1,40})\| *(\d{1,2}/\d{1,2}/\d{1,2})",msg.get("caption","").strip())
    if not match or not msg.get("photo") or msg.get("media_group_id"):
        return note("Пришли одно фото с подписью по образцу в /m8")
    mid,num,player,hero,kda=(v.strip() for v in match.groups())
    row=M8_MATCHES.get(int(mid))
    if not row or int(num)>sum(row[3:]) or not player or not hero:
        return note("Проверь номер матча, карту, игрока и героя в /m8")
    date,a,b,x,y=row
    code=f"M8_{int(mid)}_{num}"
    body=(f"🏆 M8 Wild Card · {date} декабря 2026\n{a} — {b} · карта {num}\n\n"
          f"MVP — {player} на {hero}\nУбийства / смерти / помощь — {kda}\n"
          f"Сборка игрока — на фото.\n\nИсточник {origin_url(code)}")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM news WHERE code=? AND state NOT IN ('no','expired')",(code,)).fetchone():
            return note("Для этой карты уже есть пост или черновик.")
        fid=msg["photo"][-1]["file_id"]
        sent=api("sendPhoto",json=dict(chat_id=owner,photo=fid,caption=body,reply_markup=keyboard(code)))
        db.execute("""INSERT OR REPLACE INTO news(code,created,title,text,state,msg,target)
                     VALUES(?,?,?,?,'review',?,?)""",(code,time.time(),f"M8 {a} {b}",body,sent["message_id"],channel))


MENU = [('guides','🧠 Гайды'),('ai','Qwen · заметки редактора'),('review_video','Проверить спорную серию'),('m8','M8 · матчи и сборки MVP'),('analytics','Аналитика видео'),('traffic','Ссылки для соцсетей и вступления'),('more_videos','Ещё видео'),('strategies','🧠 Ещё стратегии'),('more_news','Ещё новости из Telegram'),('more_ig','Ещё новости из Instagram'),('tgnews','Источники Telegram'),('report','Отчёт и расписание'),
        ('stats','Статистика видео'),('resume','Возобновить поиск видео'),('vk','Вход в VK')]


def configure_menu(owner,api):
    db=connect()
    try:
        scope=dict(type="chat",chat_id=owner)
        commands=[dict(command=k,description=v) for k,v in MENU]
        for lang in ("","ru"):
            params=dict(scope=scope,language_code=lang)
            api("setMyCommands",json=dict(**params,commands=commands))
            if api("getMyCommands",json=params)!=commands:
                raise RuntimeError("menu verification")
        api("setChatMenuButton",json=dict(chat_id=owner,menu_button=dict(type="commands")))
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS menu_setup(version INTEGER PRIMARY KEY)")
            db.execute("INSERT OR IGNORE INTO menu_setup VALUES(2)")
            if db.execute("INSERT OR IGNORE INTO menu_setup VALUES(1)").rowcount:
                api("sendMessage",json=dict(chat_id=owner,text="Команды теперь в меню. Нажми «Ещё новости», чтобы получить до пяти свежих постов из Telegram.",reply_markup=dict(remove_keyboard=True),disable_notification=True))
    except Exception as exc:
        logging.warning("Menu setup %s",type(exc).__name__)
    finally:
        db.close()


def handle(update, owner, api):
    import mlbb_guides
    if mlbb_guides.handle(update,owner,api):return True
    q = update.get("callback_query", {})
    msg = update.get("message", {})
    cmd=msg.get("text","").strip().split()
    if owner>0 and msg.get("from",{}).get("id")==owner==msg.get("chat",{}).get("id"):
        if cmd[:1] == ["/recover"]:
            db=connect()
            try:
                reply=msg.get("reply_to_message",{}).get("message_id")
                text=recover(db,owner,api,json.loads(CONFIG.read_text())["channel"],reply)
                api("sendMessage",json=dict(chat_id=owner,text=text))
            finally:
                db.close()
            return True
        if cmd[:1]==['/strategies']:
            import mlbb_strategies
            mlbb_strategies.request(owner,api)
            return True
        if cmd[:1]==["/ai"]:
            import mlbb_agent
            v=video_db()
            try: body=mlbb_agent.report(v)
            finally: v.close()
            api("sendMessage",json=dict(chat_id=owner,text=body,link_preview_options={"is_disabled":True}))
            return True
        if cmd[:1]==["/m8"]:
            m8_menu(owner,api)
            return True
        if (msg.get("caption") or msg.get("text") or "").split()[:1]==["/mvp"]:
            db=connect()
            try:
                m8_draft(db,msg,owner,api,json.loads(CONFIG.read_text())["channel"])
            finally:
                db.close()
            return True
    if cmd and cmd[0] in ("/analytics","/tgnews","/tgadd","/report","/more_news","/more_ig") and owner>0 and msg.get("from",{}).get("id")==owner==msg.get("chat",{}).get("id"):
        db=connect()
        try:
            tg_schema(db)
            if cmd[0]=="/analytics":
                v=video_db()
                try: body=audience_text(v,True)
                finally: v.close()
                api("sendMessage",json=dict(chat_id=owner,text=body))
                return True
            if cmd[0]=="/more_ig":
                busy=IG_MORE.is_set()
                IG_MORE.set()
                WAKE.set()
                api("sendMessage",json=dict(chat_id=owner,text="Уже проверяю Instagram." if busy else "Ищу до 5 свежих новостей из Instagram…"))
                return True
            if cmd[0]=="/more_news":
                busy=MORE.is_set()
                MORE.set()
                WAKE.set()
                api("sendMessage",json=dict(chat_id=owner,text="Уже проверяю каналы." if busy else "Ищу свежие новости в Telegram…",reply_markup=dict(remove_keyboard=True)))
                return True
            if cmd[0]=="/tgadd" and len(cmd)==2:
                with db:
                    db.execute("UPDATE tg_sources SET enabled=1 WHERE name=? AND enabled=0",(cmd[1].lstrip("@"),))
            body=report(db) if cmd[0]=="/report" else tg_status(db)
            api("sendMessage",json=dict(chat_id=owner,text=body,link_preview_options={"is_disabled":True}))
        finally: db.close()
        return True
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
    with db:
        db.execute("UPDATE news SET state='expired' WHERE (code GLOB 'TG_tspiritmlbb_*' OR code GLOB 'TG_mlbb_[0-9]*' OR code GLOB 'TG_team_yandex_mlbb_*') AND state IN ('ready','review') AND code NOT IN (SELECT code FROM schedule)")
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
            if IG_MORE.is_set():
                try:
                    instagram_batch(db,owner,api,config)
                except Exception as exc:
                    logging.warning("Instagram request %s",type(exc).__name__)
                    api("sendMessage",json=dict(chat_id=owner,text="Не удалось завершить подборку Instagram. Попробуй позже."))
                finally:
                    IG_MORE.clear()
            elif MORE.is_set():
                try:
                    checked=scan_tg(db,config["channel"],manual=True)
                    sent=previews(db,owner,api,config["channel"],manual=True)
                    if not sent:
                        api("sendMessage",json=dict(chat_id=owner,text="Свежих материалов для показа нет. Проверено каналов — "+str(checked) if checked else "Не удалось открыть каналы Telegram. Попробуй позже."))
                except Exception:
                    api("sendMessage",json=dict(chat_id=owner,text="Не удалось завершить подборку. Попробуй позже."))
                finally:
                    MORE.clear()
            else:
                previews(db, owner, api, config["channel"])
        except Exception as exc:
            logging.warning("News worker: %s", type(exc).__name__)
            time.sleep(5)
        if not (MORE.is_set() or IG_MORE.is_set()): WAKE.wait(60)
        WAKE.clear()



def audience_schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS video_length(id INTEGER PRIMARY KEY,seconds REAL);
    CREATE TABLE IF NOT EXISTS audience(id INTEGER,platform TEXT,bucket INTEGER,checked REAL,
        views INTEGER,likes INTEGER,seconds REAL,percent REAL,PRIMARY KEY(id,platform,bucket));
    CREATE TABLE IF NOT EXISTS watch_yt(id INTEGER PRIMARY KEY,checked REAL,seconds REAL,percent REAL);
    CREATE TABLE IF NOT EXISTS audience_runs(bucket INTEGER PRIMARY KEY);
    """)


def positive(x):
    return x if type(x) in (float,int) and x>0 else None


def daily_watch(days):
    def weighted(key):
        pairs=[(d['views'],d[key]) for d in days if positive(d.get('views')) and positive(d.get(key))]
        return sum(n*x for n,x in pairs)/sum(n for n,x in pairs) if pairs else None
    return weighted("averageViewDuration"),weighted("averageViewPercentage")


def snapshot(db,k,p,data,now,seconds=None,percent=None):
    if p=='instagram' and positive(data.get('igReelsAvgWatchTime')):
        seconds=data['igReelsAvgWatchTime']/1000
    if seconds and percent is None:
        length=db.execute("SELECT seconds FROM video_length WHERE id=?",(k,)).fetchone()
        duration=positive(data.get("videoDurationSeconds")) or (length and positive(length[0]))
        if duration: percent=100*seconds/duration
    def count(field):
        x=data.get(field)
        return x if type(x)==int and x>=0 else None
    views,likes=count('views'),count('likes')
    if views is None and likes is None and seconds is None: return
    with db:
        db.execute("INSERT OR REPLACE INTO audience VALUES(?,?,?,?,?,?,?,?)",
                   (k,p,int(now//3600),now,views,likes,seconds,percent))


def audience_sync(db,token):
    now=time.time()
    bucket=int(now//3600)
    with db:
        if not db.execute("INSERT OR IGNORE INTO audience_runs VALUES(?)",(bucket,)).rowcount: return
        db.execute("DELETE FROM audience WHERE checked<?",(now-31*86400,))
        db.execute("DELETE FROM audience_runs WHERE bucket<?",(bucket-48,))
    def get(path,**params):
        r=requests.get("https://zernio.com/api/v1/"+path,params=params,
            headers={"Authorization":"Bearer "+token},timeout=15,allow_redirects=False)
        r.raise_for_status()
        return r.json()
    refs={ref:k for k,ref in db.execute("SELECT id,ref FROM reels WHERE ref IS NOT NULL AND slot>?",(now-10*86400,))}
    if refs:
        try:
            rows=get("analytics",source="late",limit=100,fromDate=dt.datetime.fromtimestamp(now-11*86400,MSK).date().isoformat())['posts']
        except Exception:
            logging.warning("Audience unavailable")
            rows=[]
        # Refresh the oldest YouTube watch totals first. Finalized days only.
        for k,ref in db.execute("""SELECT r.id,r.ref FROM reels r LEFT JOIN watch_yt w ON w.id=r.id
                WHERE r.ref IS NOT NULL AND r.slot>? AND (w.checked IS NULL OR w.checked<?)
                ORDER BY coalesce(w.checked,0),r.slot LIMIT 2""",(now-10*86400,now-12*3600)).fetchall():
            seconds=percent=None
            try:
                t=next(t for t in get("posts/"+ref)["post"]["platforms"] if t["platform"]=="youtube" and t["status"]=="published")
                account=t["accountId"]
                stats=get("analytics/youtube/daily-views",videoId=t["platformPostId"],
                          accountId=account["_id"] if isinstance(account,dict) else account)
                seconds,percent=daily_watch(stats["dailyViews"])
            except Exception:
                logging.warning("YouTube watch data unavailable")
            with db:
                db.execute("""INSERT INTO watch_yt VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    checked=excluded.checked,seconds=coalesce(excluded.seconds,seconds),
                    percent=coalesce(excluded.percent,percent)""",(k,now,seconds,percent))
        for row in rows:
            k=refs.get(row.get("latePostId") or row.get("_id"))
            if not k: continue
            entries=row.get("platformAnalytics") or row.get("platforms") or []
            if row.get("platform") in ("youtube","instagram"): entries=[row]
            for part in entries:
                p=part.get("platform")
                if p not in ("youtube","instagram"): continue
                watch=db.execute("SELECT seconds,percent FROM watch_yt WHERE id=?",(k,)).fetchone() if p=='youtube' else None
                snapshot(db,k,p,part.get("analytics") or {},now,*(watch or ()))
    if bucket%3==0:
        from yt_dlp import YoutubeDL
        for k,link in db.execute("""SELECT id,link FROM vk_queue WHERE state='published' AND slot>?
                ORDER BY coalesce((SELECT max(checked) FROM audience WHERE platform='vk' AND id=vk_queue.id),0) LIMIT 5""",(now-7*86400,)).fetchall():
            if not re.fullmatch(r'clip-234820335_\d+',link or ''): continue
            try:
                with YoutubeDL(dict(quiet=True,no_warnings=True,skip_download=True,retries=0,socket_timeout=8)) as yt:
                    info=yt.extract_info('https://vk.ru/'+link,download=False)
                snapshot(db,k,'vk',dict(views=info.get('view_count'),likes=info.get('like_count')),now)
            except Exception:
                logging.warning("VK public counts unavailable")


def audience_text(v,detail=False):
    lines=['📈 Ролики за 7 дней · последние замеры']
    since=time.time()-7*86400
    for p,label in [('youtube','YouTube'),('instagram','Instagram'),('vk','VK Клипы')]:
        rows=v.execute("""SELECT r.title,a.views,a.likes,a.seconds,a.percent,a.checked FROM audience a
            JOIN reels r ON r.id=a.id LEFT JOIN vk_queue q ON q.id=r.id
            WHERE a.platform=? AND (CASE WHEN a.platform='vk' THEN q.slot ELSE r.slot END)>?
            AND a.bucket=(SELECT max(b.bucket) FROM audience b WHERE b.platform=a.platform AND b.id=a.id)
            ORDER BY a.views DESC""",(p,since)).fetchall()
        if not rows:
            lines.append(label+' · нет замеров')
            continue
        def total(i):
            values=[r[i] for r in rows if r[i] is not None]
            return str(sum(values)) if values else '—'
        pairs=[r for r in rows if r[1] and r[2] is not None]
        rate=f"{100*sum(r[2] for r in pairs)/sum(r[1] for r in pairs):.1f}%" if pairs else '—'
        lines.append(f"{label} · {len(rows)} шт. · 👁 {total(1)} · ❤ {total(2)} · {rate}")
        if detail:
            for title,views,likes,sec,pct,stamp in rows[:5]:
                watch=f'{sec:.1f} с' if sec else '—'
                if pct: watch+=f' ({pct:.0f}%)'
                lines.append(f"  {title.removeprefix('MLBB · ')[:58]} · 👁 {views if views!=None else '—'} · ❤ {likes if likes!=None else '—'} · ⏱ {watch}")
        else:
            times=[r[3] for r in rows if r[3]]
            if times: lines.append(f'Среднее по {len(times)} роликам · {sum(times)/len(times):.1f} с')
    if detail:
        lines.append("По каждой площадке показаны до 5 лидеров по просмотрам. Процент рядом с ❤ — лайки на просмотр. ⏱ — среднее время и доля длины ролика. Повторы могут дать больше 100%. Знак — означает отсутствие данных. YouTube может задерживать время просмотра на 3 дня.")
    else: lines.append('Подробности · /analytics')
    return '\n'.join(lines)


def video_db():
    db=sqlite3.connect('file:mlbb-only.sqlite3?mode=rw',uri=True,timeout=10)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ml_market(id TEXT PRIMARY KEY,author TEXT,hero TEXT,uploaded TEXT,views INTEGER,checked REAL);
        CREATE TABLE IF NOT EXISTS ml_metrics(id INTEGER,h INTEGER,views INTEGER,checked REAL,PRIMARY KEY(id,h));
        CREATE TABLE IF NOT EXISTS ml_scans(bucket INTEGER PRIMARY KEY);
    """)
    audience_schema(db)
    return db


def youtube_count(url):
    from yt_dlp import YoutubeDL
    m=re.fullmatch(r'https://(?:(?:www\.)?youtube\.com/(?:shorts/|watch\?v=)|youtu\.be/)([a-zA-Z0-9_-]{11})(?:[?&].*)?',url)
    if not m: return None
    with YoutubeDL(dict(quiet=True,no_warnings=True,skip_download=True,ignore_no_formats_error=True,
                        retries=0,extractor_retries=0,socket_timeout=10)) as yt:
        info=yt.extract_info('https://www.youtube.com/watch?v='+m[1],download=False)
        if info and info.get('id')==m[1]:
            return info.get('view_count')


def measurements(db,token):
    now=time.time()
    with db:
        if not db.execute("INSERT OR IGNORE INTO ml_scans VALUES(?)",(int(now//1800),)).rowcount: return
        db.execute("DELETE FROM ml_scans WHERE bucket<?",(int(now//1800)-96,))
    for k,ref,slot in db.execute("SELECT id,ref,slot FROM reels WHERE state='published' AND slot>? AND ref IS NOT NULL",(now-74*3600,)).fetchall():
        # Never backdate a late measurement to a missed checkpoint.
        for h in (1,6,24,72):
            if not 0<=now-slot-h*3600<5400: continue
            if db.execute('SELECT 1 FROM ml_metrics WHERE id=? AND h=?',(k,h)).fetchone(): continue
            try:
                resp=requests.get("https://zernio.com/api/v1/posts/"+ref,
                    headers={"Authorization":"Bearer "+token},timeout=12,allow_redirects=False)
                resp.raise_for_status()
                post=resp.json()['post']
                url=next(t['platformPostUrl'] for t in post['platforms'] if t['platform']=='youtube' and t['status']=='published')
                views=youtube_count(url)
                if type(views) is int:
                    with db: db.execute("INSERT OR IGNORE INTO ml_metrics VALUES(?,?,?,?)",(k,h,views,time.time()))
            except Exception:
                logging.warning("YT measurement unavailable")


def report(db):
    import shutil
    lines=['📊 MLBB · '+day(),tg_status(db)]
    if db.execute("SELECT 1 FROM news WHERE state='sending'").fetchone():
        lines.append("Есть неподтверждённые отправки. Если поста нет в канале, ответь на исходный пост командой /recover.")
    run=db.execute("SELECT day,status FROM runs ORDER BY day DESC LIMIT 1").fetchone()
    if run and 'empty=' in run[1]:
        info={k:int(x) for k,x in re.findall(r'(\w+)=(\d+)',run[1])}
        lines.append(f"Instagram · {run[0]} · постов {info['received']-info['empty']}, пустых ответов {info['empty']}, повторов по ID {info['duplicate']}, отсеяно {info['filtered']}, ошибок {info['invalid']}, в базу {info['selected']}")
    lines.append('Новости на проверке · %d, в расписании · %d' % (
        db.execute("SELECT count(*) FROM news WHERE state='review'").fetchone()[0],
        db.execute("SELECT count(*) FROM schedule").fetchone()[0]))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ig_extra'").fetchone():
        extra=db.execute("SELECT status FROM ig_extra WHERE day=?",(day(),)).fetchone()
        if extra:
            nums=dict(re.findall(r'(\w+)=(\d+)',extra[0]))
            lines.append(f"Instagram по кнопке · последний сбор · в базу {nums['selected']}, повторов {nums['duplicate']}, отсеяно {nums['filtered']}, пустых {nums['empty']}")
    v=video_db()
    try:
        stock=v.execute("""SELECT coalesce(sum(n),0) FROM (SELECT (count(*)+2)/3 n FROM pending p
            JOIN jobs j ON p.source=j.id JOIN ml_dates d ON d.id=j.id WHERE d.uploaded>='20260101'
            AND p.source NOT IN (SELECT source FROM holds) AND p.source NOT IN (SELECT source FROM rejected_recordings)
            GROUP BY p.source HAVING count(*)>=3 OR j.state IN ('done','failed'))""").fetchone()[0]
        if v.execute("SELECT 1 FROM sqlite_master WHERE name='ml_selection'").fetchone():
            states=dict(v.execute("SELECT state,count(*) FROM ml_selection GROUP BY state"))
            lines.append(f"Резерв v2 · готово {states.get('ready',0)} · на проверке {states.get('review',0)} /review_video · без подтверждения {states.get('sending',0)}")
        lines.append('Запас до монтажа · около %d роликов. Свободно %.1f ГБ' % (stock,shutil.disk_usage('.').free/1024**3))
        lines.append('За 24 ч · отправлено %d, опубликовано через Zernio %d' % (
            v.execute('SELECT count(*) FROM deliveries WHERE stamp>?',(time.time()-86400,)).fetchone()[0],
            v.execute("SELECT count(*) FROM reels WHERE state='published' AND slot>?",(time.time()-86400,)).fetchone()[0]))
        upcoming=v.execute("SELECT slot FROM reels WHERE state='queued' ORDER BY slot LIMIT 6").fetchall()
        lines.append("Instagram · МСК · "+(", ".join(dt.datetime.fromtimestamp(t,MSK).strftime("%d.%m %H:%M") for t, in upcoming) or "пусто"))
        if v.execute("SELECT 1 FROM sqlite_master WHERE name='vk_queue'").fetchone():
            batches=v.execute("SELECT slot,count(*) FROM vk_queue WHERE state='queued' GROUP BY slot ORDER BY slot LIMIT 6").fetchall()
            lines.append("VK · МСК · "+(", ".join(dt.datetime.fromtimestamp(t,MSK).strftime("%d.%m %H:%M")+f" × {n}" for t,n in batches) or "пусто"))
            lines.append("VK приняли без подтверждения видимости · %d"%v.execute("SELECT count(*) FROM vk_queue WHERE state='accepted'").fetchone()[0])
            lines.append("VK требуют проверки · %d"%v.execute("SELECT count(*) FROM vk_queue WHERE state='check'").fetchone()[0])
        lines.append(audience_text(v))
        scores=v.execute("""SELECT r.title,m.h,m.views FROM ml_metrics m JOIN reels r ON r.id=m.id
            WHERE m.checked>? ORDER BY m.checked DESC LIMIT 6""",(time.time()-86400,)).fetchall()
        lines.append('YouTube · просмотры после заявки')
        lines.extend([f'{t} · {h} ч · {n}' for t,h,n in scores] or ['Пока нет доступных замеров'])
        leaders=v.execute("""SELECT hero,author,views,uploaded FROM ml_market WHERE checked>? AND views>0
            ORDER BY views/max(1,julianday('now')-julianday(substr(uploaded,1,4)||'-'||substr(uploaded,5,2)||'-'||substr(uploaded,7,2))) DESC LIMIT 3""",(time.time()-7*86400,)).fetchall()
        pause=v.execute("SELECT until FROM pauses WHERE platform='YouTube' AND until>?",(time.time(),)).fetchone()
        if pause:
            lines.append("Загрузка YouTube на паузе до "+dt.datetime.fromtimestamp(pause[0],MSK).strftime("%H:%M МСК"))
        if leaders:
            lines.append('Быстрее всего набирают просмотры среди проверенных исходников')
            lines.extend(f'{hero} · {author} · {n} с {date[6:]}.{date[4:6]}' for hero,author,n,date in leaders)
    finally: v.close()
    return '\n'.join(lines)[:3800]


def research(owner,api):
    db=connect()
    tg_schema(db)
    while True:
        try:
            scan_tg(db,json.loads(CONFIG.read_text())['channel'])
            v=video_db()
            try:
                try: audience_sync(v,json.loads(CONFIG.read_text())["zernio"])
                except Exception as exc: logging.warning("Audience %s",type(exc).__name__)
                measurements(v,json.loads(CONFIG.read_text())["zernio"])
                try: scout(v)
                except Exception as exc: logging.warning("MLBB scout %s",type(exc).__name__)
            finally: v.close()
            if dt.datetime.now(MSK).hour==21:
                body=report(db)
                with db:
                    send=db.execute('INSERT OR IGNORE INTO daily_notes VALUES(?)',(day(),)).rowcount
                if send: api('sendMessage',json=dict(chat_id=owner,text=body,link_preview_options={'is_disabled':True}))
        except Exception as exc:
            logging.warning('MLBB research %s',type(exc).__name__)
        time.sleep(300)


def scout(db):
    from yt_dlp import YoutubeDL
    import mlbb_mode as m
    db.execute('CREATE TABLE IF NOT EXISTS ml_discovery(day TEXT PRIMARY KEY, found INTEGER)')
    if db.execute("SELECT 1 FROM pauses WHERE platform='YouTube' AND until>?",(time.time(),)).fetchone(): return
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS ml_scout_retry(day TEXT PRIMARY KEY,stamp REAL)")
        if db.execute("SELECT 1 FROM ml_discovery WHERE day=? AND found>0",(day(),)).fetchone(): return
        if not db.execute("""INSERT INTO ml_scout_retry VALUES(?,?) ON CONFLICT(day)
                  DO UPDATE SET stamp=excluded.stamp WHERE stamp<excluded.stamp-21600""",(day(),time.time())).rowcount: return
        db.execute("INSERT OR IGNORE INTO ml_discovery VALUES(?,0)",(day(),))
    start=dt.datetime.now(MSK).date().toordinal()*3
    total=0
    for i in range(3):
        name=m.pick_hero(db,start+i)
        with YoutubeDL(dict(quiet=True,no_warnings=True,extract_flat=True,socket_timeout=10,retries=0,extractor_retries=0)) as y:
            entries=y.extract_info(f'ytsearch12:{name} MLBB savage maniac full gameplay after:2025-12-31',download=False)['entries']
        sources=set()
        for row in entries:
            if len(sources)>=2: break
            if not row or m.eligible(row)!=name or not re.fullmatch(r'[\w-]{11}',row.get('id','')): continue
            key=row['id']
            if db.execute('SELECT 1 FROM ml_market WHERE id=?',(key,)).fetchone(): continue
            url='https://www.youtube.com/watch?v='+key
            with YoutubeDL(dict(quiet=True,no_warnings=True,skip_download=True,ignore_no_formats_error=True,
                    socket_timeout=12,retries=0,extractor_retries=0)) as yt:
                info=yt.extract_info(url,download=False)
            if info.get('id')!=key or m.eligible(info)!=name or not m.recent(info) or not m.has_handle(info): continue
            author=info.get('channel_id')
            if not author or author in sources: continue
            sources.add(author)
            with db:
                m.remember(db,key,info)
                if db.execute("SELECT count(*) FROM jobs WHERE state='new'").fetchone()[0]<75:
                    db.execute("INSERT OR IGNORE INTO jobs(id,platform,url) VALUES(?,'YouTube',?)",(key,url))
                    db.execute("INSERT OR IGNORE INTO ml_heroes VALUES(?,?)",(key,name))
                total+=1
                db.execute("UPDATE ml_discovery SET found=? WHERE day=?",(total,day()))


def start(owner, api):
    if CONFIG.exists():
        if owner > 0:
            import mlbb_strategies
            threading.Thread(target=mlbb_strategies.replenish,daemon=True).start()
            threading.Thread(target=configure_menu,args=(owner,api),daemon=True).start()
            threading.Thread(target=research, args=(owner,api),daemon=True).start()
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


def manual_post(owner, api, url, provider, problem):
    """Import an owner's choice without consuming a scheduled discovery slot."""
    from contextlib import closing
    code = url.rstrip("/").split("/")[-1]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{5,32}", code):
        raise problem("Не распознал ссылку Instagram.")
    channel = json.loads(CONFIG.read_text())["channel"]
    with closing(connect()) as db:
        existing = db.execute("SELECT state,msg FROM news WHERE code IN (?,?) AND state NOT IN ('no','expired','ready')",
                              (code, "IGV_"+code)).fetchone()
        if existing:
            api("sendMessage", json=dict(chat_id=owner, text="Пост уже на проверке, в очереди или опубликован.",
                reply_parameters=dict(message_id=existing[1], allow_sending_without_reply=True)))
            return
        row = provider(url, post_data=True)
        caption = row.get("caption") or ""
        if row.get("shortCode") != code or NO_CODES.search(caption) or row.get("isSponsored"):
            raise problem("Проверь источник. Реклама и промокоды исключены.")
        title = " ".join(re.sub(r"https?://\S+|[#@]\S+", "", caption).split())[:650]
        try:
            body = render(title or "Новости игры",code)
        except Exception:
            body = render("Новости игры",code)
            api("sendMessage",json=dict(chat_id=owner,text="Перевод недоступен. Впиши описание вручную."))
        children = row.get("childPosts") or []
        video = next((p["videoUrl"] for p in [row]+children if VIDEO_URL.fullmatch(p.get("videoUrl") or "")),None)
        ids, photo = [], None
        if video:
            if len(children)>1:
                api("sendMessage",json=dict(chat_id=owner,text="Из смешанного альбома беру только первое видео."))
            msg = preview_video(video,owner,api,body,{},clean_marks=True)
            photo = "video_id:"+msg["video"]["file_id"]
        else:
            urls = [u for u in image_urls(row) if VIDEO_URL.fullmatch(u)]
            if not urls or row.get("type")=="Video":
                raise problem("Instagram не отдал медиа поста.")
            ids = preview_pictures(urls,owner,api)
            if not ids:
                raise problem("Не удалось загрузить фотографии.")
            if len(ids)!=len(urls) or len(ids)>10:
                api("sendMessage",json=dict(chat_id=owner,text=f"Загружено {len(ids)} из {len(urls)}. Выбери до 10 фото."))
            msg = api("sendMessage",json=dict(chat_id=owner,text=body,disable_web_page_preview=True))
        post = msg["message_id"]
        with db:
            changed = db.execute("""INSERT INTO news(code,created,title,text,photo,state,msg,target)
            VALUES(?,?,?,?,?,'review',?,?) ON CONFLICT(code) DO UPDATE SET
            created=excluded.created,title=excluded.title,text=excluded.text,photo=excluded.photo,
            state='review',msg=excluded.msg,target=excluded.target WHERE news.state IN ('ready','expired','no')""",
            (code,time.time(),title,body,photo,post,channel))
            if not changed.rowcount:
                raise problem("Этот пост уже обработан.")
            db.execute("INSERT OR IGNORE INTO manual_sources VALUES(?)",(code,))
            db.execute("DELETE FROM gallery WHERE code=?", (code,))
            if ids:
                db.execute("INSERT INTO gallery VALUES(?,?,?)",(code,json.dumps(ids),(1<<min(10,len(ids)))-1))
        api("editMessageReplyMarkup",json=dict(chat_id=owner,message_id=post,reply_markup=buttons(db,code)))


def static_mark(src):
    """Only apply delogo to a stationary, recognised small label."""
    import cv2
    cap = cv2.VideoCapture(str(src))
    try:
        samples = []
        for ratio in (.15,.5,.85):
            cap.set(cv2.CAP_PROP_POS_FRAMES,int(cap.get(cv2.CAP_PROP_FRAME_COUNT)*ratio))
            ok, frame = cap.read()
            if not ok:
                return None
            h,w = frame.shape[:2]
            samples.append(sparse(frame)[1])
        for box in samples[0]:
            x,y,r,b = box
            if (r-x)*(b-y) > .035*w*h or min(x,y,w-r,h-b)<5:
                continue
            if all(any(max(abs(a-bb) for a,bb in zip(box,other))<=3 for other in boxes) for boxes in samples[1:]):
                return f"delogo=x={x-3}:y={y-3}:w={r-x+6}:h={b-y+6}"
    finally:
        cap.release()
