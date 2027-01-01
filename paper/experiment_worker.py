"""Small offline consumer. Only experiments.db is writable."""
import logging
import shutil
import sqlite3
import time
from contextlib import closing

import experiments
from flow_eval import PAPER
from flow_report import URI as FLOW


def run():
    with closing(sqlite3.connect("experiments.db")) as db, closing(
        sqlite3.connect(PAPER, uri=True,timeout=1)
    ) as paper, closing(sqlite3.connect(FLOW,uri=True,timeout=1)) as flow:
        for reader in (paper,flow):
            reader.execute("PRAGMA query_only=ON")
        experiments.init(db,time.time())
        while True:
            if shutil.disk_usage(".").free < 4_250_000_000:
                logging.warning("Low disk space, pausing comparisons")
                time.sleep(60)
                continue
            try:
                more = experiments.advance(db,paper,flow,time.time())
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                more = False
            time.sleep(.15 if more else 12)


if __name__ == "__main__":
    run()
