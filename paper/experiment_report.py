"""Private reports for the five matched comparisons. No automatic notifications."""
import datetime as dt
import sqlite3
import time
from contextlib import closing

import fills
from experiments import STABLE, LATE, REPEAT, TARGET
from paper import MSK

URI = "file:/var/lib/arvi-experiments/experiments.db?mode=ro"
BUTTON = "🧪 Гипотезы"
ARCHIVE = "🗂 Архив гипотез"
NAMES = fills.NAMES
LABELS = ("Перевес 4 с", "Фильтр поглощения", "Проверка отставания",
          "Без повторов на спаде", "Плавающий тейк")
COMMANDS = {BUTTON: "/tests", ARCHIVE: "/testpast",
            **{s:s for s in ("/tests","/testsday","/testpast")},
            **{f"/tests{i}":f"/tests{i}" for i in range(1,len(NAMES)+1)}}


def aggregate(db, lo, hi, name=None):
    where = "s.signal>=? AND s.signal<?"
    args = (lo,hi)
    if name:
        where += " AND s.name=?"
        args += (name,)
    counts = {m:(total,valid) for m,total,valid in db.execute(
        f"SELECT s.name,count(*),sum(s.valid) FROM signals s WHERE {where} GROUP BY s.name", args)}
    grouped = db.execute(f"""SELECT s.name,c.rule,count(*),count(c.trial),
        sum(c.ctrl>0),coalesce(sum(c.trial>0),0),sum(c.ctrl),coalesce(sum(c.trial),0),
        sum(c.raw_ctrl),coalesce(sum(c.raw_trial),0),
        sum(c.trial IS NULL AND c.ctrl>0),sum(c.trial IS NULL AND c.ctrl<0),
        sum(c.original),sum(CASE WHEN c.details='1' THEN c.ctrl ELSE 0 END)
        FROM signals s JOIN comparisons c ON s.id=c.id WHERE {where}
        GROUP BY s.name,c.rule""",args)
    return counts,{(m,k):row for m,k,*row in grouped}


def ratio(a,b):
    return f"{100*a/b:.1f}%" if b else "—"


def detail(k,r):
    n,used,bw,w,b,p,bg,g,lost,saved,old,single = r
    lines=[f"{LABELS[k]} · {used}/{n} · {ratio(bw,n)} → {ratio(w,used)}",
           f"По стакану {b:+.2f} → {p:+.2f} ₽ · Δ {(p-b)/n:+.3f} ₽/сигнал",
           f"До затрат {bg:+.2f} → {g:+.2f} ₽"]
    if k != TARGET:
        lines.append(f"Пропущено плюсов {lost}, минусов {saved}")
    if k == STABLE:
        lines.append(f"Δ к одному снимку с тем же порогом {(p-single)/n:+.3f} ₽/сигнал")
    if k == LATE:
        lines.append(f"С учётом ожидания Δ {(p-old)/n:+.3f} ₽/сигнал к исходному входу")
    return "\n".join(lines)


def section(db, lo, hi, title, past, name=None):
    totals, results = aggregate(db,lo,hi,name)
    rules = (LATE,REPEAT,TARGET) if past else range(len(LABELS))
    lines = [title]
    for m in ([name] if name else NAMES):
        total,valid = totals.get(m,(0,0))
        header = f"/tests{NAMES.index(m)+1} · {m}" if not name else m
        if not total:
            lines.append(header+" · нет закрытых сигналов")
            continue
        lines.append(f"\n{header} · пригодно {valid}/{total}")
        for k in rules:
            r = results.get((m,k))
            if not r:
                lines.append(LABELS[k]+" · нет пар")
            elif name:
                lines.append(detail(k,r))
            else:
                n,used,bw,w,b,p = r[:6]
                lines.append(f"{LABELS[k]} · {used}/{n} · {ratio(bw,n)} → {ratio(w,used)} · {(p-b)/n:+.3f}")
    return "\n".join(lines)


def read(cmd, uri=URI, now=None):
    now = time.time() if now is None else now
    day = dt.datetime.fromtimestamp(now,MSK).replace(hour=0,minute=0,second=0,microsecond=0)
    try:
        with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            row = db.execute("SELECT cut,heartbeat,pending FROM progress").fetchone()
            if not row:
                return "Гипотезы · начинаю расчёт"
            cut,heartbeat,pending = row
            name = NAMES[int(cmd[-1])-1] if cmd[-1].isdigit() else None
            lines = ["Гипотезы · входы/сравнимые сигналы · винрейт базы → теста · Δ ₽ на сигнал"]
            if now-heartbeat>90:
                lines.append("⚠ Расчёт давно не обновлялся")
            elif pending:
                lines.append("Пересчёт ещё идёт. Данные неполные.")
            if cmd != "/testpast":
                start = max(day.timestamp(), cut) if cmd=="/testsday" else cut
                stamp = dt.datetime.fromtimestamp(start,MSK)
                lines.append(section(db,start,now+1,f"С {stamp:%d.%m %H:%M} МСК",False,name))
            if name or cmd=="/testpast":
                lines.append(section(db,0,cut,"Архив до запуска · только три проверки",True,name))
            lines += ["На 10 000 ₽ по стакану 25 контрактов. У пропуска результат 0 ₽. "
                      "Плюс в Δ означает улучшение к базе, возможен общий убыток.",
                      "Для проверки отставания обе цены входа взяты на следующей котировке. "
                      "У тейка свой контроль с фиксированной целью.",
                      "Группы пересекаются. Первые сделки не доказывают эффективность.",
                      "/tests все · /testsday сегодня · /testpast архив · /tests1 — /tests5 детали"]
            return "\n\n".join(lines)
    except sqlite3.Error:
        return "Гипотезы · результаты пока недоступны"
