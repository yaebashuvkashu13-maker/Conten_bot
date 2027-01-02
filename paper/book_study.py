"""Forward-only paired pressure tests. All book times are local receipt times."""
from contextlib import closing
import datetime as dt
import json
import math
import sqlite3
import time

import fills
import flow_eval
from pressure import MAX_AGE

URI = "file:/var/lib/arvi-experiments/experiments.db?mode=ro"
MSK = dt.timezone(dt.timedelta(hours=3))
NAMES = fills.NAMES
COMMANDS = {"/books", "/booksday"} | {
    f"/books{i}{suffix}" for i in range(1,len(NAMES)+1) for suffix in ("","day")
}


def init(db, now):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS book_launch(id INTEGER PRIMARY KEY,cut REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS book_checks(
            id INTEGER PRIMARY KEY, net REAL NOT NULL, weakest REAL NOT NULL,
            w3 REAL,w5 REAL,w10 REAL,touch REAL,through REAL);
    """)
    db.execute("INSERT OR IGNORE INTO book_launch VALUES(1,?)",(now,))


def measure(flow, signal, side):
    rows = flow.execute("""SELECT t,data FROM samples WHERE t BETWEEN ? AND ?
                           ORDER BY t DESC""",(signal-12,signal)).fetchall()
    if not rows or signal-rows[0][0]>2.5:
        return
    minima = [None]*3
    recent = None
    stamps = [set(),set()]
    first = None
    low = 1.
    for t,raw in rows:
        try:
            pair = json.loads(raw)
            if len(pair)!=2 or (recent and recent[0]-t>1.6):
                break
            times = tuple(v["book_t"] for v in pair)
            if any(not 0<=t-x<=MAX_AGE for x in times):
                break
            if recent and any(x>y for x,y in zip(times,recent[1])):
                break
            if first is None and any(signal-x>MAX_AGE for x in times):
                break
            shares = []
            for v in pair:
                b,a = v["depth"]
                if min(b,a)<=0 or not math.isfinite(b+a):
                    return
                shares.append((b if side==1 else a)/(b+a))
        except (ValueError,TypeError,KeyError,OverflowError):
            break
        low = min(low,*shares)
        if first is None:
            first = low
            if signal-t>1.5:
                break
        recent = (t,times)
        for seen,x in zip(stamps,times):
            seen.add(x)
        for i,seconds in enumerate((3,5,10)):
            # Use only the shortest suffix bracketing the left boundary.
            if t<=signal-seconds and minima[i] is None:
                minima[i] = low if all(len(s)>=3 for s in stamps) else -1
        if t<=signal-10:
            break
    if first is not None:
        return (first,*(None if x==-1 else x for x in minima))


def record(db, flow, rid, signal, side, net, path):
    cut = db.execute("SELECT cut FROM book_launch WHERE id=1").fetchone()[0]
    if signal < cut:
        return
    data = measure(flow,signal,side)
    if data is not None:
        db.execute("INSERT INTO book_checks VALUES(?,?,?,?,?,?,?,?)",
                   (rid,net,*data,*flow_eval.limits(path,side)))


def line(label,values,total):
    n=len(values)
    if not n:
        return f"{label} · 0/{total} · —"
    net=sum(values)
    rate=100*sum(v>0 for v in values)/n
    trimmed=net-max(values)
    return (f"{label} · {n}/{total} · {rate:.1f}% · {net:+.2f} ₽ · "
            f"{net/total:+.3f} · без лучшей {trimmed:+.2f} ₽")


def section(db,name,lo,hi,full):
    # Missing windows are excluded from both arms. Unfilled orders earn zero.
    total=db.execute("SELECT count(*) FROM signals WHERE name=? AND signal>=? AND signal<?",
                     (name,lo,hi)).fetchone()[0]
    rows=db.execute("""SELECT side,net,weakest,w3,w5,w10,touch,through FROM signals
                       JOIN book_checks USING(id) WHERE name=? AND signal>=? AND signal<?
                       ORDER BY signal,id""",(name,lo,hi)).fetchall()
    n=len(rows)
    lines=[f"{name} · сравнимых {n}, без данных {total-n}"]
    if not n:
        return lines
    lines.append(line("База",[r[1] for r in rows],n))
    chosen=[r for r in rows if r[2]>=.70]
    for k in ((55,60,65,70,75,80) if full else (70,75,80)):
        lines.append(line(f"{k}%",[r[1] for r in rows if r[2]>=k/100],n))
    if full:
        for i,sec in enumerate((3,5,10),3):
            usable=[r for r in rows if r[i] is not None]
            single=[r[1] for r in usable if r[2]>=.70]
            lines.append(line(f"70% ≥{sec} с",[r[1] for r in usable if r[i]>=.70],len(usable)))
            lines.append(f"  Нет окна {n-len(usable)} · 70% сразу на тех же {len(single)} входах {sum(single):+.2f} ₽")
        for i,label in ((6,"Касание"),(7,"Проход")):
            vals=[r[i] for r in chosen if r[i] is not None]
            lines.append(line("70% "+label,vals,n))
            lines.append(f"  Не исполнилось по модели {len(chosen)-len(vals)} из {len(chosen)}")
        for side,label in ((1,"Лонг"),(-1,"Шорт")):
            group=[r for r in rows if r[0]==side]
            lines.append(line(label+" база",[r[1] for r in group],len(group)))
            lines.append(line(label+" 70%",[r[1] for r in chosen if r[0]==side],len(group)))
    return lines


def read(cmd,uri=URI,now=None):
    now=time.time() if now is None else now
    day=dt.datetime.fromtimestamp(now,MSK).replace(hour=0,minute=0,second=0,microsecond=0)
    index=cmd.removesuffix("day")[6:]
    try:
        with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
            db.execute("BEGIN")
            cut=db.execute("SELECT cut FROM book_launch WHERE id=1").fetchone()[0]
            heartbeat,pending=db.execute("SELECT heartbeat,pending FROM progress").fetchone()
            start=max(cut,day.timestamp()) if cmd.endswith("day") else cut
            lines=[f"Перевес на обеих биржах · с {dt.datetime.fromtimestamp(start,MSK):%d.%m %H:%M:%S} МСК",
                   "Входы/сигналы · винрейт · итог · ₽/сигнал · итог без лучшей сделки"]
            if pending or now-heartbeat>90:
                lines.append("⚠ Расчёт неполный или задержан")
            if index:
                name=NAMES[int(index)-1]
                lines.extend(section(db,name,start,now+1,True))
                if not cmd.endswith("day"):
                    vals=[v for v, in db.execute("""SELECT net FROM signals JOIN book_checks USING(id)
                        WHERE name=? AND signal>=? AND signal<=? AND weakest>=.70
                        ORDER BY signal,id LIMIT 400""",(name,cut,now))]
                    lines.append("70% · отдельные этапы по порядку сигналов")
                    for label,part,size in (("Первые",vals[:100],100),("Следующие",vals[100:],300)):
                        lines.append(f"{label} {len(part)}/{size} · {sum(part):+.2f} ₽")
                lines.append("Лимит на своей стороне до 10 с, выход по рынку вместе с базой. Очередь неизвестна. Устойчивость по секундным снимкам.")
            else:
                for i,name in enumerate(NAMES,1):
                    lines.extend(section(db,name,start,now+1,False))
                    lines.append(f"/books{i} · /books{i}day")
            lines.append("После спреда и глубины на 25 контрактов, пересчёт на 10 000 ₽. Пропуск = 0 ₽. Группы пересекаются.\n/books весь тест · /booksday сегодня")
            return "\n".join(lines)
    except (sqlite3.Error,TypeError):
        return "Перевес · расчёт пока недоступен."
