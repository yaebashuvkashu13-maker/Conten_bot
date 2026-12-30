"""Forward-only paired filter. Control timestamps are shared by all six arms."""

import json, logging, sqlite3, time
from contextlib import closing
from functools import lru_cache
import fills, market_news as news

LABELS = ("Без затрат", "Спред", "Стакан 25")
MIN = 50


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ev1(
        name TEXT,signal REAL,side INTEGER,topic TEXT,forecast TEXT,
        result TEXT,state TEXT, PRIMARY KEY(name,signal))""")
    db.execute("CREATE INDEX IF NOT EXISTS ev_history ON trades(name,end)")


@lru_cache(maxsize=1800)
def returns(a, b, side):
    try:
        values = []
        for d in (side, -side):

            def prices(q, s):
                p = fills.prices(q, s)
                return ((q[1] + q[2]) / 2, p[0], p[-1])

            values.extend(
                d * (y / x - 1) * 10000 for x, y in zip(prices(a, d), prices(b, -d))
            )
        return values
    except (ValueError, TypeError, IndexError):
        return None


def quote(db, t):
    return db.execute("SELECT t,bid,ask,depth FROM quotes WHERE t=?", (t,)).fetchone()


def forecast(db, name, t, side, bid, ask):
    # Similar directions and spread buckets, shrunk toward the strategy average.
    rows = db.execute(
        """SELECT x.side,q.bid,q.ask,a.t,a.bid,a.ask,a.depth,b.t,b.bid,b.ask,b.depth
        FROM trades x JOIN quotes q ON q.t=x.signal JOIN quotes a ON a.t=x.start
        JOIN quotes b ON b.t=x.end WHERE x.name=? AND x.end<? AND x.end>?
        AND x.reason!='gap' ORDER BY x.end DESC LIMIT 250""",
        (name, t, t - 13 * 86400),
    )
    history = []
    for r in rows:
        v = returns(r[3:7], r[7:], r[0])
        if v:
            match = r[0] == side and (r[2] / r[1] > 1.00015) == (ask / bid > 1.00015)
            history.append((match, v))
    n = len(history)
    if n < MIN:
        return dict(n=n, arms=[])
    w = [30 / n + same for same, _ in history]
    arms = []
    for col in zip(*(v for _, v in history)):
        gain = sum(p * x for p, x in zip(w, col) if x > 0)
        loss = sum(p * x for p, x in zip(w, col) if x < 0)
        wins = sum(p for p, x in zip(w, col) if x > 0)
        losses = sum(p for p, x in zip(w, col) if x < 0)
        arms.append(
            dict(
                ev=(gain + loss) / sum(w),
                win=wins / sum(w),
                gain=gain / wins if wins else 0,
                loss=loss / losses if losses else 0,
            )
        )
    return dict(n=n, arms=arms)


def record(db, name, t, side, bid, ask):
    pred = forecast(db, name, t, side, bid, ask)
    db.execute(
        "INSERT OR IGNORE INTO ev1 VALUES(?,?,?,?,?,NULL,'pending')",
        (name, t, side, news.context(news.load(), t), json.dumps(pred)),
    )


def finish(db, name, signal, start, end, side, gap):
    v = None if gap else returns(quote(db, start), quote(db, end), side)
    db.execute(
        "UPDATE ev1 SET result=?,state=? WHERE name=? AND signal=? AND state='pending'",
        (json.dumps(v), "done" if v else "invalid", name, signal),
    )


def safe(fn, db, *args):
    try:
        fn(db, *args)
    except Exception as e:
        logging.warning("EV %s %s", fn.__name__, type(e).__name__)


def reaction(db, t):
    # First available quote after receipt. Never use a pre-release reference price.
    rows = db.execute(
        "SELECT t,(ask+bid)/2 FROM quotes WHERE t>=? AND t<=? ORDER BY t", (t, t + 924)
    ).fetchall()
    if not rows or rows[0][0] - t > 12:
        return "нет котировки"
    base = rows[0][1]
    result = []
    prev = rows[0][0]
    for stamp, price in rows:
        if stamp - prev > 12:
            break
        prev = stamp
        if stamp - rows[0][0] >= (60, 300, 900)[len(result)]:
            result.append(f"{(price/base-1)*100:+.3f}%")
            if len(result) == 3:
                break
    return " / ".join(result) or "ожидание"


def news_report(db, now):
    s = news.load()
    lines = [
        "RSS · реакция Neo BTC через 1 / 5 / 15 мин после получения",
        " · ".join(
            k + (" ✓" if 0 <= now - s["ok"].get(k, 0) < 240 else " ?")
            for k in news.FEEDS
        ),
    ]
    events = [e for e in s["events"] if 0 <= now - e["seen"] < 86400]
    for e in reversed(events[-6:]):
        stamp = time.strftime("%H:%M", time.gmtime(e["seen"] + 10800))
        lines.append(
            f"{stamp} МСК · {e['source']} · {e['topic']}\n{e['title']}\n"
            + (reaction(db, e["seen"]) if e["fresh"] else "архив или задержка >5 мин")
        )
    if not events:
        lines.append("Нет релевантных заголовков за сутки")
    lines.append(
        "Все исходные входы по стакану за 15 мин после последней свежей новости · с запуска"
    )
    for topic, n, pnl in db.execute(
        """SELECT topic,count(*),sum(json_extract(result,'$[2]')) FROM ev1 WHERE state='done' GROUP BY topic"""
    ):
        lines.append(f"{topic} · {n} · {pnl:+.2f} ₽")
    return "\n".join(
        lines
        + ["Совпадение по времени не доказывает связь. Новости не управляют входами."]
    )


def report(db, name=None):
    rows = db.execute(
        "SELECT name,side,forecast,result,state FROM ev1 WHERE (? IS NULL OR name=?) ORDER BY signal DESC",
        (name, name),
    )
    totals = [[0, 0, 0.0, 0.0, 0.0] for _ in range(6)]
    count = bad = warm = pending = 0
    last = ""
    for strategy, d, p, r, state in rows:
        count += 1
        f = json.loads(p)
        if count == 1:
            last = f"Последний · {strategy} · {'лонг' if d==1 else 'шорт'} · история {f['n']}"
            for a, label in zip(f["arms"][2::3], ("Прямой", "Зеркало")):
                last += f"\n{label} по стакану · МО {a['ev']:+.2f} ₽ · {'вход' if a['ev']>0 else 'пропуск'} · P+ {a['win']:.0%} · средние {a['gain']:+.2f}/{a['loss']:+.2f} ₽"
        if state == "pending":
            pending += 1
        elif state != "done":
            bad += 1
        elif not f["arms"]:
            warm += 1
        else:
            for z, a, val in zip(totals, f["arms"], json.loads(r)):
                z[3] += val
                if a["ev"] > 0:
                    z[0] += 1
                    z[1] += val > 0
                    z[2] += val
                    z[4] += a["ev"]
    lines = [
        "МО · " + (name or "все стратегии") + " · с запуска · 10 000 ₽ на сигнал",
        f"Сигналов {count} · прогрев {warm} · ожидают {pending} · исключено {bad}",
        f"Сравнимых {count-bad-warm-pending} · победы/входы · итог / без фильтра · сумма МО",
    ]
    for i, (n, w, pnl, base, ev) in enumerate(totals):
        if i % 3 == 0:
            lines.append("Прямой" if not i else "Зеркало")
        lines.append(
            f"{LABELS[i%3]} · {w}/{n} · {pnl:+.2f} / {base:+.2f} · {ev:+.2f} ₽"
        )
    return "\n".join(
        lines
        + [
            last,
            "Одинаковое время выхода по базовой сделке. Без затрат — середина спреда.",
            " · ".join(f"/ev{i} {v}" for i, v in enumerate(fills.NAMES, 1)),
        ]
    )


def read(uri, cmd):
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            if cmd == "/news":
                return news_report(db, time.time())
            return report(db, None if cmd == "/ev" else fills.NAMES[int(cmd[-1]) - 1])
    except (sqlite3.Error, ValueError, OSError):
        return "Отчёт временно недоступен"
