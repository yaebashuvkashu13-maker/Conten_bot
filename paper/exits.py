"""Matched paper exits. Same original fills and constant 10,000 RUB notional."""

import time

LABELS = ("0,10% · 30/180 с", "0,10%", "0,07%", "0,05%", "Трейлинг")
TRAIL = 5
SLIP = 0.00005


def replay(path, start, entry, side, short):
    # Evaluate net returns at the bid/ask. Execute at the quote AFTER the trigger.
    deadlines = (short, 600, 600, 600, 600)
    targets = (10, 10, 7, 5, None)
    values = [None] * 5
    pending = set()
    peak = 0
    prev = start
    for t, bid, ask in path:
        if t - prev > 12 or t <= prev or not 0 < bid < ask:
            return
        prev = t
        px = bid * (1 - SLIP) if side == 1 else ask * (1 + SLIP)
        net = side * (px / entry - 1) * 10000
        for i in pending:
            values[i] = net
        pending.clear()
        if None not in values:
            return values
        peak = max(peak, net)
        for i, target in enumerate(targets):
            if values[i] is not None:
                continue
            stop = peak - TRAIL if target is None and peak >= 10 else -10
            if (
                net <= stop
                or t - start >= deadlines[i]
                or (target is not None and net >= target)
            ):
                pending.add(i)


def advance(db, state, short_names):
    latest = db.execute("SELECT max(t) FROM quotes").fetchone()[0]
    if latest is None:
        return
    s = state.setdefault(
        "matched_v1", dict(cursor=0, until={}, n=0, miss=0, wins=[0] * 5, pnl=[0.0] * 5)
    )
    rows = db.execute(
        """SELECT name,start,entry,side FROM trades
        WHERE start>? AND start<=? ORDER BY start,name""",
        (s["cursor"], latest - 625),
    )
    for name, start, entry, side in rows:
        s["cursor"] = start
        if start <= s["until"].get(name, 0):
            continue
        path = db.execute(
            "SELECT t,bid,ask FROM quotes WHERE t>? AND t<=? ORDER BY t",
            (start, start + 625),
        )
        result = replay(path, start, entry, side, 30 if name in short_names else 180)
        if result is None:
            s["miss"] += 1
            continue
        s["until"][name] = start + 625
        s["n"] += 1
        for i, value in enumerate(result):
            s["wins"][i] += int(value > 0)
            s["pnl"][i] += value
    s["asof"] = latest


def report(state):
    s = state.get("matched_v1")
    if not s or not s["n"]:
        return "Сравнение выходов · ждём полные данные"
    lines = [
        f"Выходы до 10 мин · {s['n']} одинаковых входов",
        "За весь тест · по 10 000 ₽ на вход · вне депозита",
    ]
    for i, label in enumerate(LABELS):
        lines.append(
            f"{label} · {100*s['wins'][i]/s['n']:.1f}% побед · {s['pnl'][i]:+.2f} ₽"
        )
    if time.time() - s["asof"] > 300:
        lines.append("Сравнение устарело")
    return "\n".join(lines)
