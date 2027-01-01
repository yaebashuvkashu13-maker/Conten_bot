"""Public spot L2 + taker volume. No account credentials or order endpoints."""
import asyncio
import datetime as dt
import json
import logging
import math
import time
import zlib
from collections import deque
from decimal import Decimal

URLS = {
    "Binance": "wss://stream.binance.com:443/stream?streams=btcusdt@depth10/btcusdt@aggTrade",
    "Kraken": "wss://ws.kraken.com/v2",
}
WINDOW = 30
MAX_AGE = 4
DEPTH = 10


def epoch(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def check_time(now, ts):
    if not -1 <= now - ts <= MAX_AGE:
        raise ValueError("late market update")


def checksum(sides):
    # Kraken v2 uses exact decimal strings, asks ascending then bids descending.
    digits = "".join(format(x, "f").replace(".", "").lstrip("0")
                     for side in reversed(sides) for row in side for x in row)
    return zlib.crc32(digits.encode("ascii"))


class Market:
    def __init__(self):
        self.reset()

    def reset(self):
        self.ready = None
        self.book_time = self.book_id = self.trade_id = None
        self.levels = None
        self.tape = deque()

    def trade(self, now, ts, key, buy, qty, contiguous=False):
        if self.trade_id is not None and key <= self.trade_id:
            return
        check_time(now, ts)
        if not (qty > 0 and math.isfinite(qty) and type(buy) is bool):
            raise ValueError("invalid trade")
        if contiguous and self.trade_id is not None and key != self.trade_id + 1:
            self.tape.clear()
            self.ready = now
        self.trade_id = key
        self.tape.append((now, buy, qty))

    def book(self, now, sides):
        bids, asks = sides
        for sign, levels in zip((-1, 1), sides):
            if len(levels) != DEPTH or any(
                not (p > 0 and q > 0 and math.isfinite(p) and math.isfinite(q))
                or (i and sign*(p-levels[i-1][0]) <= 0)
                for i, (p, q) in enumerate(levels)
            ):
                raise ValueError("invalid depth")
        if bids[0][0] >= asks[0][0]:
            raise ValueError("crossed")
        self.levels = sides
        self.book_time = now

    def binance(self, msg, now):
        data = msg["data"]
        if msg["stream"] == "btcusdt@depth10":
            seq = int(data["lastUpdateId"])
            if self.book_id is None or seq > self.book_id:
                self.book(now, [[(float(p), float(q)) for p, q in data[k]]
                                for k in ("bids", "asks")])
                self.book_id = seq
        elif msg["stream"] == "btcusdt@aggTrade" and data["s"] == "BTCUSDT":
            if type(data["m"]) is not bool:
                raise ValueError("missing maker side")
            # A maker buyer means the aggressor sold.
            self.trade(now, data["T"]/1000, int(data["a"]), not data["m"],
                       float(data["q"]), contiguous=True)

    def kraken(self, msg, now):
        channel = msg.get("channel")
        if msg.get("success") is False:
            raise ValueError("subscription")
        if msg.get("method") == "subscribe" and msg["result"]["channel"] == "trade":
            self.ready = now
        if channel == "status" and msg["data"][0]["system"] != "online":
            raise ValueError("exchange offline")
        if channel not in ("book", "trade"):
            return
        for row in msg["data"]:
            if row["symbol"] != "BTC/USD":
                continue
            if channel == "trade":
                if msg["type"] == "update" and row["side"] in ("buy", "sell"):
                    self.trade(now, epoch(row["timestamp"]), int(row["trade_id"]),
                               row["side"] == "buy", float(row["qty"]))
                continue
            snapshot = msg["type"] == "snapshot"
            if not snapshot:
                check_time(now, epoch(row["timestamp"]))
                if not self.levels:
                    raise ValueError("missing snapshot")
            sides = []
            for i, key in enumerate(("bids", "asks")):
                levels = {} if snapshot else dict(self.levels[i])
                for item in row[key]:
                    price, size = item["price"], item["qty"]
                    if size == 0:
                        levels.pop(price, None)
                    else:
                        levels[price] = size
                sides.append(sorted(levels.items(), reverse=i == 0)[:DEPTH])
            if checksum(sides) != row["checksum"]:
                raise ValueError("kraken checksum")
            self.book(now, sides)

    def sample(self, now):
        while self.tape and self.tape[0][0] <= now - WINDOW:
            self.tape.popleft()
        if (self.ready is None or now-self.ready < WINDOW or not self.levels
                or not 0 <= now-self.book_time <= MAX_AGE):
            return
        bids, asks = self.levels
        buy = sum(q for _, b, q in self.tape if b)
        sell = sum(q for _, b, q in self.tape if not b)
        # Nested window over the same receipt-time tape, not a difference of rolling sums.
        fast = [0., 0., 0]
        for stamp, is_buy, size in reversed(self.tape):
            if stamp <= now - 5:
                break
            fast[0 if is_buy else 1] += size
            fast[2] += 1
        sizes = [sum(float(q) for _, q in side) for side in self.levels]
        walls = [list(map(float, max(side, key=lambda x: x[1]))) for side in self.levels]
        return dict(book_t=self.book_time, mid=float(bids[0][0]+asks[0][0])/2,
                    depth=sizes, walls=walls, buy=buy, sell=sell, count=len(self.tape), fast=fast)


async def stream(venue, market):
    import websockets

    pause = 2
    while True:
        try:
            async with websockets.connect(URLS[venue], max_queue=32, close_timeout=2,
                                          open_timeout=10, ping_interval=15, ping_timeout=10) as ws:
                if venue == "Kraken":
                    for channel, opts in (("book", {"depth": DEPTH}), ("trade", {"snapshot": False})):
                        await ws.send(json.dumps(dict(method="subscribe", params=dict(
                            channel=channel, symbol=["BTC/USD"], **opts))))
                else:
                    market.ready = time.time()
                started = time.monotonic()
                while True:
                    data = await asyncio.wait_for(ws.recv(), 8)
                    now = time.time()
                    if venue == "Kraken":
                        market.kraken(json.loads(data, parse_float=Decimal), now)
                    else:
                        market.binance(json.loads(data), now)
                    if time.monotonic()-started > WINDOW:
                        pause = 2
        except Exception as exc:
            market.reset()
            logging.warning("%s public stream reset %s %s", venue, type(exc).__name__,
                            str(exc)[:60] if isinstance(exc, ValueError) else "")
            await asyncio.sleep(pause)
            pause = min(60, pause*2)
