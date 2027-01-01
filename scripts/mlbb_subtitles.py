"""Private, editable guide captions. Always burn from a clean master."""
import json, os, re, secrets, shutil, subprocess, tempfile, time, logging
from pathlib import Path
from mlbb_takes import ASR

ROOT = Path(".guide-captions")
TTL = 86400
LEXICON = {"млбб":"MLBB","эксп":"EXP","ланселот":"Ланселот","линга":"Линга",
           "фанни":"Фанни","ганк":"ганк","скил":"скилл","скилы":"скиллы",
           "минситтар":"Минситтар","хаябуса":"Хаябуса","тимифайт":"тимфайт"}


def normalize(word):
    word = re.sub(r'[{}\\\r\n]', '', word).strip()
    return re.sub(r'[\w-]+',lambda m:LEXICON.get(m[0].lower(),m[0]),word)


def groups(words):
    rows, line = [], []
    for token,start,end,_ in words:
        token = normalize(token)
        a,b = max(0,round(start*100)),round(end*100)
        if not token or b<=a:continue
        if line and (len(line)>=5 or a-line[-1][2]>50 or
                     (len(line)>=3 and line[-1][0].endswith(('.', '?','!',','))) or
                     sum(len(w[0])+1 for w in line)+len(token)>25):
            rows.append(line)
            line=[]
        line.append([token,a,b])
    if line:rows.append(line)
    for left,right in zip(rows,rows[1:]):
        if right[0][1]-left[-1][2]>50:continue
        while len(right)<3 and len(left)>3 and sum(len(w[0])+1 for w in [left[-1],*right])<=26:
            right.insert(0,left.pop())
    return rows


def transcribe(wav):
    raw=subprocess.check_output(['/opt/metro-bot/speech-v1/env/bin/python','-c',ASR,str(wav)],
        env=dict(os.environ,OMP_NUM_THREADS="1"),timeout=360)
    return groups(json.loads(raw))


def ts(v):
    return f"0:{v//6000:02}:{v//100%60:02}.{v%100:02}"


def write_ass(rows,path):
    header="""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,DejaVu Sans,63,&H00FFFFFF,&H00FFFFFF,&H00000000,&H70000000,-1,0,0,0,100,100,0,0,1,4,1,5,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    entries=[]
    for line in rows:
        size=min(63,int(1050/max(1,sum(len(w[0])+1 for w in line))))
        for i,(_,a,b) in enumerate(line):
            end=line[i+1][1] if i+1<len(line) else b
            if end<=a:continue
            text=' '.join((r'{\c&H00E0FF&}'+w[0]+r'{\c&HFFFFFF&}') if j==i else w[0]
                          for j,w in enumerate(line))
            style=r'{\pos(520,1370)\fs'+str(size)+'}'
            entries.append(f"Dialogue: 0,{ts(a)},{ts(end)},Main,,0,0,0,,{style}{text}\n")
    path.write_text(header+''.join(entries),encoding="utf-8")


def burn(master,rows,folder):
    out=folder/'titled.mp4'
    write_ass(rows,folder/'words.ass')
    subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','2','-i',str(master.resolve()),
        '-vf','ass=words.ass','-c:a','copy','-c:v','libx264','-threads','2','-preset','veryfast',
        '-crf','18','-maxrate','5M','-bufsize','7M','-movflags','+faststart',out.name],
        cwd=folder,check=True,timeout=300)
    if not 0<out.stat().st_size<49000000:raise ValueError("caption size")
    return out


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS guide_subs(
        owner INTEGER,mid INTEGER,base TEXT,words TEXT,state TEXT,stamp REAL,
        PRIMARY KEY(owner,mid))""")


def button():
    return [dict(text="✏️ Исправить субтитры",callback_data="cut:subs")]


def prepare(master):
    rows=transcribe(master.with_suffix('.clean.wav'))
    if not rows or not any(len(w[0]) for line in rows for w in line):return master,None
    out=burn(master,rows,master.parent)
    ROOT.mkdir(mode=0o700,exist_ok=True)
    name=secrets.token_hex(16)+'.mp4'
    shutil.copyfile(master,ROOT/name)
    return out,(name,rows)


def save(db,owner,mid,name,rows):
    init(db)
    db.execute("INSERT OR REPLACE INTO guide_subs VALUES(?,?,?,?,'ready',?)",
               (owner,mid,name,json.dumps(rows,ensure_ascii=False),time.time()))


def correct(rows,text):
    for line in text.splitlines():
        m=re.fullmatch(r'(\d{1,3})[.)]?\s+(.+)',line.strip())
        if not m or not 1<=int(m[1])<=len(rows):raise ValueError()
        index=int(m[1])-1
        tokens=m[2].split()
        if len(tokens)>5 or len(m[2])>36 or re.search(r'[{}\\]',m[2]):raise ValueError()
        old=rows[index]
        if len(tokens)==len(old):
            for word,new in zip(old,tokens):word[0]=new
        else:
            a,b=old[0][1],old[-1][2]
            if b-a<len(tokens):raise ValueError()
            t=[a+(b-a)*i//len(tokens) for i in range(len(tokens)+1)]
            rows[index]=[[w,t[i],t[i+1]] for i,w in enumerate(tokens)]
    return rows


def handle(db,owner,m,q,api):
    cmd=m.get('text','').strip()
    edit=q.get('data')=='cut:subs'
    if not edit and (q or not cmd or (not cmd[0].isdigit() and cmd!='/cancel')):return False
    init(db)
    def tell(text):
        api('sendMessage',json=dict(chat_id=owner,text=text))
        return True
    if edit:
        api('answerCallbackQuery',json=dict(callback_query_id=q['id']))
        mid=m['message_id']
        row=db.execute("SELECT base,words,state FROM guide_subs WHERE owner=? AND mid=? AND stamp>?",(owner,mid,time.time()-TTL)).fetchone()
        if not row or not (ROOT/row[0]).exists():return tell("Срок правки истёк.")
        if row[2] not in ('ready','edit'):return tell("Уже собираю превью.")
        db.execute("UPDATE guide_subs SET state='ready' WHERE owner=? AND state='edit'",(owner,))
        db.execute("UPDATE guide_subs SET state='edit' WHERE owner=? AND mid=?",(owner,mid))
        lines=[f"{i}. "+' '.join(w[0] for w in group) for i,group in enumerate(json.loads(row[1]),1)]
        return tell("Пришли номер и новую строку, например «3 Иди на EXP». Можно несколько строк одним сообщением. Отмена /cancel\n\n"+'\n'.join(lines))
    row=db.execute("SELECT mid,words FROM guide_subs WHERE owner=? AND state='edit'",(owner,)).fetchone()
    if not row:return False
    if cmd=='/cancel':
        db.execute("UPDATE guide_subs SET state='ready' WHERE owner=? AND state='edit'",(owner,))
        return tell("Правка отменена.")
    if not re.match(r'^\d{1,3}[.)]?\s+',cmd):return False
    try:rows=correct(json.loads(row[1]),cmd)
    except ValueError:return tell("Укажи номер и от 1 до 5 слов, до 36 символов. Отмена /cancel")
    db.execute("UPDATE guide_subs SET state='queued',words=?,stamp=? WHERE owner=? AND mid=? AND state='edit'",
               (json.dumps(rows),time.time(),owner,row[0]))
    return tell("Обновляю субтитры. Кадры и голос сохраню.")


def process(db,owner,api):
    init(db)
    now=time.time()
    db.execute("DELETE FROM guide_subs WHERE stamp<?",(now-TTL,))
    for p in ROOT.glob('*.mp4'):
        if p.stat().st_mtime<now-TTL and not db.execute("SELECT 1 FROM guide_subs WHERE base=?",(p.name,)).fetchone():
            p.unlink(missing_ok=True)
    db.execute("UPDATE guide_subs SET state='queued' WHERE state='working' AND stamp<?",(now-600,))
    row=db.execute("SELECT mid,base,words FROM guide_subs WHERE owner=? AND state='queued' LIMIT 1",(owner,)).fetchone()
    if not row:return False
    mid,name,raw=row
    if not db.execute("UPDATE guide_subs SET state='working',stamp=? WHERE owner=? AND mid=? AND state='queued'",(now,owner,mid)).rowcount:return False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            rows=json.loads(raw)
            out=burn(ROOT/name,rows,Path(tmp))
            with out.open('rb') as f:
                msg=api('sendVideo',data=dict(chat_id=owner,caption='Превью с исправленными субтитрами',
                    reply_markup=json.dumps(dict(inline_keyboard=[button()]))),files=dict(video=('guide.mp4',f,'video/mp4')))
            save(db,owner,msg['message_id'],name,rows)
    except Exception as exc:
        logging.warning("Caption update %s",type(exc).__name__)
        api('sendMessage',json=dict(chat_id=owner,text="Не удалось обновить субтитры. Прежнее видео сохранено."))
    finally:
        db.execute("UPDATE guide_subs SET state='ready' WHERE owner=? AND mid=?",(owner,mid))
    return True
