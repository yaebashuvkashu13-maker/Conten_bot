"""Shadow exits for the 30s learner. All money stays virtual."""
from exits import SLIP

LABELS = ("База", "Трейлинг", "Безубыток", "10 с", "15 с")


def replay(path, start, end, side, entry, size):
    peak = 0
    prev = start
    values = [None]*4
    pending = []
    for t,bid,ask in path:
        if not (0 < t-prev <= 12 and 0 < bid < ask):
            return
        prev = t
        px = bid*(1-SLIP) if side==1 else ask*(1+SLIP)
        ret = side*(px/entry-1)
        for i in pending:
            values[i] = ret*size
        pending = []
        peak = max(peak, ret)
        conditions = (peak >= .0002 and ret <= peak-.0001,
                      peak >= .0002 and ret <= 0,
                      peak == 0 and t-start >= 10,
                      peak == 0 and t-start >= 15)
        pending = [i for i,yes in enumerate(conditions) if yes and values[i] is None]
    if prev == end and prev > start:
        return peak, [ret*size] + [ret*size if v is None else v for v in values]


def predict(g, side, bid, ask):
    # Smoothed estimate from completed, non-overlapping trades only.
    key = str(side) + ('/wide' if ask/bid-1 > .0002 else '/tight')
    base = (g['hits']+1)/(g['n']+2)
    wins,total = g['bins'].get(key,[0,0])
    return key, (wins+10*base)/(total+10), base


def advance(db, state, name):
    g=state.setdefault('guard1',dict(cursor=0,cash=10000,n=0,miss=0,hits=0,
        bins={},errors=[0.,0.],pnl=[0.]*5,wins=[0]*5,positive=0))
    rows=db.execute("""SELECT rowid,signal,start,end,side,entry,pnl,reason
        FROM trades WHERE name=? AND rowid>? ORDER BY rowid LIMIT 500""",(name,g['cursor']))
    for rid,signal,start,end,side,entry,pnl,reason in rows:
        size=min(10000,g['cash'])
        g['cursor']=rid
        g['cash']+=pnl
        quote=db.execute("SELECT bid,ask FROM quotes WHERE t=?",(signal,)).fetchone()
        if not quote or not signal<start or reason=='gap' or signal<=g.get('last',0):
            g['miss']+=1
            continue
        key,p,base=predict(g,side,*quote)
        path=db.execute("SELECT t,bid,ask FROM quotes WHERE t>? AND t<=? ORDER BY t",(start,end))
        item=replay(path,start,end,side,entry,size)
        if not item or abs(item[1][0]-pnl)>.0001:
            g['miss']+=1
            continue
        peak,values=item
        hit=int(peak>=.0002)
        g['last']=end
        g['positive']+=int(peak>0)
        g['hits']+=hit
        g['n']+=1
        bucket=g['bins'].setdefault(key,[0,0])
        bucket[0]+=hit
        bucket[1]+=1
        for i,prob in enumerate((p,base)):
            g['errors'][i]+=(prob-hit)**2
        for i,value in enumerate(values):
            g['pnl'][i]+=value
            g['wins'][i]+=int(value>0)


def report(state):
    g=state.get('guard1')
    if not g or not g['n']:
        return "Выходы 30 с · ждём данные"
    n=g['n']
    lines=[f"Выходы 30 с · {n} сделок за всё время · пропусков {g['miss']}"]
    for label,v,w in zip(LABELS,g['pnl'],g['wins']):
        lines.append(f"{label} {v:+.2f} ₽ · {w} в плюс")
    lines.append(f"Были в плюсе {g['positive']} · достигли +0,02% {g['hits']}")
    lines.append("Ошибка прогноза / базы %.3f / %.3f (меньше лучше)"%tuple(x/n for x in g['errors']))
    return '\n'.join(lines)
