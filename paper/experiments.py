"""Independent, matched paper experiments. All timestamps are local receipt times."""
import json
import math

import book_study
import fills
import flow_eval
import learner
from paper import MODELS

STABLE, ABSORB, LATE, REPEAT, TARGET = range(5)
SHORT = (learner.LEAD, learner.ML)
BAD_DEPTH = (ValueError, KeyError, TypeError, IndexError, OverflowError)


def init(db, now):
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS progress(
            id INTEGER PRIMARY KEY,cut REAL,cursor INTEGER,state TEXT,heartbeat REAL,pending INTEGER);
        CREATE TABLE IF NOT EXISTS signals(
            id INTEGER PRIMARY KEY, name TEXT, signal REAL, side INTEGER, valid INTEGER);
        CREATE INDEX IF NOT EXISTS signal_times ON signals(signal);
        CREATE TABLE IF NOT EXISTS comparisons(
            id INTEGER,rule INTEGER,ctrl REAL,trial REAL,raw_ctrl REAL,raw_trial REAL,
            original REAL,details TEXT,PRIMARY KEY(id,rule)) WITHOUT ROWID;
    """)
    book_study.init(db,now)
    db.execute("INSERT OR IGNORE INTO progress VALUES(1,?,0,'{}',?,1)", (now, now))
    db.commit()


def recent_books(flow, t, side):
    # Span at least four seconds through the last received observation. Stale
    # windows are missing data, not trades supposedly saved by the filter.
    rows = flow.execute("SELECT t,data FROM samples WHERE t BETWEEN ? AND ? ORDER BY t",
                        (t-6.75, t)).fetchall()
    if not rows or t-rows[-1][0] > 1.5:
        return None, None
    stamps = [r[0] for r in rows]
    end = stamps[-1]
    near = min(range(len(rows)), key=lambda i: abs(stamps[i] - (end-5)))
    if abs(stamps[near]-(end-5)) > .65:
        return None, None
    window = rows[near:]
    if any(b[0]-a[0] > 1.6 for a, b in zip(window, window[1:])):
        return None, None
    pairs = [json.loads(raw) for _, raw in window]
    for (ts, _), pair in zip(window, pairs):
        if len(pair) != 2 or any(not 0 <= ts-v["book_t"] <= 4 for v in pair):
            return None, None
    if any(t-v["book_t"] > 4 for v in pairs[-1]):
        return None, None
    # Use the shortest suffix which still spans four seconds.
    first = max(i for i, (ts, _) in enumerate(window) if end-ts >= 4)
    books = pairs[first:]
    stable = None
    if all(len({v["book_t"] for v in venue}) >= 3 for venue in zip(*books)):
        stable = all(flow_eval.directional(v, side)[0] >= .60 for pair in books for v in pair)
    if not all("fast" in v for v in pairs[-1]):
        return stable, None

    def stalled(old, new):
        buy, sell, n = new["fast"]
        total = buy+sell
        # The burst must be meaningful relative to the preceding 30-second tape.
        return (n >= 2 and total > 0 and total >= .20*(new["buy"]+new["sell"])
                and (buy if side == 1 else sell)/total >= .65
                and side*(new["mid"]/old["mid"]-1) <= .00005)

    # Possible absorption. Do not trade the opposite direction on this evidence.
    return stable, not all(stalled(a, b) for a, b in zip(pairs[0], pairs[-1]))


def q_at(paper, t):
    return paper.execute("""SELECT t,bid,ask FROM quotes WHERE t BETWEEN ? AND ?
                            ORDER BY t DESC LIMIT 1""", (t-6,t)).fetchone()


def externals(paper, t):
    values = {}
    for ts, venue, px in paper.execute(
            "SELECT t,venue,mid FROM refs WHERE t BETWEEN ? AND ? ORDER BY t DESC", (t-6,t)):
        if venue in ("Binance", "Kraken") and px > 0 and math.isfinite(px):
            values.setdefault(venue, px)
    if len(values) == 2:
        return (values["Binance"], values["Kraken"])


def still_behind(paper, origin, decision, side):
    # Recheck on the original entry tick and send both arms to the NEXT tick.
    before, after = externals(paper, origin[0]), externals(paper, decision[0])
    if not (before and after):
        return None
    price = flow_eval.mid(decision)
    moves = [side*(b/a-1) for a,b in zip(before, after)]
    lag = sum(moves)/2 - side*(price/flow_eval.mid(origin)-1)
    spread = (decision[2]-decision[1])/price
    # Only veto a catch-up in aligned markets. Neutral and contrary regimes
    # remain unchanged (particularly important for the reversal strategy).
    return not (min(moves) > 0 and lag <= spread+.0001)


def fading(previous, t, side, strength, seconds):
    if not previous or previous[1] != side or t-previous[0] > seconds:
        return False
    return previous[2] is not None and previous[2] > 0 and strength < previous[2]


def target_at(paper, t, horizon, base):
    duration = max(60, horizon)
    history = paper.execute("""SELECT t,(bid+ask)/2 FROM quotes WHERE t BETWEEN ? AND ?
                              ORDER BY t""", (t-duration-6,t)).fetchall()
    if not history or history[-1][0] != t:
        return
    while len(history)>1 and history[1][0] <= t-duration:
        history.pop(0)
    if history[0][0] > t-duration or any(
            b[0]-a[0] > 12 for a,b in zip(history, history[1:])):
        return
    prices = [v for _,v in history]
    half_range = (max(prices)-min(prices))/(2*prices[-1])
    return max(.5*base, min(1.5*base, half_range))


def targets(path, side, horizon, stop, fixed, flexible):
    """Same depth model, entry, stop and clock. Trigger first, fill on next quote."""
    entry = fills.prices(path[0], side)[-1]
    pending, results = [False,False], [None,None]
    prev = path[0][0]
    for q in path[1:]:
        if not 0 < q[0]-prev <= 12:
            return
        prev = q[0]
        out = fills.prices(q,-side)[-1]
        change = side*(out/entry-1)
        for i, goal in enumerate((fixed,flexible)):
            if results[i] is not None:
                continue
            if pending[i]:
                results[i] = (q[0], flow_eval.result(path[0],q,side))
            elif change >= goal or change <= -stop or q[0]-path[0][0] >= horizon:
                pending[i] = True
        if all(results):
            return results


def evaluate(db, paper, flow, cut, state, row):
    rid, name, signal, start, end, side, reason = row
    if name not in MODELS:
        return
    history = state.setdefault(name,{})
    horizon = 30 if name in SHORT else 180
    _, goal, stop = MODELS[name]
    db.execute("INSERT INTO signals VALUES(?,?,?,?,0)", (rid,name,signal,side))
    if not (signal and start and end and side in (-1,1) and 0 < start-signal <= 8 and end>start):
        return
    origin, quote = q_at(paper, signal-30), q_at(paper,signal)
    strength = None
    if origin and quote and quote[0] == signal:
        strength = side*(flow_eval.mid(quote)/flow_eval.mid(origin)-1)
    previous = history.get("prev")
    history["prev"] = [signal, side, strength]
    if signal < cut <= end:
        return
    if reason == "gap" or not quote or quote[0] != signal:
        return
    path = paper.execute("""SELECT t,bid,ask,depth FROM quotes WHERE t BETWEEN ? AND ?
                          ORDER BY t""", (start, max(end, start+horizon+24))).fetchall()
    if not path or path[0][0] != start:
        return
    close = next((i for i,q in enumerate(path) if q[0]==end),None)
    if not close or any(path[i][0]-path[i-1][0]>12 for i in range(1,close+1)):
        return
    try:
        base = flow_eval.result(path[0],path[close],side)
    except BAD_DEPTH:
        return
    db.execute("UPDATE signals SET valid=1 WHERE id=?", (rid,))

    book_study.record(db,flow,rid,signal,side,base[1],path[:close+1])

    def store(rule, control, result, detail=None):
        raw, net = result if result is not None else (None,None)
        db.execute("INSERT INTO comparisons VALUES(?,?,?,?,?,?,?,?)",
                   (rid,rule,control[1],net,control[0],raw,base[1],detail))

    if signal >= cut:
        stable, allowed = recent_books(flow,signal,side)
        if stable is not None:
            current = flow_eval.frame(flow,signal)
            if current:
                single = all(flow_eval.directional(v, side)[0] >= .60 for v in current)
                store(STABLE,base,base if stable else None,int(single))
        if allowed is not None:
            store(ABSORB,base,base if allowed else None)

    if strength is not None:
        if not (previous and previous[1]==side and signal-previous[0]<=max(90,horizon)
                and previous[2] is None):
            blocked = fading(previous,signal,side,strength,max(90,horizon))
            store(REPEAT,base,None if blocked else base,strength)

        if close>1 and 0 < path[1][0]-start <= 8:
            keep = still_behind(paper,origin,path[0],side)
            if keep is not None:
                try:
                    delayed = flow_eval.result(path[1],path[close],side)
                    store(LATE,delayed,delayed if keep else None,path[1][0]-start)
                except BAD_DEPTH:
                    pass

    if signal <= history.get("until",0):
        return
    target = target_at(paper,signal,horizon,goal)
    if target is None:
        return
    try:
        pair = targets(path,side,horizon,stop,goal,target)
    except BAD_DEPTH:
        return
    if pair:
        (t1,control),(t2,adaptive) = pair
        if signal < cut <= max(t1,t2):
            return
        # The two arms have equal opportunity sets even when one holds longer.
        history["until"] = max(t1,t2)
        store(TARGET,control,adaptive,target)


def advance(db, paper, flow, now, batch=40):
    cut,cursor,raw = db.execute("SELECT cut,cursor,state FROM progress").fetchone()
    state = json.loads(raw)
    rows = paper.execute("""SELECT rowid,name,signal,start,end,side,reason FROM trades NOT INDEXED
                         WHERE rowid>? ORDER BY rowid LIMIT ?""",(cursor,batch)).fetchall()
    with db:
        for row in rows:
            horizon = 30 if row[1] in SHORT else 180
            if row[3] and row[3]+horizon+24 > now:
                break
            evaluate(db,paper,flow,cut,state,row)
            cursor = row[0]
        more = bool(rows and len(rows)==batch and cursor==rows[-1][0])
        db.execute("UPDATE progress SET cursor=?,state=?,heartbeat=?,pending=?",
                   (cursor,json.dumps(state),now,more))
    return more
