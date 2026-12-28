"""Private discovery. Never mix suggestions into the publishing queue."""
import logging, math, re, sqlite3, threading, time
from contextlib import closing

QUERIES = (
    "Mathilda fast jungle clear double buff", "combo duo hero unik",
    "trik rotasi jungler cepat", "early invade jungle strategy",
    "Chip Johnson Luo Yi combo", "hidden mechanics tricks",
    "быстрый фарм леса два баффа", "trik curi lord turtle",
    "связки героев комбо", "strategi unik backdoor",
    "Mathilda combo jungler buff", "секреты механики ротация",
)
TOPICS = [
    ("Быстрый фарм",r"fast.{0,18}(farm|clear|jung|buff)|double buff|jung\w* cepat|farm\w* cepat|два бафф|быстр\w* фарм|mathilda.*buff"),
    ("Вторжение в лес",r"invad|invasi|counter jungle|curi buff|вторж|забрать чуж"),
    ("Комбинация героев",r"combo|комбо|связк|kombinasi|синерги"),
    ("Борьба за объект",r"(lord|turtle|лорд|черепах).*(trick|steal|tips|секрет)|(?:curi|trik|steal|secure|украсть).*(lord|turtle|лорд|черепах)"),
    ("Маршрут и перемещения",r"rotas|rotat|ротаци|backdoor|split push|бекдор"),
    ("Необычная механика",r"trik|trick|механик|mechanic|стратег|strategi|strategy|секрет"),
]
lock = threading.Lock()

def candidate(e,instagram=False):
    key=e.get('id') or ''
    title=' '.join((e.get('title') or '').split())
    author=e.get('channel') or e.get('uploader') or ''
    duration=e.get('duration') or 0
    if not re.fullmatch('[a-zA-Z0-9_-]{11}',key) or (not (instagram and not duration) and not 8<=duration<=180):
        return
    if 'gameplayproplayer' in re.sub(r'[^a-z]','',(author+str(e.get('uploader_id'))+str(e.get('channel_url'))).lower()):
        return
    if not instagram and not re.search('mlbb|mobile ?legends|млбб|мобайл легенд',title,re.I):
        return
    if re.search(r'promo|giveaway|diamond|top.?up|hack|cheat|промокод|алмаз|розыгрыш|vs\.? bots?|\bai mode|https?://|t\.me/',title,re.I):
        return
    tags=[name for name,rx in TOPICS if re.search(rx,title,re.I)]
    if not tags: return
    views=max(0,int(e.get('view_count') or 0))
    score=round(4*math.log10(1+views))+6*min(len(tags),3)+5*(0<duration<=65)+8*(tags[0]==TOPICS[0][0])
    return ('ig:'+key if instagram else key),title[:180],author[:80],int(duration),views,tags[0],score

def instagram_item(db,row):
    key=row.get("shortCode","")
    title=row.get("caption") or ""
    if (not row.get("videoUrl") or row.get("isSponsored") or
            not re.fullmatch(r"[a-zA-Z0-9_-]{11}",key)):
        return
    item=candidate(dict(id=key,title=title,channel=row.get("ownerUsername"),
                        view_count=row.get("videoViewCount") or row.get("videoPlayCount"),
                        duration=int(row.get("videoDuration") or 0)),instagram=True)
    if item:
        with db:
            db.execute("INSERT OR IGNORE INTO ideas VALUES(?,?,?,?,?,?,?,?,0)",(*item,time.time()))

def collect():
    with closing(connect()) as db, closing(sqlite3.connect("file:news.sqlite3?mode=ro",uri=True)) as news:
        for code,title in news.execute("SELECT code,title FROM news WHERE created>? AND photo LIKE 'video%' AND state IN ('ready','review') AND code NOT GLOB 'IGV_*' AND code NOT GLOB 'TG_*'",(time.time()-7*86400,)):
            instagram_item(db,dict(shortCode=code,caption=title,videoUrl=True))

def search(term):
    from yt_dlp import YoutubeDL
    with YoutubeDL(dict(quiet=True,no_warnings=True,extract_flat=True,retries=0,
                        extractor_retries=0,socket_timeout=10)) as yt:
        return yt.extract_info('ytsearch20:MLBB '+term+' #shorts',download=False)['entries']

def connect(path='mlbb-ideas.sqlite3'):
    db=sqlite3.connect(path,timeout=5)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS ideas(id TEXT PRIMARY KEY,title TEXT,author TEXT,
      duration INTEGER,views INTEGER,topic TEXT,score INTEGER,stamp REAL,sent INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS cursor_ideas(id INTEGER PRIMARY KEY,pos INTEGER,until REAL);
    INSERT OR IGNORE INTO cursor_ideas VALUES(1,0,0);
    """)
    return db

def pick(db):
    rows=db.execute("SELECT id,title,author,duration,views,topic,score FROM ideas WHERE sent=0 AND stamp>? ORDER BY score DESC LIMIT 200",(time.time()-7*86400,)).fetchall()
    result=[]
    while rows and len(result)<5:
        best=max(rows,key=lambda x:x[6]-14*sum(x[5]==y[5] for y in result)-18*sum(x[2]==y[2] and bool(x[2]) for y in result))
        result.append(best)
        rows=[x for x in rows if x[1].casefold()!=best[1].casefold()]
    return result

def refresh(db):
    pos,until=db.execute("SELECT pos,until FROM cursor_ideas").fetchone()
    pos=abs(pos)
    if until>time.time(): return
    with closing(sqlite3.connect("file:mlbb-only.sqlite3?mode=ro",uri=True)) as video:
        if video.execute("SELECT 1 FROM pauses WHERE platform='YouTube' AND until>?",(time.time(),)).fetchone(): return
    with db:
        db.execute("UPDATE cursor_ideas SET pos=?,until=?",(pos+1,time.time()+90))
        db.execute("DELETE FROM ideas WHERE sent=0 AND stamp<?",(time.time()-7*86400,))
    try:
        entries=search(QUERIES[pos%len(QUERIES)])
        with db:
            for e in entries:
                row=candidate(e) if e else None
                if row:
                    db.execute("INSERT OR IGNORE INTO ideas VALUES(?,?,?,?,?,?,?,?,0)",(*row,time.time()))
    except Exception as exc:
        logging.warning("MLBB strategy lookup %s",type(exc).__name__)
        with db: db.execute("UPDATE cursor_ideas SET until=?,pos=-abs(pos)",(time.time()+900,))

def replenish():
    while True:
        try:
            collect()
            with closing(connect()) as db:
                if db.execute("SELECT count(*) FROM ideas WHERE sent=0 AND stamp>?",(time.time()-7*86400,)).fetchone()[0]<30:
                    refresh(db)
        except Exception:
            logging.exception("Strategy cache")
        time.sleep(1200)

def deliver(owner,api):
    def send(text):
        return api("sendMessage",json=dict(chat_id=owner,text=text))
    try:
        with closing(connect()) as db:
            rows=pick(db)
            if not rows:
                refresh(db)
                rows=pick(db)
            if not rows:
                from urllib.parse import quote_plus
                pos,until=db.execute("SELECT pos,until FROM cursor_ideas").fetchone()
                status="Поиск YouTube временно недоступен." if pos<0 else "Готовых стратегий пока нет."
                buttons=[[dict(text=label,url="https://www.youtube.com/results?search_query="+quote_plus("MLBB "+QUERIES[i]+" #shorts"))] for label,i in (("Матильда и два баффа",0),("Комбо для двоих",1),("Вторжение в лес",3),("Кража Лорда",7),("Скрытые механики",5))]
                api("sendMessage",json=dict(chat_id=owner,text=status+" Можно открыть поиск вручную. Бот продолжит искать в фоне.",reply_markup=dict(inline_keyboard=buttons)))
            for key,title,author,duration,views,topic,score in rows:
                count=f'{views:,}'.replace(',',' ') if views else 'нет данных'
                url='https://www.instagram.com/p/'+key[3:]+'/' if key.startswith('ig:') else 'https://youtu.be/'+key
                length=f'{duration} с' if duration else 'Instagram'
                send(f'🧠 {topic} · {length}\n{title}\n{author} · просмотры {count}\n{url}')
                with db: db.execute("UPDATE ideas SET sent=1 WHERE id=? OR title=?",(key,title))
    except Exception:
        logging.exception("Strategy delivery")
        send("Не удалось завершить подборку стратегий.")
    finally:
        lock.release()

def request(owner,api):
    if lock.acquire(False):
        threading.Thread(target=deliver,args=(owner,api),daemon=True).start()
    else:
        api("sendMessage",json=dict(chat_id=owner,text="Уже собираю стратегии."))
