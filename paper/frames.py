"""Minute-boundary experiments on read-only paper quotes."""
import json
from exits import SLIP

WINDOWS=(1,3,5,15)
RULES=('Тренд','Против','Лимит','Стакан','Направленный рынок','Боковик')


def fill(path, side, limit=None):
    entry=None
    pending=False
    for t,b,a in path:
        if entry is None:
            if limit is None:
                entry=a*(1+SLIP) if side>0 else b*(1-SLIP)
            elif t>10:
                return
            elif (a<limit if side>0 else b>limit):
                entry=limit
            else:
                continue
            start=t
            continue
        ret=side*((b*(1-SLIP) if side>0 else a*(1+SLIP))/entry-1)
        if pending:
            return ret*10000
        pending=abs(ret)>=.001 or t-start>=30


def evaluate(db,t,g):
    # Compute features strictly from snapshots received before the minute.
    prices=[]
    for i in range(16):
        ts=t-i*60
        row=db.execute("select bid,ask from quotes where t<=? and t>=? order by t desc limit 1",(ts,ts-8)).fetchone()
        if not row:
            return False
        prices.append(sum(row)/2)
    b,a,depth=db.execute('select bid,ask,depth from quotes where t<=? order by t desc limit 1',(t,)).fetchone()
    path=[(stamp-t,x,y) for stamp,x,y in db.execute('select t,bid,ask from quotes where t>? and t<=? order by t',(t,t+59))]
    if not path or path[-1][0]<50 or any(not 0<x<y or z-p>8 for p,(z,x,y) in zip([0]+[v[0] for v in path],path)):
        return False
    buy,sell=[sum(q for _,q in levels[:3]) for levels in json.loads(depth)]
    imbalance=(buy-sell)/max(1,buy+sell)
    distance=sum(abs(x-y) for x,y in zip(prices,prices[1:]))
    trend=abs(prices[0]-prices[-1])>=.4*distance and distance>0
    market={d:fill(path,d) for d in (-1,1)}
    if None in market.values():return False
    g['minutes']+=1
    for w in WINDOWS:
        change=prices[0]/prices[w]-1
        if abs(change)<.0005:continue
        side=1 if change>0 else -1
        val=market[side]
        limit=fill(path,side,b if side>0 else a)
        for k,r in enumerate((val,market[-side],limit,val if side*imbalance>=.2 else None,
                              val if trend else None,val if not trend else None)):
            if r is None:continue
            item=g['rows'][str(w)][k]
            item[0]+=1
            item[1]+=int(r>0)
            item[2]+=r
    return True


def fresh():
    return dict(minutes=0,miss=0,rows={str(w):[[0,0,0.] for _ in RULES] for w in WINDOWS})


def advance(db,state):
    last=db.execute('select max(t) from quotes').fetchone()[0]
    if not last:return
    if 'frames1' not in state:
        first=db.execute('select min(t) from quotes').fetchone()[0]
        state['frames1']=dict(cut=last,next=(int(max(first+900,last-7*86400))//60+1)*60,
                              past=fresh(),new=fresh())
    s=state['frames1']
    for _ in range(1500):
        t=s['next']
        if t+60>last:break
        g=s['new' if t>s['cut'] else 'past']
        if not evaluate(db,t,g):g['miss']+=1
        s['next']+=60


def report(path):
    s=json.loads(path.read_text()).get('frames1')
    if not s:return 'Таймфреймы · сбор данных'
    lines=['Симуляция · 10 000 ₽ на вход · победы/сделки · итог в ₽',
           'Сигнал от 0,05% каждую минуту. Цель и стоп 0,1%, выход через 30 с.']
    for label,key in [('После запуска','new'),('История','past')]:
        g=s[key]
        lines.append(f"\n{label} · минут {g['minutes']} · исключено {g['miss']}")
        if not g['minutes']:continue
        for w in WINDOWS:
            lines.append(f'\n{w} мин')
            for title,(n,wins,pnl) in zip(RULES,g['rows'][str(w)]):
                lines.append(f'{title} {wins}/{n} · {pnl:+.2f}' if n else title+' —')
    lines.append('Лимит · только проход цены за заявку за 10 с. Стакан и режимы — подвыборки тренда. Итоги не суммировать.')
    return '\n'.join(lines)
