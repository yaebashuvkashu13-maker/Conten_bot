"""Record synchronized pressure independently of the trading and reporting loops."""
import asyncio
import json
import logging
import shutil
import sqlite3
import time
from contextlib import closing

import flow_eval
import pressure


async def run(db, paper):
    markets = {v: pressure.Market() for v in pressure.URLS}
    tasks = [asyncio.create_task(pressure.stream(v, m)) for v, m in markets.items()]
    cleanup = 0
    while True:
        now = time.time()
        if now >= cleanup:
            with db:
                db.execute("DELETE FROM samples WHERE t<?", (now-86400,))
            cleanup = now + 900
        if shutil.disk_usage(".").free < 4_250_000_000:
            logging.warning("Low disk space, pausing pressure collection")
            await asyncio.sleep(60)
            continue
        for task in tasks:
            if task.done():
                task.result()
                raise RuntimeError("market stream stopped")
        pair = [m.sample(now) for m in markets.values()]
        with db:
            if all(pair):
                db.execute("INSERT INTO samples VALUES(?,?)",
                           (now, json.dumps(pair, separators=(",", ":"), allow_nan=False)))
        try:
            flow_eval.advance(db, paper)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            logging.warning("Busy, retrying at next sample")
        await asyncio.sleep(max(.1, now+1-time.time()))


if __name__ == "__main__":
    with closing(sqlite3.connect("flow.db")) as db, closing(
        sqlite3.connect(flow_eval.PAPER, uri=True, timeout=.25)
    ) as paper:
        paper.execute("PRAGMA query_only=ON")
        flow_eval.init(db, time.time())
        asyncio.run(run(db, paper))
