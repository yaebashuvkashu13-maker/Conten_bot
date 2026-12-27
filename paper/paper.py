"""BTCUSDperpA read-only market sampler and paper engine. Python 3.10+."""

import datetime as dt
import http.client
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import ssl
import time

MSK = dt.timezone(dt.timedelta(hours=3))
UTC = dt.timezone.utc
MODELS = {
    "Тренд": (1, 0.001, 0.001),
    "Импульс": (1, 0.002, 0.001),
    "Разворот": (-1, 0.0015, 0.001),
}
SLIP = 0.00005
HOST = "invest-public-api.tbank.ru"
ROOT = Path(__file__).with_name("root.crt")


def stamp(t):
    return dt.datetime.fromtimestamp(t, UTC).isoformat()


def epoch(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def price(p):
    return int(p["units"]) + int(p.get("nano", 0)) / 1e9


def request(host, path, body=None, token=None):
    if token and host != HOST:
        raise ValueError("invalid destination")
    ctx = (
        ssl.create_default_context(cafile=str(ROOT))
        if token
        else ssl.create_default_context()
    )
    c = http.client.HTTPSConnection(host, timeout=5, context=ctx)
    try:
        headers = {"User-Agent": "arvi-paper/1"}
        if token:
            headers.update(
                {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
            )
        c.request(
            "POST" if body is not None else "GET",
            path,
            json.dumps(body) if body is not None else None,
            headers,
        )
        r = c.getresponse()
        if r.status != 200:
            raise RuntimeError("HTTP " + str(r.status))
        return json.loads(r.read())
    finally:
        c.close()


def market(token, method, **body):
    service = {
        "FindInstrument": "Instruments",
        "GetOrderBook": "MarketData",
        "GetCandles": "MarketData",
    }[method]
    return request(
        HOST,
        "/rest/tinkoff.public.invest.api.contract.v1." + service + "Service/" + method,
        body,
        token,
    )


def init(db):
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS quotes(t REAL PRIMARY KEY,ts REAL UNIQUE,bid REAL,ask REAL,depth TEXT);
    CREATE TABLE IF NOT EXISTS bars(t INTEGER PRIMARY KEY,o REAL,h REAL,l REAL,c REAL,v INTEGER);
    CREATE TABLE IF NOT EXISTS refs(t REAL,venue TEXT,mid REAL,local REAL);
    CREATE INDEX IF NOT EXISTS refs_t ON refs(t);
    CREATE TABLE IF NOT EXISTS models(name TEXT PRIMARY KEY, state TEXT);
    CREATE TABLE IF NOT EXISTS trades(name TEXT,start REAL,end REAL,side INTEGER,entry REAL,exit REAL,pnl REAL,reason TEXT,signal REAL,delay REAL);
    CREATE TABLE IF NOT EXISTS marks(day TEXT,name TEXT,balance REAL,equity REAL,peak REAL,dd REAL,PRIMARY KEY(day,name));
    """)
    with db:
        for name in MODELS:
            db.execute(
                "INSERT OR IGNORE INTO models VALUES(?,?)",
                (name, json.dumps(dict(cash=10000, side=0, last=0))),
            )


def signal(closes, name):
    a, b, c = closes
    x, y = b / a - 1, c / b - 1
    if name == "Разворот":
        return (
            -1 if x > 0.0015 and y < -0.0004 else 1 if x < -0.0015 and y > 0.0004 else 0
        )
    if name == "Импульс":
        return 1 if y > 0.0012 else -1 if y < -0.0012 else 0
    return 1 if min(x, y) > 0.00025 else -1 if max(x, y) < -0.00025 else 0


def step(db, t, ts, bids, asks):
    bid, ask = bids[0][0], asks[0][0]
    if not (0 < bid < ask and -1 <= t - ts <= 6):
        return False
    if db.execute("SELECT 1 FROM quotes WHERE ts>=? LIMIT 1", (ts,)).fetchone():
        return False
    db.execute(
        "INSERT INTO quotes VALUES(?,?,?,?,?)",
        (t, ts, bid, ask, json.dumps([bids, asks])),
    )
    bars = db.execute(
        "SELECT t,c FROM bars WHERE t+30<=? ORDER BY t DESC LIMIT 3", (ts,)
    ).fetchall()
    fresh = len(bars) == 3 and ts - bars[0][0] < 50 and bars[0][0] - bars[2][0] == 60
    now = dt.datetime.fromtimestamp(t, MSK)
    day = now.date().isoformat()
    cutoff = now.hour == 23 and now.minute >= 45
    for name, (_, target, stop) in MODELS.items():
        s = json.loads(
            db.execute("SELECT state FROM models WHERE name=?", (name,)).fetchone()[0]
        )
        mark = db.execute(
            "SELECT peak,dd FROM marks WHERE day=? AND name=?", (day, name)
        ).fetchone()
        peak, dd = mark or (s["cash"], 0)
        if s.get("day") != day:
            s.update(day=day, opening=s["cash"], losses=0)

        def fill(side):
            return ask * (1 + SLIP) if side == 1 else bid * (1 - SLIP)

        side = s["side"]
        pending = s.pop("pending", None)
        if side:
            px = fill(-side)
            change = side * (px / s["entry"] - 1)
            reason = (
                "gap"
                if t - s["seen"] > 12
                else (
                    "cutoff"
                    if cutoff
                    else (
                        "stop"
                        if change <= -stop
                        else (
                            "target"
                            if change >= target
                            else "timeout" if t - s["start"] >= 180 else ""
                        )
                    )
                )
            )
            if pending or reason == "gap":
                pnl = change * s["size"]
                db.execute(
                    "INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        name,
                        s["start"],
                        t,
                        side,
                        s["entry"],
                        px,
                        pnl,
                        reason if reason == "gap" else pending,
                        s["signal"],
                        s["start"] - s["signal"],
                    ),
                )
                s.update(
                    cash=s["cash"] + pnl,
                    side=0,
                    losses=s["losses"] + 1 if pnl < 0 else 0,
                )
            elif reason:
                s["pending"] = reason
        elif (
            not cutoff
            and s["cash"] > 9500
            and s["cash"] > s["opening"] - 100
            and s["losses"] < 3
            and ask / bid - 1 <= 0.0004
        ):
            if pending and 0 < t - s["signal"] <= 8:
                s.update(
                    side=pending,
                    start=t,
                    entry=fill(pending),
                    size=min(10000, s["cash"]),
                )
            elif fresh and bars[0][0] > s["last"]:
                s.update(
                    last=bars[0][0],
                    signal=t,
                    pending=signal([v for _, v in reversed(bars)], name),
                )
        s["seen"] = t
        equity = s["cash"]
        if s["side"]:
            equity += s["side"] * (fill(-s["side"]) / s["entry"] - 1) * s["size"]
        peak = max(peak, equity)
        db.execute(
            "INSERT OR REPLACE INTO marks VALUES(?,?,?,?,?,?)",
            (day, name, s["cash"], equity, peak, max(dd, peak - equity)),
        )
        db.execute("UPDATE models SET state=? WHERE name=?", (json.dumps(s), name))
    return True


def external(venue):
    if venue == "Kraken":
        data = request("api.kraken.com", "/0/public/Ticker?pair=XBTUSD")
        q = next(iter(data["result"].values()))
        return (float(q["a"][0]) + float(q["b"][0])) / 2
    q = request("api.binance.com", "/api/v3/ticker/bookTicker?symbol=BTCUSDT")
    return (float(q["askPrice"]) + float(q["bidPrice"])) / 2


def candles(db, token, uid, t):
    result = market(
        token,
        "GetCandles",
        instrumentId=uid,
        interval="CANDLE_INTERVAL_30_SEC",
        **{"from": stamp(t - 1800), "to": stamp(t)},
    )
    with db:
        for b in result.get("candles", []):
            if b.get("isComplete"):
                db.execute(
                    "INSERT OR REPLACE INTO bars VALUES(?,?,?,?,?,?)",
                    (
                        int(epoch(b["time"])),
                        *[price(b[k]) for k in ("open", "high", "low", "close")],
                        int(b["volume"]),
                    ),
                )


def run():
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "token").read_text().strip()
    matches = market(token, "FindInstrument", query="BTCUSDperpA")["instruments"]
    (uid,) = [i["uid"] for i in matches if i["ticker"].upper() == "BTCUSDPERPA"]
    db = sqlite3.connect("paper.db", timeout=10)
    init(db)
    due = cleanup = 0
    refs = {"Kraken": 0, "Binance": 0}
    errors = 0
    while True:
        t = time.time()
        if t >= cleanup:
            with db:
                for table, days in (("quotes", 14), ("refs", 30), ("bars", 90)):
                    db.execute(f"DELETE FROM {table} WHERE t<?", (t - days * 86400,))
            cleanup = t + 3600
        if shutil.disk_usage(".").free < 4_000_000_000:
            time.sleep(60)
            continue
        if t >= due:
            try:
                candles(db, token, uid, t)
                due = (int(t) // 30 + 1) * 30 + 2
            except Exception as e:
                logging.warning("candles %s", type(e).__name__)
                due = t + 30
        try:
            q = market(token, "GetOrderBook", instrumentId=uid, depth=10)

            def levels(k):
                return [
                    (price(v["price"]), int(v["quantity"]))
                    for v in q[k]
                    if int(v["quantity"]) > 0
                ]

            with db:
                step(
                    db,
                    time.time(),
                    epoch(q["orderbookTs"]),
                    levels("bids"),
                    levels("asks"),
                )
            errors = 0
        except Exception as e:
            errors += 1
            logging.warning("book %s", type(e).__name__)
            time.sleep(min(60, 2 ** min(errors, 6)))
            continue
        for venue in refs:
            if t >= refs[venue]:
                try:
                    mid = external(venue)
                    now = time.time()
                    row = db.execute(
                        "select (bid+ask)/2 from quotes where t>? order by t desc limit 1",
                        (now - 4,),
                    ).fetchone()
                    if row:
                        with db:
                            db.execute(
                                "insert into refs values(?,?,?,?)",
                                (now, venue, mid, row[0]),
                            )
                    refs[venue] = t + 15
                except Exception as e:
                    logging.warning("%s %s", venue, type(e).__name__)
                    refs[venue] = t + 120
        time.sleep(max(0.5, t + 2 - time.time()))


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        logging.error("stopped %s", type(e).__name__)
        raise SystemExit(1)
