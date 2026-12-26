"""Offline evaluation of manually labelled raw VOD windows, without Telegram or DB."""

import csv
import json
import sys
import time
from collections import Counter
from pathlib import Path
import mlbb_counter as counter


def evaluate(rows):
    counts = Counter()
    for row in rows:
        mode = row["layout"]
        truth = int(row["personal"])
        tier = int(row["tier"])
        event = float(row["event"])
        path = Path(row["path"])
        if (
            mode not in counter.REGIONS
            or truth not in (0, 1)
            or tier not in range(2, 6)
        ):
            raise ValueError("Check layout, personal and tier")
        started = time.monotonic()
        result, _, _, _, reads = counter.inspect(path, event, tier, lambda: None)
        counts[mode, "windows"] += 1
        counts[mode, "banner_only_false"] += 1 - truth
        counts[mode, "frames"] += len(reads)
        counts[mode, "triples"] += sum(r.get(mode) is not None for r in reads)
        counts[mode, "positive"] += truth
        counts[mode, "accepted_true" if truth else "accepted_false"] += (
            result.state == "ready"
        )
        counts[mode, "review"] += result.state == "review"
        counts[mode, "wrong_layout"] += bool(result.layout and result.layout != mode)
        counts[mode, "seconds"] += round(time.monotonic() - started, 2)
    return {
        m: {k: n for (layout, k), n in counts.items() if layout == m}
        for m in counter.REGIONS
    }


if __name__ == "__main__":
    with open(sys.argv[1], newline="", encoding="utf-8") as file:
        print(json.dumps(evaluate(csv.DictReader(file)), indent=2))
