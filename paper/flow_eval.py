"""Paired experiments on the existing LEAD clock. Times are local receipt times."""
import json

import fills
import learner
from pressure import MAX_AGE, WINDOW

THRESHOLDS = (55, 60, 65, 70)
TTL = 10
PAPER = "file:/var/lib/arvi-paper/paper.db?mode=ro"


def init(db, now):
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY,cut REAL,cursor INTEGER);
        CREATE TABLE IF NOT EXISTS samples(t REAL PRIMARY KEY,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pairs(
            id INTEGER PRIMARY KEY, signal REAL, start REAL, end REAL, side INTEGER,
            gross REAL, base REAL, mirror REAL, touch REAL, through REAL,
            mirror_touch REAL, mirror_through REAL);
        CREATE TABLE IF NOT EXISTS trials(
            id INTEGER PRIMARY KEY, features TEXT, b55 INTEGER, b60 INTEGER,
            b65 INTEGER, b70 INTEGER, tape INTEGER, combined INTEGER,
            dynamic REAL, dynamic_gross REAL, exit_t REAL, trigger TEXT);
        CREATE TABLE IF NOT EXISTS missed(id INTEGER PRIMARY KEY,signal REAL,reason TEXT);
    """)
    db.execute("INSERT OR IGNORE INTO meta VALUES(1,?,0)", (now,))
    db.commit()


def frame(db, t):
    row = db.execute("SELECT t,data FROM samples WHERE t BETWEEN ? AND ? ORDER BY t DESC LIMIT 1",
                     (t-2.5, t)).fetchone()
    if row:
        stamp, data = row
        pair = json.loads(data)
        if len(pair) == 2 and all(t-MAX_AGE <= v["book_t"] <= stamp for v in pair):
            return pair


def mid(row):
    return round((row[1]+row[2])/2, 8)


def directional(sample, side):
    bid, ask = sample["depth"]
    buy, sell = sample["buy"], sample["sell"]
    book = (bid if side > 0 else ask)/(bid+ask)
    flow = None
    if sample["count"] >= 2 and buy+sell > 0:
        flow = (buy if side > 0 else sell)/(buy+sell)
    return book, flow


def relative(pair, origin, price, old_price, side):
    moves = [side*(new["mid"]/old["mid"]-1) for new, old in zip(pair, origin)]
    return moves, sum(moves)/2 - side*(price/old_price-1)


def features(db, paper, signal, side):
    q = paper.execute("SELECT t,bid,ask FROM quotes WHERE t=?", (signal,)).fetchone()
    old = paper.execute("""SELECT t,bid,ask FROM quotes WHERE t BETWEEN ? AND ?
                           ORDER BY t DESC LIMIT 1""", (signal-WINDOW-6, signal-WINDOW)).fetchone()
    current = frame(db, signal)
    origin = old and frame(db, old[0])
    if not (current and origin and q):
        return
    moves, lag = relative(current, origin, mid(q), mid(old), side)
    books, flows = zip(*(directional(v, side) for v in current))
    before = frame(db, signal-5)
    change = []
    # A change in the largest displayed level is not proof of cancellation.
    for new, prev in zip(current, before or []):
        change.append(dict(share=directional(new, side)[0]-directional(prev, side)[0],
                           previous_walls=prev["walls"]))
    return dict(raw=current, books=books, flows=flows, change5=change, moves=moves,
                lag=lag, spread=(q[2]-q[1])/mid(q), origin=origin, old_price=mid(old))


def gates(f):
    weakest = min(f["books"])
    book = [int(weakest >= k/100) for k in THRESHOLDS]
    flow = all(v is not None and v >= .60 for v in f["flows"])
    combo = (book[1] and flow and min(f["moves"]) >= .00025
             and f["lag"] > f["spread"] + .0001)
    return (*book, int(flow), int(combo))


def pressure_exit(db, path, side, f):
    # Signal on two successive independent observations; fill one broker quote later.
    # Never extend a trade beyond its original stop, target or timeout.
    prev = None
    for i, row in enumerate(path[1:-2], 1):
        pair = frame(db, row[0])
        if not pair:
            prev = None
            continue
        books, tape = zip(*(directional(v, side) for v in pair))
        _, lag = relative(pair, f["origin"], mid(row), f["old_price"], side)
        if max(books) <= .40 and all(v is not None and v <= .45 for v in tape):
            why = "reversal"
        elif lag <= (row[2]-row[1])/mid(row) and max(books) <= .50:
            why = "caught_up"
        else:
            prev = None
            continue
        stamps = tuple(x["book_t"] for x in pair)
        if (prev and prev[0] == why and 0 < row[0]-prev[1] <= 6
                and all(a > b for a, b in zip(stamps, prev[2]))):
            return path[i+1], why
        prev = (why, row[0], stamps)
    return path[-1], "base"


def result(entry, close, side):
    price = fills.prices(entry, side)[-1]
    out = fills.prices(close, -side)[-1]
    return (pnl(mid(entry), mid(close), side), pnl(price, out, side))


def pnl(entry, out, side):
    # Suppress sub-tick floating-point noise from weighted average fills.
    return round(side*(out/entry-1)*10000, 9)


def limits(path, side):
    # Post at the then-best passive quote on the baseline entry tick. Observe
    # only subsequent opposing quotes. The order is cancelled before baseline exit.
    price = path[0][1 if side > 0 else 2]
    touch = through = None
    for t, bid, ask, _ in path[1:-1]:
        if t-path[0][0] > TTL:
            break
        distance = side*((ask if side > 0 else bid)-price)
        if distance <= 0 and touch is None:
            touch = pnl(price, fills.prices(path[-1], -side)[-1], side)
        if distance < 0:
            through = touch
            break
    return touch, through


def evaluate(db, paper, cut, rid, signal, start, end, side, reason):
    def skip(label):
        db.execute("INSERT INTO missed VALUES(?,?,?)", (rid, signal, label))

    if not (signal and 0 < start-signal <= 8 and side in (-1, 1)) or reason == "gap":
        return skip("clock")
    path = paper.execute("""SELECT t,bid,ask,depth FROM quotes
                          WHERE t BETWEEN ? AND ? ORDER BY t""", (start, end)).fetchall()
    if (len(path) < 2 or path[0][0] != start or path[-1][0] != end
            or any(b[0]-a[0] > 12 for a, b in zip(path, path[1:]))
            or any(not 0 < b < a for _, b, a, _ in path)):
        return skip("quotes")
    try:
        gross, base = result(path[0], path[-1], side)
        mirror = result(path[0], path[-1], -side)[1]
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (rid, signal, start, end, side, gross, base, mirror,
                    *limits(path, side), *limits(path, -side)))
    except (ValueError, TypeError, IndexError, KeyError, OverflowError):
        return skip("depth")
    if signal < cut:
        return
    f = features(db, paper, signal, side)
    if not f:
        return skip("external")
    exit_row, trigger = pressure_exit(db, path, side, f)
    try:
        raw, net = result(path[0], exit_row, side)
    except (ValueError, TypeError, IndexError, KeyError, OverflowError):
        return skip("early_depth")
    db.execute("INSERT INTO trials VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               (rid, json.dumps(f, separators=(",", ":")), *gates(f), net, raw, exit_row[0], trigger))


def advance(db, paper, batch=60):
    cut, cursor = db.execute("SELECT cut,cursor FROM meta").fetchone()
    rows = paper.execute("""SELECT rowid,signal,start,end,side,reason FROM trades NOT INDEXED
                            WHERE rowid>? AND name=? ORDER BY rowid LIMIT ?""",
                         (cursor, learner.LEAD, batch)).fetchall()
    if rows:
        with db:
            for row in rows:
                evaluate(db, paper, cut, *row)
            db.execute("UPDATE meta SET cursor=?", (rows[-1][0],))
    return len(rows)
