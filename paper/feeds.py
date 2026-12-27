import asyncio, json, logging, math, threading, time
from collections import deque

URL = {
    "Binance": "wss://stream.binance.com:443/ws/btcusdt@bookTicker",
    "Kraken": "wss://ws.kraken.com/v2",
}
cache = {v: deque(maxlen=1) for v in URL}


def parse(v, d):
    if v == "Binance":
        if d.get("s") != "BTCUSDT":
            return
        b, a = float(d["b"]), float(d["a"])
    else:
        if d.get("success") is False:
            raise ValueError("subscription")
        if d.get("channel") != "ticker":
            return
        q = d["data"][0]
        if q["symbol"] != "BTC/USD":
            return
        b, a = q["bid"], q["ask"]
    if 0 < b < a and math.isfinite(a):
        return (a + b) / 2


async def stream(v):
    import websockets

    delay = 2
    while True:
        try:
            async with websockets.connect(URL[v], close_timeout=2, max_queue=4) as ws:
                if v == "Kraken":
                    await ws.send(
                        json.dumps(
                            dict(
                                method="subscribe",
                                params=dict(
                                    channel="ticker",
                                    symbol=["BTC/USD"],
                                    event_trigger="bbo",
                                ),
                            )
                        )
                    )
                deadline = time.monotonic() + 25
                while True:
                    msg = await asyncio.wait_for(ws.recv(), deadline - time.monotonic())
                    price = parse(v, json.loads(msg))
                    if price:
                        cache[v].append((time.time(), price, "ws"))
                        deadline = time.monotonic() + 25
                        delay = 2
        except Exception as e:
            logging.warning("%s websocket %s", v, type(e).__name__)
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)


def fallback(v, external):
    while True:
        time.sleep(5)
        if cache[v] and time.time() - cache[v][-1][0] < 6:
            continue
        try:
            p = external(v)
            if (
                p > 0
                and math.isfinite(p)
                and (not cache[v] or time.time() - cache[v][-1][0] >= 6)
            ):
                cache[v].append((time.time(), p, "rest"))
            time.sleep(10)
        except Exception as e:
            logging.warning("%s fallback %s", v, type(e).__name__)
            time.sleep(55)


def start(external):
    for v in URL:
        threading.Thread(target=asyncio.run, args=(stream(v),), daemon=True).start()
        threading.Thread(target=fallback, args=(v, external), daemon=True).start()


def record(db, t, mid):
    for v, q in cache.items():
        if not q:
            continue
        ts, p, source = q[-1]
        if not 0 <= t - ts <= 6:
            continue
        db.execute(
            "insert into feed_status values(?,?,?,?) on conflict(venue) do update set received=excluded.received,source=excluded.source,age=excluded.age where excluded.received>received",
            (v, ts, source, t - ts),
        )
        if db.execute("select changes()").fetchone()[0]:
            db.execute("insert into refs values(?,?,?,?)", (ts, v, p, mid))
