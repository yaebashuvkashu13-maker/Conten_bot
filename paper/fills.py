"""Matched market execution experiments on stored snapshots, read only."""
import json
import math
import time
from learner import ML, LEAD

KEY = 'execution_v1'
QTY = 25
SLIPS = (0., .00001, .000025, .00005)
LABELS = ('0', '0,001', '0,0025', '0,005', 'Стакан')
TARGETS = (.0001, .0002, .0003)
NAMES = (LEAD, ML, 'Тренд', 'Импульс', 'Разворот')


def sweep(levels, best, side, qty=QTY):
    left, cost, last = qty, 0., best
    if not levels or levels[0][0] != best:
        raise ValueError('missing top')
    for px, volume in levels:
        if not (math.isfinite(px) and px > 0 and side*(px-last) >= 0
                and type(volume) is int and volume > 0):
            raise ValueError('bad depth')
        used = min(left, volume)
        cost += px * used
        left -= used
        if not left:
            return cost/qty
        last = px
    raise ValueError('insufficient depth')


def prices(row, side):
    _, bid, ask, depth = row
    if not 0 < bid < ask or not math.isfinite(ask):
        raise ValueError('invalid spread')
    top = ask if side == 1 else bid
    bids, asks = json.loads(depth)
    book = sweep(asks if side == 1 else bids, top, side)
    return [top*(1+side*x) for x in SLIPS] + [book]


def replay(rows, start, side, timeout, model):
    # Same recorded entry time, exit on the snapshot AFTER each trigger.
    _, base_target, stop = model
    targets = (*TARGETS, base_target)
    first = next(rows, None)
    if not first or first[0] != start or side not in (-1, 1):
        return
    entries = prices(first, side)
    ret = [None]*20
    waiting = set()
    prev = start
    for row in rows:
        t = row[0]
        if not 0 < t-prev <= 12:
            return
        prev = t
        for i, px in enumerate(prices(row, -side)):
            change = side*(px/entries[i]-1)
            for j, target in enumerate(targets):
                k = i*4+j
                if ret[k] is not None:
                    continue
                if k in waiting:
                    ret[k] = change*10000
                elif change >= target or change <= -stop or t-start >= timeout:
                    waiting.add(k)
        if None not in ret:
            return t, ret


def group():
    return dict(n=0, skip=0, bad=0, wins=[0]*20, pnl=[0.]*20)


def add(g, values):
    g['n'] += 1
    for k, v in enumerate(values):
        g['wins'][k] += int(v > 0)
        g['pnl'][k] += v


def advance(db, state, models, now=None):
    latest = db.execute('SELECT max(t) FROM quotes').fetchone()[0]
    if latest is None:
        return
    s = state.setdefault(KEY, dict(cut=time.time() if now is None else now, models={}))
    s['latest'] = latest
    for name in NAMES:
        if name not in models:
            continue
        m = s['models'].setdefault(name, dict(cursor=0, until=0, past=group(), new=group()))
        limit = 30 if name in (ML, LEAD) else 180
        trades = db.execute("""SELECT rowid,signal,start,side,reason,end FROM trades
            WHERE name=? AND rowid>? ORDER BY rowid LIMIT 500""",(name,m['cursor']))
        for rid, signal, start, side, reason, end in trades:
            if start+limit+24 > latest:
                break
            m['cursor'] = rid
            future = bool(signal and signal > s['cut'])
            g = m['new'] if future else m['past']
            if (not signal or not 0 < start-signal <= 8 or signal <= m['until']
                    or reason == 'gap' or (not future and start+limit+24 > s['cut'])):
                g['skip'] += 1
                continue
            path = db.execute("""SELECT t,bid,ask,depth FROM quotes
                WHERE t BETWEEN ? AND ? ORDER BY t""", (start,start+limit+24))
            try:
                result = replay(path, start, side, limit, models[name])
            except (TypeError, ValueError, IndexError, KeyError, OverflowError):
                result = None
            if result is None:
                g['bad'] += 1
                continue
            m['until'] = max(end, result[0])
            add(g, result[1])


def report(path, index=0):
    try:
        s = json.loads(path.read_text())[KEY]
    except (OSError, KeyError, ValueError):
        return 'Исполнение · ждём расчёт'
    groups = s['models']
    name = NAMES[index-1] if index else 'Все стратегии'
    selected = [groups[name]] if index else list(groups.values())
    lines = [f'Исполнение · {name}', 'Виртуально на 10 000 ₽ за вход. Сигналы разных стратегий могут совпадать.',
             'Строка — проскальзывание на сторону в %. Стакан — средняя цена 25 контрактов по доступным уровням.',
             'Спред учтён везде. База — исходная цель стратегии. В каждой ячейке сумма ₽ и доля прибыльных сделок.']
    if time.time()-s['latest'] > 300:
        lines.append('⚠ Котировки устарели')
    for key,label in [('new','После запуска'),('past','История')]:
        gs = [m[key] for m in selected]
        n = sum(g['n'] for g in gs)
        lines.append(f"\n{label} · {n} входов · исключено {sum(g['skip']+g['bad'] for g in gs)}")
        if not n:
            continue
        for i,title in enumerate(LABELS):
            lines.append(title+('%' if i < 4 else ''))
            for j,goal in enumerate(('0,01%', '0,02%', '0,03%', 'База')):
                k = 4*i+j
                pnl = sum(g['pnl'][k] for g in gs)
                wr = 100*sum(g['wins'][k] for g in gs)/n
                lines.append(f'{goal}   {pnl:+.2f} ₽ · {wr:.1f}%')
    lines.append('\n/fills — сводка')
    lines.extend(f'/fills{i} — {n}' for i,n in enumerate(NAMES,1))
    return '\n'.join(lines)
