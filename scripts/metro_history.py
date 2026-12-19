"""Re-measure archived labels on the same VOD. Never treat a legacy score as a feature."""

import json
import os
from pathlib import Path
import numpy as np
from pubg_metro_royale_gate import title_metro_hint, CLASSIC_MAP_RE

from build_metro_history import build

base = Path(__file__).resolve().parents[1]
archive = base / "archive/2026-09-13/data/pubg"
INDEX = build(archive if archive.exists() else base / "history-input")
CAP = 12_000_000_000


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS verified_vods(id TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS replay(id TEXT PRIMARY KEY,stamp REAL,verified INTEGER DEFAULT 0,bytes INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS past(id TEXT,sec REAL,vote INTEGER,features TEXT,PRIMARY KEY(id,sec));
    """)


def valid(key, info):
    title = info.get("title", "")
    return (
        key in INDEX
        and info.get("id") == key
        and title_metro_hint(title)
        and not CLASSIC_MAP_RE.search(title)
        and not info.get("is_live")
        and info.get("live_status") not in ("is_live", "is_upcoming", "post_live")
        and INDEX[key][-1][0] + 4 <= (info.get("duration") or 0) <= 14400
    )


def schedule(db, now, space):
    if os.getenv("METRO_REPLAY") != "1" or space < 8_000_000_000:
        return
    if db.execute(
        "SELECT 1 FROM pauses WHERE platform='YouTube' AND until>?", (now,)
    ).fetchone():
        return
    if db.execute(
        "SELECT 1 FROM replay JOIN jobs USING(id) WHERE state IN ('new','ready')"
    ).fetchone():
        return
    stamp, size = db.execute(
        "SELECT coalesce(max(stamp),0),coalesce(sum(bytes),0) FROM replay"
    ).fetchone()
    if now - stamp < 3600 or size >= CAP - 500_000_000:
        return
    for key, labels in sorted(
        INDEX.items(), key=lambda x: (x[1][-1][0] + 600) / len(x[1])
    ):
        if len(labels) < 6 or len({v for _, v in labels}) != 2:
            continue
        if db.execute(
            "SELECT 1 FROM jobs WHERE id=? UNION SELECT 1 FROM empty WHERE source=?",
            (key, key),
        ).fetchone():
            continue
        with db:
            db.execute(
                "INSERT INTO jobs(id,platform,url,priority) VALUES(?,'YouTube',?,1)",
                (key, "https://youtu.be/" + key),
            )
            db.execute("INSERT INTO replay(id,stamp) VALUES(?,?)", (key, now))
        break


def observe(db, key, t, features):
    # A single eight-second analysis bin may contain at most one clean label.
    matches = [(sec, v) for sec, v in INDEX.get(key, []) if t <= sec < t + 8]
    if len(matches) != 1:
        return
    sec, vote = matches[0]
    with db:
        db.execute(
            "INSERT OR IGNORE INTO past VALUES(?,?,?,?)",
            (key, sec, vote, json.dumps(features[:3])),
        )


def direction(rows):
    # Equal weight per VOD. Compare likes with dislikes within the same recording.
    grouped = {}
    for key, label, x in rows:
        grouped.setdefault(key, {1: [], -1: []})[label].append(x)
    deltas = [
        np.mean(g[1], axis=0) - np.mean(g[-1], axis=0)
        for g in grouped.values()
        if g[1] and g[-1]
    ]
    if len(deltas) < 5:
        return np.zeros(3)
    diff = np.array(deltas)
    # Test the direction on videos excluded from fitting. Abstain on weak agreement.
    improvement = np.sum((diff.sum(axis=0) - diff) * diff, axis=1)
    if np.mean(improvement > 0) < 0.7 or improvement.mean() <= 0:
        return np.zeros(3)
    w = diff.mean(axis=0)
    return w * min(1.0, 0.12 / max(1e-8, np.linalg.norm(w)))


def prior(db):
    return direction(
        [
            (key, y, json.loads(x))
            for key, y, x in db.execute("SELECT id,vote,features FROM past")
        ]
    )


def status(db):
    n = db.execute("SELECT count(*) FROM past").fetchone()[0]
    enabled = bool(prior(db).any())
    return f"Архив оценок · сопоставлено {n} • " + (
        "учитывается в отборе" if enabled else "идёт проверка"
    )
