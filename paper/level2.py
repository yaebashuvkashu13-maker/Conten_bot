"""Read-only paper-trade replay. No broker token, order client or Telegram sender."""

import json
import frames
import protect
import regimes
import afterexit
import fills
from paper import MODELS
import mirror
import guard
import exits, learner
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from statistics import stdev

SOURCE = "file:/var/lib/arvi-paper/paper.db?mode=ro"
STATE = Path("/var/lib/arvi-level2/model.json")
SLIP = 0.00005
HORIZONS = (5, 15, 30, 60, 120)
# profit, stop in basis points
EXITS = ((10, 10), (15, 10), (10, 5))
WARM, BLOCK = 100, 50


def simulate(path, side, horizon, tp, stop):
    # First quote after signal for entry, next quote after trigger for exit.
    start, bid, ask = path[0]
    entry = ask * (1 + SLIP) if side == 1 else bid * (1 - SLIP)
    pending = False
    for t, bid, ask in path[1:]:
        exit_price = bid * (1 - SLIP) if side == 1 else ask * (1 + SLIP)
        net = side * (exit_price / entry - 1) * 10000
        if pending:
            return net
        pending = t - start >= horizon or net >= tp or net <= -stop


def example(db, trade):
    name, signal, start, end, side, pnl, reason, entry, exit_price = trade
    if (
        reason == "gap"
        or not 0 < start - signal <= 8
        or not start < end <= signal + 240
    ):
        return
    row = db.execute("SELECT bid,ask,depth FROM quotes WHERE t=?", (signal,)).fetchone()
    old = db.execute(
        "SELECT (ask+bid)/2 FROM quotes WHERE t BETWEEN ? AND ? ORDER BY t DESC LIMIT 1",
        (signal - 36, signal - 30),
    ).fetchone()
    if not row or not old:
        return
    bid, ask, depth = row
    # Context uses only information available at signal time.
    move = ((bid + ask) / 2 / old[0] - 1) * side
    buy, sell = [sum(v for _, v in book[:3]) for book in json.loads(depth)]
    keys = [
        name,
        "trend:" + str(move > 0),
        "fast:" + str(abs(move) > 0.0005),
        "book:" + str((buy - sell) * side > 0),
        "wide:" + str(ask / bid - 1 > 0.00025),
        "hour:" + str(int((signal + 10800) // 21600) % 4),
    ]
    path = db.execute(
        "SELECT t,bid,ask FROM quotes WHERE t>? AND t<=? ORDER BY t",
        (signal, start + 145),
    ).fetchall()
    if not path or path[0][0] != start or path[-1][0] < start + 120:
        return
    if any(b[0] - a[0] > 12 for a, b in zip(path, path[1:])):
        return
    # Same position size as the original virtual trade, including capital drawdowns.
    change = side * (exit_price / entry - 1)
    if not change:
        return
    size = pnl / change
    if not 0 < size <= 10000.01:
        return
    results = {"original": pnl}
    for direction in (1, -1):
        for h in HORIZONS:
            for tp, stop in EXITS:
                value = simulate(path, direction * side, h, tp, stop)
                if value is None:
                    return
                results[f"{direction}:{h}:{tp}:{stop}"] = value * size / 10000
    return keys, results


def train(samples):
    # Conditional win rates and net returns. Shrink sparse subgroups to the global mean.
    model = {}
    for keys, results in samples:
        for key in ["*"] + keys:
            group = model.setdefault(key, {})
            for action, value in results.items():
                stat = group.setdefault(action, [0, 0, 0.0])
                stat[0] += 1
                stat[1] += int(value > 0)
                stat[2] += value
    return model


def choose(model, keys):
    if not model:
        return "skip", 0
    best, score, probability = "skip", 0, 0
    for action, (n, w, total) in model["*"].items():
        avg, rate = total / n, (w + 1) / (n + 2)
        estimates = []
        for key in keys:
            count, wins, pnl = model.get(key, {}).get(action, (0, 0, 0))
            estimates.append(
                ((pnl + 30 * avg) / (count + 30), (wins + 30 * rate) / (count + 30))
            )
        expected = sum(x for x, _ in estimates) / len(keys)
        if expected > score:
            best, score = action, expected
            probability = sum(y for _, y in estimates) / len(keys)
    return best, probability


def fresh():
    return dict(
        cursor=0,
        seen=0,
        skipped=0,
        examples=[],
        champion={},
        candidate={},
        version=0,
        trials=0,
        checks=[],
        last_test=0,
        shadow=0,
        control=0,
        entries=0,
        wins=0,
        blocks=0,
        evaluated=0,
        predicted=0,
    )


def improves(checks):
    differences = [new - old for new, old in checks]
    return (
        len(checks) >= BLOCK
        and sum(new for new, _ in checks) > 0
        and sum(new != 0 for new, _ in checks) >= 10
        and sum(differences) > 2 * stdev(differences) * math.sqrt(len(checks))
    )


def observe(s, t, keys, results):
    # Separate decisions by the maximum label window. Never train on a test
    # outcome until the end of its block. Exclude overlapping signals.
    if t < s["last_test"] + 240 and s["last_test"]:
        return
    s["last_test"] = t
    s["seen"] += 1
    if s["candidate"]:
        new, probability = choose(s["candidate"], keys)
        old, _ = choose(s["champion"], keys)
        value = results.get(new, 0)
        s["checks"].append((value, results.get(old, 0)))
        s["trials"] += 1
        s["shadow"] += value
        s["control"] += results["original"]
        if new != "skip":
            s["entries"] += 1
            s["predicted"] += probability
            s["wins"] += int(value > 0)
    s["examples"].append((keys, results))
    s["examples"] = s["examples"][-500:]
    if len(s["checks"]) >= BLOCK:
        s["blocks"] += 1
        if improves(s["checks"]):
            s["champion"] = s["candidate"]
            s["version"] += 1
        s["checks"] = []
        s["candidate"] = {}
    if not s["candidate"] and len(s["examples"]) >= WARM:
        s["candidate"] = train(s["examples"])


def advance(db, s):
    latest = db.execute("SELECT max(t) FROM quotes").fetchone()[0]
    if not latest:
        return
    # Wait longer than the longest regular holding period plus execution delays.
    rows = db.execute(
        """SELECT name,signal,start,end,side,pnl,reason,entry,exit FROM trades
        WHERE signal>? AND signal<=? ORDER BY signal,name""",
        (s["cursor"], latest - 300),
    )
    for trade in rows:
        t = trade[1]
        s["cursor"] = t
        if s["last_test"] and t < s["last_test"] + 240:
            continue
        item = example(db, trade)
        if item:
            observe(s, t, *item)
        else:
            s["skipped"] += 1
    s["evaluated"] = latest


def status(path=STATE):
    try:
        s = json.loads(path.read_text())
        lag = " · данные устарели" if time.time() - s["evaluated"] > 300 else ""
        line = f"Уровень 2 · симуляция{lag}\nЭпизодов {s['seen']} · прогрев {min(WARM,s['seen'])}/{WARM}"
        if s["trials"]:
            line += (
                f"\nПроверено {s['trials']} · входов {s['entries']} · прибыльных {s['wins']}"
                f"\nКандидаты {s['shadow']:+.2f} ₽ · исходные {s['control']:+.2f} ₽"
                f"\nБлоков {s['blocks']} · замен {s['version']} · вне депозита"
            )
        return line + "\n\n" + exits.report(s) + "\n\n" + guard.report(s) + "\n\n" + mirror.report(s)
    except (OSError, ValueError, KeyError, TypeError):
        return "Уровень 2 · статистика недоступна"


def run():
    s = json.loads(STATE.read_text()) if STATE.exists() else fresh()
    with closing(sqlite3.connect(SOURCE, uri=True, timeout=10)) as db:
        while True:
            with db:
                db.execute("BEGIN")
                advance(db, s)
                exits.advance(db, s, (learner.ML, learner.LEAD))
                guard.advance(db, s, learner.ML)
                mirror.advance(db, s, learner.ML)
                frames.advance(db, s)
                fills.advance(db, s, MODELS)
                afterexit.advance(db, s, MODELS, (learner.ML, learner.LEAD))
                regimes.advance(db, s, (learner.ML, learner.LEAD))
                for name in (learner.ML,learner.LEAD):
                    protect.advance(db,s,name)
            tmp = STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(s, ensure_ascii=False))
            tmp.replace(STATE)
            time.sleep(60)


if __name__ == "__main__":
    run()
