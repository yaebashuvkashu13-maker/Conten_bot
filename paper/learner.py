"""Chronological online regression. Times are local receipt times, not exchange times."""

import json

ML = "Обучение 30с"
LEAD = "Следование за биржами"
WARM = 120


def features(db, t, bid, ask, depth):
    old = db.execute(
        "select (bid+ask)/2 from quotes where t between ? and ? order by t desc limit 1",
        (t - 36, t - 30),
    ).fetchone()
    if not old:
        return None
    mid = (bid + ask) / 2
    move = mid / old[0] - 1
    volumes = [sum(v for _, v in side[:3]) for side in depth]
    imbalance = (volumes[0] - volumes[1]) / sum(volumes)
    changes = []
    for venue in ("Binance", "Kraken"):
        pair = [
            db.execute(
                "select t,mid from refs where venue=? and t between ? and ? order by t desc limit 1",
                (venue, lo, hi),
            ).fetchone()
            for lo, hi in [(t - 7, t), (t - 36, t - 30)]
        ]
        if (
            not all(pair)
            or pair[0][0] - pair[-1][0] < 27
            or min(p for _, p in pair) <= 0
        ):
            changes = []
            break
        changes.append(pair[0][1] / pair[-1][1] - 1)
    lead = 0
    gap = 0
    if changes:
        gap = sum(changes) / 2 - move
        for sign in (-1, 1):
            if (
                min(sign * r for r in changes) >= 0.00025
                and sign * gap > (ask - bid) / mid + 0.0001
            ):
                lead = sign
    clip = lambda x: max(-3, min(3, x * 1000))
    return [
        1,
        clip(move),
        imbalance,
        clip((ask - bid) / mid),
        clip(gap),
        int(bool(changes)),
    ], lead


def update(db, t, bid, ask, depth, slip, replay=False):
    s = json.loads(db.execute("select data from learning where id=1").fetchone()[0])
    last = s.get("last", 0)
    if t <= last:
        return {}
    s["last"] = t
    w = s["weights"]
    mid = (bid + ask) / 2
    if "sample" in s:
        start, x, pred, entry = s["sample"]
        if entry is None and t - start <= 8:
            s["sample"][3] = [t, mid]
        elif not entry or t - entry[0] > 36:
            del s["sample"]
        elif t - entry[0] >= 30:
            y = (mid / entry[1] - 1) * 1000
            error = max(-3, min(3, y - pred))
            rate = 0.08 / (1 + sum(a * a for a in x))
            s["weights"] = w = [a + rate * error * b for a, b in zip(w, x)]
            if s["n"] >= WARM:
                s["abs"] += abs(y - pred)
                s["base"] += abs(y)
            s["n"] += 1
            del s["sample"]
    signals = {}
    f = None if replay and "sample" in s else features(db, t, bid, ask, depth)
    if f:
        x, lead = f
        if lead and not replay and t - s.get("lead", 0) >= 30:
            signals[LEAD] = lead
            s["lead"] = t
            s["signals"] = s.get("signals", 0) + 1
        if "sample" not in s:
            pred = sum(a * b for a, b in zip(w, x))
            s["sample"] = [t, x, pred, None]
            if s["n"] >= WARM and abs(pred) / 1000 > (ask - bid) / mid + 2 * slip:
                signals[ML] = 1 if pred > 0 else -1
    db.execute("update learning set data=? where id=1", (json.dumps(s),))
    return signals


def bootstrap(db, slip):
    db.execute("create table if not exists learning(id integer primary key,data text)")
    db.execute(
        "insert or ignore into learning values(1,?)",
        (json.dumps(dict(weights=[0] * 6, n=0, abs=0, base=0)),),
    )
    last = json.loads(db.execute("select data from learning").fetchone()[0]).get(
        "last", 0
    )
    # Replay only observed quotes. Never book historical fills.
    for t, b, a, d in db.execute(
        "select t,bid,ask,depth from quotes where t>max(?,(select max(t) from quotes)-86400) order by t",
        (last,),
    ):
        update(db, t, b, a, json.loads(d), slip, True)


def status(db):
    s = json.loads(db.execute("select data from learning").fetchone()[0])
    n = s["n"]
    text = f"Обучение · {n} примеров, прогрев {min(n,WARM)}/{WARM}"
    if n > WARM:
        text += f" · ошибка прогноза {s['abs']*10/(n-WARM):.2f} б.п., у прогноза без движения {s['base']*10/(n-WARM):.2f} б.п."
    return text
