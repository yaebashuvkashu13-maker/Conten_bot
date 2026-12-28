"""Paired counterfactuals on closed learner trades. No order API."""
from exits import SLIP

LABELS = ("База", "Зеркало", "Зеркало 15с", "Адаптивная")


def replay(path, side, early=False):
    start,b,a = path[0]
    entry = a*(1+SLIP) if side==1 else b*(1-SLIP)
    pending = green = False
    prev = start
    for t,b,a in path[1:]:
        if not (0 < t-prev <= 12 and 0 < b < a):
            return
        prev = t
        px = b*(1-SLIP) if side==1 else a*(1+SLIP)
        net = side*(px/entry-1)
        if pending:
            return t,net
        green |= net>0
        pending = abs(net)>=.001 or t-start>=30 or (early and not green and t-start>=15)


def choose(history):
    if len(history)<20:
        return None
    means=[sum(col)/len(history) for col in zip(*history)]
    return means.index(max(means)) if max(means)>.00005 else None


def fresh():
    return dict(count=0,wins=[0]*4,pnl=[0.]*4,entered=[0]*4,miss=0)


def advance(db,state,name):
    latest=db.execute('SELECT max(t) FROM quotes').fetchone()[0]
    if not latest:
        return
    if 'mirror1' not in state:
        state['mirror1']=dict(cursor=0,cut=latest,history={},last=0,
                              past=fresh(),new=fresh())
    m=state['mirror1']
    rows=db.execute("""SELECT rowid,signal,start,end,side,reason FROM trades
        WHERE name=? AND rowid>? AND start<=? ORDER BY rowid LIMIT 500""",
        (name,m['cursor'],latest-60))
    for rid,signal,start,end,side,reason in rows:
        m['cursor']=rid
        g=m['new' if signal>m['cut'] else 'past']
        if signal<=m['last'] or signal>=start or reason=='gap':
            g['miss']+=1
            continue
        # Both hypothetical exits must be known before training on this example.
        history=m['history'].setdefault(str(side),[])
        action=choose(history)
        path=db.execute("SELECT t,bid,ask FROM quotes WHERE t BETWEEN ? AND ? ORDER BY t",
                        (start,start+60)).fetchall()
        if not path or path[0][0]!=start or not 0<path[0][1]<path[0][2]:
            g['miss']+=1
            continue
        runs=[replay(path,side),replay(path,-side),replay(path,-side,True)]
        if not all(runs) or runs[0][0]!=end:
            g['miss']+=1
            continue
        m['last']=max(t for t,r in runs)
        returns=[r for t,r in runs]
        history.append(returns[:2])
        del history[:-60]
        g['count']+=1
        returns.append(None if action is None else returns[action])
        for i,r in enumerate(returns):
            size=min(10000,10000+g['pnl'][i])
            if r is not None and size>0:
                g['entered'][i]+=1
                g['wins'][i]+=int(r>0)
                g['pnl'][i]+=r*size


def report(state):
    if 'mirror1' not in state:
        return ''
    lines=['Зеркало · отдельно по 10 000 ₽ · победы/входы']
    for key,label in [('new','После запуска'),('past','История')]:
        g=state['mirror1'][key]
        lines.append(f"{label} · сигналов {g['count']} · исключено {g['miss']}")
        if g['count']:
            for i,title in enumerate(LABELS):
                lines.append(f"{title} {g['wins'][i]}/{g['entered'][i]} · {g['pnl'][i]:+.2f} ₽")
    return '\n'.join(lines)
