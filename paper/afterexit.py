"""Read-only, matched post-timeout observations. Never feed these into trading."""
import json
import time

from exits import SLIP
import mirror

KEY = "after_exit_v1"
TIMES = (30, 60, 120, 300, 600)
NOMINAL = 10000


def trace(path, end, side, entry, target, stop):
    """Mark at first quote at/after each horizon. Orders fill one tick later."""
    prev = end
    protected = None
    pending = False
    observations = []
    for t, bid, ask in path:
        if not (0 < t-prev <= 12 and 0 < bid < ask):
            return
        prev = t
        price = bid*(1-SLIP) if side == 1 else ask*(1+SLIP)
        ret = side*(price/entry-1)
        if pending:
            protected = ret
            pending = False
        if observations and len(observations[-1]) == 1:
            observations[-1].append(ret if protected is None else protected)
            if len(observations) == len(TIMES):
                return observations
        if t-end >= TIMES[len(observations)]:
            observations.append([ret])
        if protected is None and (ret >= target or ret <= -stop):
            pending = True


def bucket():
    return dict(n=0, miss=0, losses=0, wins=0, base=0.,
                steps=[dict(up=0, down=0, mark=0., delta=0., better=0., worse=0.)
                       for _ in TIMES])


def observe(group, base, steps):
    group['n'] += 1
    group['losses'] += int(base < 0)
    group['wins'] += int(base > 0)
    group['base'] += NOMINAL*base
    for row, (mark, fill) in zip(group['steps'], steps):
        row['up'] += int(base < 0 < mark)
        row['down'] += int(base > 0 > mark)
        row['mark'] += NOMINAL*(mark-base)
        delta = NOMINAL*(fill-base)
        row['delta'] += delta
        row['better'] += max(delta, 0)
        row['worse'] += min(delta, 0)


def pairs(db, s, latest, name):
    # Independent paired test, matching the mirror's non-overlap and fill rules.
    g = s['pairs'].setdefault(name, dict(cursor=0, last=0, n=0, base=0, rev=0, both=0, miss=0))
    rows = db.execute("""SELECT rowid,signal,start,end,side,reason FROM trades
        WHERE name=? AND rowid>? ORDER BY rowid LIMIT 500""", (name,g['cursor']))
    for rid, signal, start, end, side, reason in rows:
        if start+60 > latest:
            break
        g['cursor'] = rid
        if not signal or not g['last'] < signal < start or reason == 'gap':
            g['miss'] += 1
            continue
        path = db.execute('SELECT t,bid,ask FROM quotes WHERE t BETWEEN ? AND ? ORDER BY t',
                          (start,start+60)).fetchall()
        if not path or path[0][0] != start or not 0 < path[0][1] < path[0][2]:
            g['miss'] += 1
            continue
        a, b, early = mirror.replay(path,side), mirror.replay(path,-side), mirror.replay(path,-side,True)
        if not a or not b or not early or a[0] != end:
            g['miss'] += 1
            continue
        g['last'] = max(a[0], b[0], early[0])
        g['n'] += 1
        g['base'] += int(a[1] > 0)
        g['rev'] += int(b[1] > 0)
        g['both'] += int(a[1] < 0 and b[1] < 0)


def advance(db, state, models, paired):
    latest = db.execute('SELECT max(t) FROM quotes').fetchone()[0]
    if latest is None:
        return
    s = state.setdefault(KEY, dict(cursor=0, groups={}, total=bucket(), pairs={}))
    s['latest'] = latest
    for name in paired:
        pairs(db,s,latest,name)
    rows = db.execute("""SELECT rowid,name,end,side,entry,exit FROM trades
        WHERE rowid>? AND reason='timeout' ORDER BY rowid LIMIT 500""",(s['cursor'],))
    for rid,name,end,side,entry,price in rows:
        if end+625 > latest:
            break
        s['cursor'] = rid
        if name not in models:
            continue
        group = s['groups'].setdefault(name,bucket())
        steps = None
        if side in (-1,1) and entry > 0 and price > 0:
            _, target, stop = models[name]
            path = db.execute('SELECT t,bid,ask FROM quotes WHERE t>? AND t<=? ORDER BY t',
                              (end,end+625))
            steps = trace(path,end,side,entry,target,stop)
        for g in (group,s['total']):
            if steps is None:
                g['miss'] += 1
            else:
                observe(g,side*(price/entry-1),steps)
    s['pending'] = db.execute("SELECT count(*) FROM trades WHERE rowid>? AND reason='timeout'",
                              (s['cursor'],)).fetchone()[0]


def report(path):
    try:
        s = json.loads(path.read_text())[KEY]
    except (OSError,ValueError,KeyError):
        return "После выхода · ждём расчёт"
    out = ["⏱ После выхода по времени · вся история",
           "Виртуально по 10 000 ₽ на вход. Сделки могут пересекаться. Это не доход депозита.",
           f"Ожидают расчёта {s['pending']} · пропуски {s['total']['miss']}"]
    if time.time()-s['latest'] > 300:
        out.append("⚠ Котировки устарели")
    out.extend(["−→+ и +→− по цене закрытия на отметке, без стопа и цели.",
                "Δ цены в ₽ к факту. Δ со стопом и целью учитывает исполнение на следующей котировке."])
    for name,g in [('Все стратегии',s['total']), *s['groups'].items()]:
        if not g['n']:
            continue
        out.append(f"\n{name} · {g['n']} · плюс {g['wins']} / минус {g['losses']} · {g['base']:+.2f} ₽")
        out.append("Сек · −→+ / +→− · Δ цены · Δ со стопом и целью")
        for t,r in zip(TIMES,g['steps']):
            line = f"{t} · {r['up']} / {r['down']} · {r['mark']:+.2f} · {r['delta']:+.2f}"
            if name == 'Все стратегии':
                line += f" ({r['better']:+.2f} / {r['worse']:+.2f})"
            out.append(line)
    out.append("\n🪞 Все парные входы 30 с · включая стопы и цели")
    for name,g in s['pairs'].items():
        n = g['n']
        if n:
            out.append(f"{name} · {n} пар · исключено {g['miss']}\nБаза {100*g['base']/n:.1f}% · зеркало {100*g['rev']/n:.1f}% · обе в минус {g['both']} ({100*g['both']/n:.1f}%)")
    return '\n'.join(out)
