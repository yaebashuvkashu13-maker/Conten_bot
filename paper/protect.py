"""Protective stops on identical recorded paper entries; no orders."""
import json
from exits import SLIP

LABELS=('База','Первый плюс → 0','0,01% → 0','0,02% → 0,01%','0,03% → трейлинг')


def replay(path,start,end,entry,side,size):
    prev=start
    peak=0
    values=[None]*4
    pending=[]
    for t,bid,ask in path:
        if not (0<t-prev<=12 and 0<bid<ask):
            return
        prev=t
        ret=side*((bid*(1-SLIP) if side==1 else ask*(1+SLIP))/entry-1)
        for k in pending:
            values[k]=ret*size
        peak=max(peak,ret)
        cuts=(peak>0 and ret<=0, peak>=.0001 and ret<=0,
              peak>=.0002 and ret<=.0001,peak>=.0003 and ret<=peak-.0001)
        pending=[k for k,hit in enumerate(cuts) if hit and values[k] is None]
    if prev==end and prev>start:
        base=ret*size
        return [base]+[base if v is None else v for v in values]


def group():
    return dict(n=0,miss=0,rows=[dict(loss=0,gain=0,peak=0,dd=0) for _ in LABELS])


def advance(db,state,name):
    if 'protect1' not in state:
        state['protect1']=dict(cut=db.execute('SELECT max(t) FROM quotes').fetchone()[0] or 0)
    s=state['protect1']
    m=s.setdefault(name,dict(cursor=0,cash=10000,past=group(),new=group()))
    for rid,start,end,entry,side,pnl,reason in db.execute(
            "SELECT rowid,start,end,entry,side,pnl,reason FROM trades WHERE name=? AND rowid>? ORDER BY rowid LIMIT 1000",(name,m['cursor'])):
        g=m['past' if start<=s['cut'] else 'new']
        path=db.execute("SELECT t,bid,ask FROM quotes WHERE t>? AND t<=? ORDER BY t",(start,end))
        vals=replay(path,start,end,entry,side,min(10000,m['cash']))
        m['cursor']=rid
        m['cash']+=pnl
        if reason=='gap' or not vals or abs(vals[0]-pnl)>.0001:
            g['miss']+=1
            continue
        g['n']+=1
        for row,v in zip(g['rows'],vals):
            row['loss']+=min(0,v)
            row['gain']+=max(0,v)
            total=row['loss']+row['gain']
            row['peak']=max(row['peak'],total)
            row['dd']=max(row['dd'],row['peak']-total)


def report(path):
    s=json.loads(path.read_text()).get('protect1',{})
    lines=['Защита · симуляция, ₽','Убытки / прибыль / итог / макс. просадка по закрытиям']
    for k,label in [('new','После запуска'),('past','История')]:
        for name,m in s.items():
            if name=='cut':continue
            g=m[k]
            lines.append(f"\n{label} · {name} · {g['n']} сделок, исключено {g['miss']}")
            if g['n']:
                for title,r in zip(LABELS,g['rows']):
                    a,b=r['loss'],r['gain']
                    lines.append(f"{title}  {a:.2f} / {b:.2f} / {a+b:+.2f} / {r['dd']:.2f}")
    return '\n'.join(lines)
