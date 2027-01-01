"""Public market-data consumer and independent two-sided quote simulations."""
import asyncio
import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import flow_eval
import neo_market as api
import paper
import venue_status

REPORT = Path("/var/lib/arvi-tape/report.json")
FLOW = "file:/var/lib/arvi-flow/flow.db?mode=ro"
LABELS = ("Один шаг", "На 0,5 $", "К середине", "С учётом давления")
HORIZONS = (1,3,5,10,30)


def proposals(b,a,tick,pressure):
    if b<=0 or b>=a or min(tick,a-b)<=0 or b%tick or a%tick:
        return {}
    half=((a-b)//tick-1)//2
    out={}
    for i,offset in enumerate((tick,500000000,half*tick)):
        if offset>=tick and offset%tick==0 and b+offset<a-offset:
            out[i]=(b+offset,a-offset)
    if 0 in out and pressure is not None:
        shift=min(half,5)*tick
        out[3]=(b+(shift if pressure>0 else tick),a-(shift if pressure<0 else tick))
    return out


def pressure_at(db,t):
    pair=flow_eval.frame(db,t)
    if not pair:
        return None
    for side in (1,-1):
        if all(flow_eval.directional(v,side)[0]>=.60 for v in pair):
            return side
    return 0


class Round:
    def __init__(self,now,prices):
        self.open=now
        self.prices=prices
        self.fills={}
        self.exit=None
        self.marks={}

    def trade(self,received,stamp,side,price):
        # Opposing aggressor trades at or through the hypothetical order.
        if not self.open+.25 <= stamp <= received <= self.open+10:
            return
        for i,(buy,sell) in self.prices.items():
            limit=buy if side==1 else sell
            if side*(price-limit)<=0:
                self.fills.setdefault((i,side),(received,limit))

    def observe(self,t,b,a):
        if self.exit is None and 10.25<=t-self.open<=12:
            self.exit=(b,a)
        for key,(when,p) in self.fills.items():
            for h in HORIZONS:
                if h<=t-when<=h+1:
                    self.marks.setdefault((key,h),key[1]*((a+b)/2-p)/p*10000)

    def settle(self,state):
        if self.exit is None:
            state["bad"]+=1
            return
        for i,(bid,ask) in self.prices.items():
            g=state["arms"][i]
            g["n"]+=1
            buy=(i,1) in self.fills
            sell=(i,-1) in self.fills
            if not (buy or sell):
                continue
            g["hit"]+=1
            g["both"]+=int(buy and sell)
            # If one side filled, close by crossing the opposing book.
            entry=bid if buy else self.exit[1]
            close=ask if sell else self.exit[0]
            r=(close-entry)/(bid if buy else ask)*10000
            g["net"]+=r
            g["wins"]+=int(r>0)
        for ((i,_),h),v in self.marks.items():
            g=state["arms"][i]["marks"][str(h)]
            g[0]+=1
            g[1]+=v


def fresh():
    return dict(books=0,trades=0,changes=0,bad=0,connected=False,
                arms=[dict(n=0,hit=0,both=0,wins=0,net=0.,
                           marks={str(h):[0,0.] for h in HORIZONS}) for _ in LABELS])


def permitted(t):
    try:
        v=json.loads(venue_status.FILE.read_text())
        return (0<=t-v["t"]<=240 and v["api"] is True and v["limit"] is True
                and v["state"] not in ("SESSION_CLOSE","NOT_AVAILABLE_FOR_TRADING","BREAK_IN_TRADING"))
    except (OSError,ValueError,TypeError,KeyError):
        return False


class Collector:
    def __init__(self,db,flow,uid,tick,state):
        self.db,self.flow,self.uid,self.tick,self.s=db,flow,uid,tick,state
        self.last=self.round=None
        self.previous={}
        self.s.update(connected=False,tick=tick)

    def drop(self):
        if self.round:
            self.s["bad"]+=1
        self.round=None
        self.last=None

    def event(self,msg,t):
        self.s.update(connected=True,seen=t)
        q=msg.get("orderbook") or msg.get("orderBook")
        d=q or msg.get("trade")
        if not d or d.get("instrumentUid")!=self.uid:
            return
        stamp=paper.epoch(d["time"])
        kind="book" if q else "trade"
        if not -.5<=t-stamp<=2 or stamp<self.previous.get(kind,0):
            self.drop()
            return
        self.previous[kind]=stamp
        if q:
            if not q.get("isConsistent") or not q.get("bids") or not q.get("asks"):
                self.drop()
                return
            b,a=[api.nanos(q[k][0]["price"]) for k in ("bids","asks")]
            if b>=a or b%self.tick or a%self.tick:
                self.drop()
                return
            if self.last and t-self.last[0]>2:
                self.drop()
            self.s["books"]+=1
            self.s["changes"]+=int(bool(self.last and self.last[1:]!=(b,a)))
            self.last=(t,b,a)
            self.s["book_at"]=t
            if self.round:
                self.round.observe(t,b,a)
                if t-self.round.open>=41:
                    self.round.settle(self.s)
                    self.round=None
            if not self.round and a-b>=3*self.tick and permitted(t):
                self.round=Round(t,proposals(b,a,self.tick,pressure_at(self.flow,t)))
            return
        side={"TRADE_DIRECTION_SELL":1,"TRADE_DIRECTION_BUY":-1}.get(d.get("direction"))
        qty=int(d.get("quantity",0))
        if not side or qty<1:
            return
        price=api.nanos(d["price"])
        self.s["trades"]+=1
        self.s["trade_at"]=t
        self.db.execute("INSERT INTO tape VALUES(?,?,?,?,?,?)",
                        (t,stamp,-side,price,qty,d.get("tradeSource","unknown")))
        if self.round and self.last and t-self.last[0]<=2:
            self.round.trade(t,stamp,side,price)


def save(db,s):
    db.commit()
    s["updated"]=time.time()
    path=REPORT.with_suffix(".tmp")
    path.write_text(json.dumps(s,allow_nan=False))
    path.replace(REPORT)


async def run(db,flow,token):
    db.executescript("""PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS tape(t REAL,stamp REAL,direction INTEGER,price INTEGER,qty INTEGER,source TEXT);
        CREATE INDEX IF NOT EXISTS tape_time ON tape(t);""")
    s=json.loads(REPORT.read_text()) if REPORT.exists() else fresh()
    cleanup=0
    delay=5
    while True:
        task=c=None
        try:
            s["connected"]=False
            save(db,s)
            meta={}
            venue_status.collect(paper,token,meta)
            uid=meta["uid"]
            tick=api.increment(paper,token,uid)
            c=Collector(db,flow,uid,tick,s)
            task=asyncio.create_task(api.connect_feed(paper,token,uid,c.event))
            while True:
                if time.time()>cleanup:
                    db.execute("DELETE FROM tape WHERE t<?",(time.time()-21600,))
                    db.execute("DELETE FROM tape WHERE rowid<=(SELECT max(rowid)-500000 FROM tape)")
                    cleanup=time.time()+300
                if shutil.disk_usage(".").free<4_250_000_000:
                    raise OSError("disk")
                save(db,s)
                await asyncio.wait([task],timeout=3)
                if task.done():
                    task.result()
                    raise ConnectionError()
                if s["connected"]:
                    delay=5
        except Exception as exc:
            if c:
                c.drop()
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
            logging.warning("Market data retry %s",type(exc).__name__)
            s["connected"]=False
            save(db,s)
            await asyncio.sleep(delay)
            delay=min(180,delay*2)


def report(path=REPORT):
    try:
        s=json.loads(path.read_text())
    except (OSError,ValueError):
        return "Лента · жду подключения"
    t=time.time()
    live=s["connected"] and t-s["updated"]<15 and t-s.get("seen",0)<160
    lines=["Neo Bitcoin · "+("обе подписки активны" if live else "нет подтверждения потока"),
           "Шаг "+api.display(s["tick"])+" $" if s.get("tick") else "Шаг пока неизвестен",
           f"Стаканов {s['books']} · изменений лучших цен {s['changes']} · сделок {s['trades']}"]
    for k,label in (("book_at","Стакан"),("trade_at","Сделка")):
        if k in s:
            lines.append(f"{label} · {int(t-s[k])} с назад")
    lines.append(f"Прервано окон {s['bad']} · расчёт на 10 000 ₽")
    for title,g in zip(LABELS,s["arms"]):
        n=g["hit"]
        lines.append(f"\n{title} · входов {n}/{g['n']} · обе стороны {g['both']}")
        if n:
            lines.append(f"Плюсов {g['wins']/n:.1%} · {g['net']:+.2f} ₽ · {g['net']/g['n']:+.3f} ₽/окно")
            for h in HORIZONS:
                count,total=g["marks"][str(h)]
                if count:
                    lines.append(f"{h} с · {total/count:+.2f} б.п. · {count} замеров")
    lines.append("\nМодель по встречным сделкам за 10 с. Один контракт. Остаток закрывается по стакану. "
                 "Очередь и фактическое исполнение неизвестны. Замеры показывают изменение до середины спреда после входа.")
    return "\n".join(lines)


if __name__=="__main__":
    with closing(sqlite3.connect("tape.db")) as db,closing(sqlite3.connect(FLOW,uri=True)) as flow:
        asyncio.run(run(db,flow,(Path(os.environ["CREDENTIALS_DIRECTORY"])/"token").read_text().strip()))
