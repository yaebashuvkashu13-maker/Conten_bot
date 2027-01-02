"""One analysis writer, persistent staged masters and previews, one delivery worker."""

import datetime as dt
import hashlib
import re, tempfile, subprocess
import json
import logging
import os
from pathlib import Path
import shutil
import time
from zoneinfo import ZoneInfo
import cv2
import numpy as np
import metro_mix as mix
import mlbb_quality as quality
import mlbb_night as night
from mlbb_counter import inspect, decision

KDA_VERSION = "kda-v3"

CFG = json.loads(
    Path(
        os.environ.get("MLBB_POOL_FILE", Path(__file__).with_name("mlbb_pool.json"))
    ).read_text()
)
ACTIVE = CFG["active"] is True
HEROES = tuple(
    n
    for n, roles in CFG["heroes"].items()
    if set(roles) & {"Assassin", "Fighter", "Mage", "Marksman"}
    and not set(roles) & {"Tank", "Support"}
    and n not in CFG["exclude"]
)
WEIGHTS = CFG["weights"]
ROOT = Path("mlbb-ready-v2")
MSK = ZoneInfo("Europe/Moscow")
DEADLINE = dt.time.fromisoformat(CFG["ready_by"])
if (
    not HEROES
    or not 1 <= CFG["target"] <= CFG["capacity"] <= 200
    or any(WEIGHTS.get(h, 1) <= 0 for h in HEROES)
):
    raise ValueError("Invalid MLBB pool or reserve")


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS ml_rechecked(uid TEXT PRIMARY KEY,result TEXT,original TEXT);
    CREATE TABLE IF NOT EXISTS ml_retry_hud(uid TEXT PRIMARY KEY,result TEXT,original TEXT);
    CREATE TABLE IF NOT EXISTS ml_retry_colour(uid TEXT PRIMARY KEY,result TEXT,original TEXT);
    CREATE TABLE IF NOT EXISTS ml_visual_archive(uid TEXT PRIMARY KEY, result TEXT);
    CREATE TABLE IF NOT EXISTS ml_speed(stage TEXT,seconds REAL,stamp REAL);
    CREATE TABLE IF NOT EXISTS ml_bot_flags(uid TEXT PRIMARY KEY,source TEXT,hero TEXT,start REAL,end REAL,tier INTEGER,stamp REAL);
    CREATE TABLE IF NOT EXISTS ml_corrections(uid TEXT PRIMARY KEY,source TEXT,start REAL,end REAL,old_tier INTEGER,new_tier INTEGER,old_score INTEGER,new_score INTEGER,reason TEXT,stamp REAL);
    CREATE TABLE IF NOT EXISTS ml_shown(uid TEXT PRIMARY KEY,stamp REAL,msg INTEGER);
    CREATE TABLE IF NOT EXISTS ml_selection(
      uid TEXT PRIMARY KEY, source TEXT, hero TEXT, start REAL, end REAL, tier INTEGER,
      state TEXT, score INTEGER, reason TEXT, fingerprint TEXT, created REAL,
      clip_id INTEGER, version TEXT DEFAULT 'kda-v2', UNIQUE(source,start));
    CREATE INDEX IF NOT EXISTS ml_selection_state ON ml_selection(state,score);
    CREATE TABLE IF NOT EXISTS ml_evidence(
      source TEXT,event REAL,tier INTEGER,details TEXT,PRIMARY KEY(source,event));
    CREATE TABLE IF NOT EXISTS ml_reserve_day(day TEXT PRIMARY KEY, ready INTEGER,target INTEGER);
    """)
    quality.init(db)
    filter_queue(db)


def personal_series(db, uid, source, start, end, tier):
    """Check the stored frame readings again, without decoding video in Telegram's worker."""
    rows = db.execute(
        """SELECT event, details FROM ml_evidence WHERE source=? AND tier=?
           AND event BETWEEN ? AND ?""",
        (source, tier, start, end),
    )
    for event, raw in rows:
        try:
            proof = json.loads(raw)
            if (
                proof["state"] != "ready"
                or proof["uid"] != uid
                or proof["bounds"] != [start, end]
                or proof["version"] != KDA_VERSION
            ):
                continue
            hits = proof["banners"]
            if [event, tier] not in hits:
                continue
            samples = list(zip(proof["ts"], proof["kda"], proof["cuts"], strict=True))
            result = decision(samples, event, tier, hits, proof.get("colours", []))
            if (
                result.state == "ready"
                and result.layout == proof["layout"]
                and list(result.times) == proof["changes"]
                and start < result.times[0]
                and result.times[-1] < end
            ):
                return True
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            OverflowError,
        ):
            continue
    return False


def quarantine_unverified(db):
    # Only unshown clips. Existing owner decisions edit a message already in the chat.
    rows = db.execute("""SELECT uid,source,start,end,tier,version FROM ml_selection
        WHERE state='ready' AND uid NOT IN (SELECT uid FROM ml_shown)""").fetchall()
    for uid, source, a, b, tier, version in rows:
        if version != KDA_VERSION or not personal_series(db, uid, source, a, b, tier):
            db.execute(
                """UPDATE ml_selection SET state='review',reason='Личная серия не подтверждена'
                WHERE uid=? AND state='ready' AND uid NOT IN (SELECT uid FROM ml_shown)""",
                (uid,),
            )


def filter_queue(db):
    with db:
        db.execute(
            "UPDATE ml_selection SET state='filtered' WHERE state IN ('ready','review','recut') AND (tier NOT BETWEEN 3 AND 5 OR hero NOT IN ("
            + ",".join("?" for _ in HEROES)
            + "))",
            HEROES,
        )
        quarantine_unverified(db)
        prune_overlaps(db)


def overlaps(db, source, start, end, uid=""):
    # Half-open intervals. Even rejected reviews have already been seen.
    return db.execute("""
        SELECT 1 FROM ml_selection s WHERE source=? AND start<? AND end>?
        AND uid!=? AND (state IN ('ready','review','recut','sending','sent')
        OR EXISTS(SELECT 1 FROM ml_shown h WHERE h.uid=s.uid)) LIMIT 1
    """, (source,end,start,uid)).fetchone() is not None


def prune_overlaps(db):
    # Caller holds the SQLite write lock. Keep all owner decisions intact.
    kept = {}
    rows = db.execute("""
        SELECT uid,source,start,end FROM ml_selection s
        WHERE state IN ('ready','review') AND NOT EXISTS
        (SELECT 1 FROM ml_shown h WHERE h.uid=s.uid)
        ORDER BY state='ready' DESC,score DESC,end-start,uid
    """).fetchall()
    for uid,source,a,b in rows:
        spans = kept.setdefault(source, [])
        if any(x < b and y > a for x,y in spans) or db.execute("""
            SELECT 1 FROM ml_selection s WHERE source=? AND start<? AND end>?
            AND (state IN ('sent','sending','recut') OR EXISTS
            (SELECT 1 FROM ml_shown h WHERE h.uid=s.uid)) LIMIT 1
        """, (source,b,a)).fetchone():
            db.execute("UPDATE ml_selection SET state='filtered' WHERE uid=?", (uid,))
        else:
            spans.append((a,b))


def files(uid):
    return ROOT / (uid + ".mp4"), ROOT / (uid + ".preview.mp4")


def measured(db, stage, started):
    # Keep telemetry outside user transactions and never retry a sent video for it.
    if db.in_transaction:
        return
    import sqlite3
    try:
        with db:
            db.execute("INSERT INTO ml_speed VALUES(?,?,?)",
                       (stage, time.monotonic()-started, time.time()))
            db.execute("DELETE FROM ml_speed WHERE stage=? AND rowid NOT IN "
                       "(SELECT rowid FROM ml_speed WHERE stage=? ORDER BY rowid DESC LIMIT 50)",
                       (stage, stage))
    except sqlite3.Error:
        logging.warning("MLBB timing unavailable for %s", stage)


def speed_stats(db):
    values = db.execute("SELECT stage,avg(seconds),count(*) FROM ml_speed "
                        "WHERE stamp>? GROUP BY stage", (time.time()-86400,)).fetchall()
    summary = "Среднее за сутки, до 50 замеров · " + " · ".join(
        f"{stage} {avg:.1f} с ({n})" for stage,avg,n in values
    ) if values else "Время этапов · ждём замеры"
    checked,passed=db.execute("SELECT count(*),sum(result='ready') FROM ml_retry_colour").fetchone()
    summary += f"\nПовторная проверка MP4 · {checked}, подтверждено {passed or 0}."
    return summary + "\n" + night.report(db, dt.datetime.now(MSK), unseen(db,"ready"), CFG["target"])


def unseen(db, state="review"):
    rows = db.execute("""SELECT uid,hero FROM ml_selection s
        WHERE state=? AND tier BETWEEN 3 AND 5
        AND NOT EXISTS (SELECT 1 FROM ml_shown h WHERE h.uid=s.uid)
        AND source NOT IN (SELECT source FROM holds)
        AND source NOT IN (SELECT source FROM rejected_recordings)
        AND source IN (SELECT id FROM ml_dates WHERE uploaded>='20260101')""", (state,))
    return sum(hero in HEROES and all(p.is_file() for p in files(uid)) for uid,hero in rows)


def awaiting(db):
    return db.execute("""SELECT count(*) FROM ml_selection JOIN ml_shown USING(uid)
                         WHERE state='review' AND msg IS NOT NULL""").fetchone()[0]


def count(db, state="ready"):
    return db.execute(
        "SELECT count(*) FROM ml_selection WHERE state=?", (state,)
    ).fetchone()[0]


def check_target(db, now=None):
    now = now or dt.datetime.now(MSK)
    n = count(db)
    if now.time() >= DEADLINE:
        with db:
            if (
                db.execute(
                    "INSERT OR IGNORE INTO ml_reserve_day VALUES(?,?,?)",
                    (str(now.date()), n, CFG["target"]),
                ).rowcount
                and n < CFG["target"]
            ):
                logging.warning(
                    "MLBB reserve shortfall at first check after deadline: %s/%s",
                    n,
                    CFG["target"],
                )
    next_due = dt.datetime.combine(now.date(), DEADLINE, MSK)
    if now >= next_due:
        next_due += dt.timedelta(days=1)
    return (
        CFG["capacity"] if (next_due - now).total_seconds() < 10800 else CFG["target"]
    )


def save_handle(uid,path,a,b):
    """Stream-copy extra footage while the original is still local."""
    import subprocess
    try:
        folder=ROOT/'handles'
        folder.mkdir(parents=True,exist_ok=True)
        for old in folder.glob('*.mp4'):
            if time.time()-old.stat().st_mtime>7*86400:
                old.unlink(missing_ok=True)
        if shutil.disk_usage(folder).free < CFG["min_free_gb"]*10**9+300_000_000:return
        if sum(p.stat().st_size for p in folder.glob('*.mp4'))>5_800_000_000:return
        offset=max(0,round(a-10,6))
        with tempfile.TemporaryDirectory(dir=folder) as td:
            out=Path(td)/'buffer.mp4'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-ss',str(offset),'-i',str(path),
                '-t',str(b+10-offset),'-map','0:v:0','-map','0:a:0','-c','copy','-fs','180000000',str(out)],
                timeout=45,check=True)
            if float(mix.probe(out)['format']['duration'])>=b-offset-.07:
                out.replace(folder/f'{uid}_{offset:.6f}.mp4')
    except Exception as exc:
        logging.warning('Edit buffer unavailable %s',type(exc).__name__)

def local_handle(uid,a,b):
    for p in (ROOT/'handles').glob(f'{uid}_*.mp4'):
        try:
            offset=float(p.stem.split('_')[-1])
            if offset<=a and b-offset<=min(float(s['duration']) for s in mix.probe(p)['streams'])+.05:
                return p,a-offset
        except Exception:
            continue
    return None

def room():
    return shutil.disk_usage(".").free > CFG["min_free_gb"] * 10**9


def cleanup(db):
    ROOT.mkdir(exist_ok=True)
    live = set()
    for uid, state, source, hero in db.execute(
        "SELECT uid,state,source,hero FROM ml_selection WHERE state IN ('ready','review','sending','recut')"
    ).fetchall():
        paths = files(uid)
        if state != "sending" and (
            hero not in HEROES
            or not all(p.is_file() for p in paths)
            or db.execute(
                "SELECT 1 FROM rejected_recordings WHERE source=?", (source,)
            ).fetchone()
        ):
            with db:
                db.execute(
                    "UPDATE ml_selection SET state='invalid' WHERE uid=? AND state=?",
                    (uid, state),
                )
        else:
            live.update(paths)
    for p in ROOT.glob("*.mp4"):
        try:
            if p not in live and time.time() - p.stat().st_mtime > 3600:
                p.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def choose(db):
    recent = [
        r[0]
        for r in db.execute(
            "SELECT h.name FROM batches b JOIN ml_heroes h ON h.id=b.source ORDER BY b.stamp DESC LIMIT 10"
        )
    ]
    rows = db.execute(
        """SELECT uid,source,hero,start,end,tier,score,reason FROM ml_selection
      WHERE state='ready' AND version=? AND uid NOT IN (SELECT uid FROM ml_shown)
      AND tier BETWEEN 3 AND 5 AND source NOT IN (SELECT source FROM holds)
      AND source NOT IN (SELECT source FROM rejected_recordings)
      AND source IN (SELECT id FROM ml_dates WHERE uploaded>='20260101')
      ORDER BY created""",
        (KDA_VERSION,),
    ).fetchall()
    rows = [r for r in rows if r[2] in HEROES and all(p.is_file() for p in files(r[0]))]
    if not rows:
        return None
    if recent:
        rows = [r for r in rows if r[2] != recent[0]] or rows
    bias = quality.source_bias(db)
    return max(
        rows, key=lambda r: r[6] + bias.get(r[0],0) + 5 * WEIGHTS.get(r[2], 1) - 10 * recent.count(r[2])
    )


def fingerprint(frames):
    values = []
    for f in frames:
        a = cv2.resize(f, (9, 8), interpolation=cv2.INTER_AREA)
        values.append(np.packbits(a[:, 1:] > a[:, :-1]).tobytes().hex())
    return "".join(values)


def similar(a, b):
    if not a or not b or len(a) != len(b):
        return False
    return (int(a, 16) ^ int(b, 16)).bit_count() <= len(a) * 0.35


def score(tier, times, motion, height, coverage):
    span = times[-1] - times[0] if times else 99
    parts = {
        "серия": tier * 9,
        "темп": round(max(0, 18 - span)),
        "динамика": min(13, int(np.median(motion) * 0.8)),
        "старт": min(8, int(np.mean(motion[:6]) * 0.6)),
        "исходник": (
            12
            if height >= 1440
            else 10 if height >= 1080 else 6 if height >= 720 else 0
        ),
        "OCR": round(4 * coverage),
        "паузы": -round(12 * np.mean(np.array(motion) < 3)),
    }
    return min(100, max(0, sum(parts.values()))), ", ".join(
        f"{k} {v:+}" for k, v in parts.items()
    )


def frames_present(path, start, changes, times, thumbs, source):
    # Compare each confirmed kill against the same instant in the encoded master.
    cap = cv2.VideoCapture(str(path))
    try:
        for t in changes:
            cap.set(cv2.CAP_PROP_POS_MSEC, (t - start) * 1000)
            ok, frame = cap.read()
            if not ok:
                return False
            h, w = frame.shape[:2]
            fh = min(h, round(w * source["height"] / source["width"]))
            top = (h - fh) // 2
            gray = cv2.cvtColor(
                cv2.resize(frame[top : top + fh], (1280, 720)), cv2.COLOR_BGR2GRAY
            )
            thumb = cv2.resize(
                gray[100:620, 180:1100], (48, 27), interpolation=cv2.INTER_AREA
            )
            ref = thumbs[min(range(len(times)), key=lambda i: abs(times[i] - t))]
            if cv2.absdiff(thumb, ref).mean() > 26:
                return False
        return True
    finally:
        cap.release()


def review_lead(hits, event, tier, ts, reads, motion):
    """Estimate a start for human review only. Never upgrade weak evidence."""
    # When a lower banner is present, bound only the kills preceding that banner.
    anchor, rank = event, tier
    for level in range(tier - 1, 1, -1):
        times = [t for t, n in hits if n == level and 0.4 <= anchor-t <= 9.5]
        if not times:
            break
        anchor, rank = min(times), level
    earliest = anchor - 9 * (rank - 1) - 1
    # Incomplete OCR can still locate a series if a single layout has repeated
    # readings on each plateau, constant deaths and no jumps or scene cuts.
    rows = [(t,d,m) for t,d,m in zip(ts,reads,motion)
            if earliest-4 <= t <= event+2]
    candidates = []
    for mode in ("live","replay"):
        stable = []
        prev = None
        for t,d,m in rows:
            value = d.get(mode)
            if m > 50:
                stable.clear()
                prev = None
            if value and prev == value and (not stable or stable[-1][1] != value):
                stable.append((t-0.5,value))
            prev = value
        rises = []
        for (_,a),(t,b) in zip(stable,stable[1:]):
            if b[1]!=a[1] or b[0]-a[0] not in (0,1) or b[2]-a[2] not in (0,1):
                rises.clear()
            elif b[0]>a[0]:
                rises.append(t)
        seq = rises[-tier:]
        if (len(seq)==tier and event-2 <= seq[-1] <= event+1 and
                all(y-x<=9 for x,y in zip(seq,seq[1:])) and
                (rank==tier or abs(seq[rank-1]-anchor)<=2)):
            candidates.append(seq[0])
    if len(candidates)==1:
        return candidates[0], "KDA приблизительно"
    if not candidates:
        sparse = quality.sparse_start(ts, reads, motion, event, tier, earliest, hits)
        if sparse:
            return sparse
        quiet = quality.quiet_lead(ts, motion, hits, earliest, event)
        if quiet:
            return quiet
    return earliest, "по баннерам" if rank<tier else "запас"


def prepare(
    db,
    key,
    path,
    offset,
    span,
    start,
    stop,
    last,
    pulse,
    banners,
    fights,
    checkpoint=False,
):
    """No mutation of the legacy pending queue. Checkpoint each candidate independently."""
    hero = db.execute("SELECT name FROM ml_heroes WHERE id=?", (key,)).fetchone()
    if (not hero or hero[0] not in HEROES or
            db.execute("SELECT 1 FROM ml_wrong_hero WHERE source=?", (key,)).fetchone()):
        return (0, last, stop) if checkpoint else (0, last)
    source = next(v for v in mix.probe(path)["streams"] if v["codec_type"] == "video")
    height = source["height"]
    ROOT.mkdir(exist_ok=True)
    added = 0
    started = time.monotonic()
    hits = list(banners(path, offset, span, pulse))
    measured(db, "поиск баннеров", started)
    for event, tier in fights(hits):
        if not 3 <= tier <= 5 or not start <= event < stop:
            continue
        if not room() or count(db) >= CFG["capacity"]:
            stop = event
            break
        if db.execute(
            "SELECT 1 FROM ml_evidence WHERE source=? AND event=?", (key, event)
        ).fetchone():
            continue
        started = time.monotonic()
        colours = []
        visual = []
        evidence, ts, motion, thumbs, reads = inspect(path, event, tier, pulse, visual, colours=colours)
        measured(db, "проверка серии", started)
        cuts = [m > 50 for m in motion]
        nearby = [(t, n) for t, n in hits if event - 45 <= t <= event + 2]
        if colours or evidence.state == "ready":
            evidence = decision(
                list(zip(ts, reads, cuts, strict=True)), event, tier, nearby, colours
            )
        state = evidence.state
        if evidence.times:
            first, timing = evidence.times[0], "KDA"
        else:
            first, timing = review_lead(hits, event, tier, ts, reads, motion)
        first = max(0, first)
        a = max(0, last + 1, first - 4)
        b = min(
            max(event, evidence.times[-1] if evidence.times else event) + 5,
            offset + span,
        )
        a = max(0, last + 1, min(a, b - 12.4))
        reason = evidence.reason
        if state == "review" and a > max(0, first - 4):
            a = max(0, first - 4)
        if b - a > 55 or b - a < 12 or a > max(0, first - 4) + 0.01 or b - event < 2:
            state, reason = "reject", "недостаточно контекста"
        if state != "reject":
            original_a, original_b = a, b
            anchor = max(event, evidence.times[-1] if evidence.times else event)
            a, b, learned = quality.adjust(db,timing,a,b,first,anchor,offset+span)
            motion = [m for t, m in zip(ts, motion) if a < t < b]
            if not motion:
                raise ValueError("Missing KDA frames")
            points, why = score(
                tier, evidence.times, motion, height, evidence.confidence
            )
            sig = fingerprint(
                [
                    thumbs[min(range(len(ts)), key=lambda i: abs(ts[i] - event - j))]
                    for j in (-3, -1, 1)
                ]
            )
            sequence = quality.sequence(ts, thumbs, a, b)
            if (
                overlaps(db, key, a, b) or any(
                    similar(sig, r[0])
                    for r in db.execute(
                        "SELECT fingerprint FROM ml_selection WHERE fingerprint IS NOT NULL"
                    )
                )
                or quality.duplicate(db, sequence)
                or db.execute(
                    """SELECT 1 FROM clips c JOIN batches b ON c.id IN (b.first_id,b.second_id,b.third_id)
                   WHERE b.source=? AND c.sent=1 AND c.start<? AND c.end>?""",
                    (key, b, a),
                ).fetchone()
            ):
                state, reason = "reject", "повтор"
            elif height < 720 or (state == "ready" and points < CFG["min_score"]):
                state, reason = "reject", "порог качества"
            elif state == "review" and unseen(db) >= CFG["review_limit"]:
                state, reason = "deferred", "лимит проверки"
        details = dict(
            checked=time.time(),
            readable=night.readability(reads),
            visual=night.shadow(db,key,hero[0],visual,evidence),
            state=state,
            reason=reason,
            layout=evidence.layout,
            coverage=evidence.confidence,
            timing=timing,
            changes=evidence.times,
            ts=ts,
            kda=reads,
            cuts=cuts,
            banners=nearby,
            colours=colours,
        )
        if state == "review":
            reason += " · начало: " + timing
        if state in ("ready", "review"):
            uid = hashlib.sha256(f"{key}:{event}".encode()).hexdigest()[:24]
            details.update(uid=uid, bounds=[a, b], version=KDA_VERSION)
            full, preview = files(uid)
            pulse()
            render_start = time.monotonic()
            overlay = ""
            if state == "ready" and len(evidence.times) == tier:
                overlay = mix.series_overlay(uid, hero[0], evidence.times, a, b-a,
                                             source.get("width",0), source["height"])
            details["intro"] = "series_v1" if overlay else "plain"
            if not mix.render(path, full, a, b - a, lead_in=4, long_series=True,
                              **({"overlay": overlay} if overlay else {})):
                raise ValueError("bad MLBB cut")
            if full.stat().st_size > 49_000_000:
                temp = full.with_suffix(".limited.mp4")
                mix.join([full], temp, flexible=True, long_series=True)
                temp.replace(full)
            if not 0 < full.stat().st_size <= 49_000_000:
                raise ValueError("bad master size")
            if state == "ready" and not frames_present(
                full, a, evidence.times, ts, thumbs, source
            ):
                state = "review"
                reason = "Кадры серии требуют проверки после монтажа"
                details.update(state=state, reason=reason)
                if unseen(db) >= CFG["review_limit"]:
                    details["state"] = "deferred"
                    with db:
                        db.execute(
                            "INSERT INTO ml_evidence VALUES(?,?,?,?)",
                            (key, event, tier, json.dumps(details)),
                        )
                    continue
            pulse()
            mix.make_preview(full, preview)
            if not 0 < preview.stat().st_size < 49_000_000:
                raise ValueError("bad MLBB preview")
            for output in (full, preview):
                info = mix.probe(output)
                if abs(float(info["format"]["duration"]) - (b - a)) > 0.35:
                    raise ValueError("truncated MLBB series")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if (db.execute("SELECT 1 FROM ml_wrong_hero WHERE source=?", (key,)).fetchone()
                        or overlaps(db, key, a, b)):
                    details.update(state="reject",reason="исходник отклонён или повтор")
                    db.execute("INSERT INTO ml_evidence VALUES(?,?,?,?)",
                               (key,event,tier,json.dumps(details)))
                    continue
                db.execute("INSERT INTO ml_cut_plan VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (uid,timing,first,anchor,original_a,original_b,a,b,learned,time.time()))
                if sequence:
                    db.execute("INSERT INTO ml_sequence VALUES(?,?)",(uid,sequence))
                db.execute(
                    """INSERT INTO ml_selection(uid,source,hero,start,end,tier,state,score,reason,fingerprint,created,version)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        uid,
                        key,
                        hero[0],
                        a,
                        b,
                        tier,
                        state,
                        points,
                        reason + " · " + why,
                        sig,
                        time.time(),
                        KDA_VERSION,
                    ),
                )
                db.execute(
                    "INSERT INTO ml_evidence VALUES(?,?,?,?)",
                    (key, event, tier, json.dumps(details)),
                )
            save_handle(uid,path,a,b)
            measured(db, "монтаж с превью", render_start)
            last = b
            added += state == "ready"
        else:
            with db:
                db.execute(
                    "INSERT INTO ml_evidence VALUES(?,?,?,?)",
                    (key, event, tier, json.dumps(details)),
                )
    return (added, last, stop) if checkpoint else (added, last)


def offered(db):
    return db.execute(
        """SELECT (SELECT count(*) FROM reels)+count(*) FROM ml_shown h
        JOIN ml_selection s ON s.uid=h.uid WHERE h.msg IS NOT NULL AND s.state!='sent'"""
    ).fetchone()[0]


def remaining(db):
    goal = db.execute("SELECT target FROM video_requests WHERE id=1").fetchone()
    return max(0, goal[0] - offered(db)) if goal else 0


def reread(db, pulse):
    """Recheck a single unshown review master. Preserve the first pass verbatim."""
    row=db.execute("""SELECT s.uid,s.source,s.start,s.end,s.tier,s.score,e.event,e.details
        FROM ml_selection s JOIN ml_evidence e ON e.source=s.source AND e.tier=s.tier
        AND e.event BETWEEN s.start AND s.end
        WHERE s.state='review' AND s.uid NOT IN (SELECT uid FROM ml_shown)
        AND s.uid NOT IN (SELECT uid FROM ml_retry_colour)
        AND s.source NOT IN (SELECT source FROM holds)
        AND s.source NOT IN (SELECT source FROM rejected_recordings)
        AND s.source NOT IN (SELECT source FROM ml_wrong_hero)
        AND json_valid(e.details) AND json_extract(e.details,'$.uid')=s.uid
        ORDER BY s.score DESC,s.created DESC LIMIT 1""").fetchone()
    if not row:
        return False
    uid,key,a,b,tier,points,event,raw=row
    try:
        return check_master(db,pulse,uid,key,a,b,tier,event,raw)
    except (ValueError, KeyError, TypeError, OSError, cv2.error, subprocess.SubprocessError) as exc:
        logging.warning("Master recheck skipped %s",type(exc).__name__)
        return record_check(db,uid,"decode")


def check_master(db,pulse,uid,key,a,b,tier,event,raw):
    full,preview=files(uid)
    proof=json.loads(raw)
    if not full.is_file() or not preview.is_file() or [event,tier] not in proof.get('banners',[]):
        return record_check(db,uid,'missing')
    cap=cv2.VideoCapture(str(full))
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC,1000)
        ok,frame=cap.read()
        if not ok or frame.shape[:2]!=(1920,1080):
            return record_check(db,uid,'format')
        active=np.flatnonzero(frame[550:1370].mean(axis=(1,2))>18)
        if not len(active):
            return record_check(db,uid,'empty')
        height=2*round(int(active[-1]-active[0]+1)/2)
        if not 380<=height<=810 or abs(int(active[-1]+active[0])-819)>12:
            return record_check(db,uid,'crop')
    finally:
        cap.release()
    colours=[]
    _,times,motion,_,reads=inspect(full,event-a,tier,pulse,crop=height,colours=colours)
    times=[t+a for t in times]
    cuts=[m>50 for m in motion]
    evidence=decision(list(zip(times,reads,cuts,strict=True)),event,tier,proof['banners'],colours)
    if evidence.state!='ready':
        return record_check(db,uid,evidence.reason)
    first,last=evidence.times[0],evidence.times[-1]
    if first-a<2 or b-last<1.5 or not times or times[-1]<last+1:
        return record_check(db,uid,'context')
    # A new decode may fill missing fields but must not contradict a stable
    # plateau in the original footage, nor bridge a cut.
    prev=list(zip(proof['ts'],proof['kda'],proof['cuts'],strict=True))
    for t,old,cut in prev:
        if not first-2<=t<=last+1:
            continue
        if cut or any(v and k!=evidence.layout for k,v in old.items()):
            return record_check(db,uid,'conflict')
        v=old.get(evidence.layout)
        if v and not any(tuple(v)==r.get(evidence.layout) for j,r in zip(times,reads) if abs(j-t)<=.76):
            return record_check(db,uid,'conflict')
    value,why=score(tier,evidence.times,motion,720,evidence.confidence)
    if value<CFG["min_score"]:
        return record_check(db,uid,'quality')
    proof.update(state='ready',colours=colours,version=KDA_VERSION,layout=evidence.layout,changes=evidence.times,
                 ts=times,kda=reads,cuts=cuts,bounds=[a,b],coverage=evidence.confidence,
                 reason=evidence.reason,checked=time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        changed=db.execute("""UPDATE ml_selection SET state='ready',version=?,score=?,reason=?
            WHERE uid=? AND state='review' AND start=? AND end=? AND tier=?
            AND uid NOT IN (SELECT uid FROM ml_shown)
            AND source NOT IN (SELECT source FROM ml_wrong_hero)
            AND source NOT IN (SELECT source FROM rejected_recordings)
            AND source NOT IN (SELECT source FROM holds)""",
            (KDA_VERSION,value,evidence.reason+" · "+why,uid,a,b,tier)).rowcount
        if not changed:
            return False
        db.execute("INSERT INTO ml_retry_colour VALUES(?,?,?)",(uid,'ready',raw))
        db.execute("UPDATE ml_evidence SET details=? WHERE source=? AND event=?",
                   (json.dumps(proof),key,event))
        if not personal_series(db,uid,key,a,b,tier):
            raise ValueError("Recheck did not pass delivery gate")
        prune_overlaps(db)
    return True


def record_check(db,uid,result):
    with db:
        if result == 'красный баннер противника':
            db.execute("""UPDATE ml_selection SET state='filtered',reason=? WHERE uid=?
                AND state='review' AND uid NOT IN (SELECT uid FROM ml_shown)""",(result,uid))
        db.execute("INSERT OR IGNORE INTO ml_retry_colour VALUES(?,?,NULL)",(uid,result))
    return False


def send_review(db, api, owner, *, batch=False):
    # Uncertain footage is available only through the explicit /review_video command.
    if batch:
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        prune_overlaps(db)
        recent = [
            h
            for h, in db.execute(
                """SELECT hero FROM ml_selection JOIN ml_shown USING(uid)
            WHERE msg IS NOT NULL ORDER BY stamp DESC LIMIT 10"""
            )
        ]
        rows = db.execute(
            """SELECT uid,hero,tier,reason,score FROM ml_selection WHERE state='review' AND tier BETWEEN 3 AND 5
            AND uid NOT IN (SELECT uid FROM ml_shown)
            AND source NOT IN (SELECT source FROM holds)
            AND source NOT IN (SELECT source FROM rejected_recordings)
            AND source IN (SELECT id FROM ml_dates WHERE uploaded>='20260101')
            ORDER BY created DESC"""
        ).fetchall()
        rows = [
            r for r in rows if r[1] in HEROES and all(p.is_file() for p in files(r[0]))
        ]
        if not rows:
            api(
                "sendMessage",
                json=dict(
                    chat_id=owner,
                    text="Новых спорных сцен пока нет. Проверь ранее присланные сообщения.",
                ),
            )
            return False
        if recent:
            rows = [r for r in rows if r[1] != recent[0]] or rows
        bias = quality.source_bias(db)
        uid, hero, tier, why, _ = max(
            rows, key=lambda r: r[4] + bias.get(r[0],0) - 10 * recent.count(r[1])
                        - (8 if "начало: запас" in r[3] else 0)
        )
        db.execute("INSERT INTO ml_shown VALUES(?,?,NULL)", (uid, time.time()))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ml_ai'").fetchone():
        note = db.execute(
            "SELECT answer FROM ml_ai WHERE kind='video' AND ref=?", (uid,)
        ).fetchone()
        if note and not note[0].startswith("Нет ответа"):
            why += "\nQwen · мнение по трём кадрам\n" + note[0][:400]
    started = time.monotonic()
    with files(uid)[1].open("rb") as f:
        result = api(
            "sendVideo",
            files={"video": f},
            data={
                "chat_id": owner,
                "caption": f"Ручная проверка · по названию: {hero} · серия {tier}? {why}",
                "reply_markup": json.dumps(review_markup(uid)),
            },
        )

    with db:
        db.execute("UPDATE ml_shown SET msg=? WHERE uid=?", (result["message_id"], uid))
    measured(db, "Telegram", started)
    return True


def bots_row(uid):
    return [dict(text="🤖 Против ботов", callback_data=f"kda:bots:{uid}"),
            dict(text="Не тот герой", callback_data=f"kda:hero:{uid}")]


def flag_bots(db, uid, mid, wrong_hero=False):
    # Caller holds BEGIN IMMEDIATE. Never change approved or scheduled posts.
    if not mid:
        return "Недоступно"
    changed = db.execute(
        """UPDATE ml_selection SET state='rejected'
      WHERE uid=? AND state='review' AND EXISTS
      (SELECT 1 FROM ml_shown WHERE uid=? AND msg=?)""",
        (uid, uid, mid),
    ).rowcount
    if not changed:
        changed = db.execute(
            """UPDATE reels SET state='skip'
          WHERE msg=? AND state IN ('new','liked') AND slot IS NULL
          AND id=(SELECT clip_id FROM ml_selection WHERE uid=? AND state='sent')
          AND id NOT IN (SELECT id FROM vk_queue)
          AND id NOT IN (SELECT id FROM tiktok_queue)""",
            (mid, uid),
        ).rowcount
    if not changed:
        return "Карточка уже обработана или недоступна"
    if wrong_hero:
        db.execute("INSERT INTO ml_wrong_hero SELECT uid,source,hero,? FROM ml_selection WHERE uid=?",
                   (time.time(),uid))
        db.execute("""UPDATE ml_selection SET state='filtered'
                      WHERE source=(SELECT source FROM ml_wrong_hero WHERE uid=?)
                      AND state IN ('review','ready') AND uid NOT IN (SELECT uid FROM ml_shown)""",
                   (uid,))
        return "Не тот герой. Новые нарезки из этой записи исключены"
    db.execute(
        "INSERT INTO ml_bot_flags SELECT uid,source,hero,start,end,tier,? FROM ml_selection WHERE uid=?",
        (time.time(), uid),
    )
    return "🤖 Отмечено. Ролик пропущен"


def review_markup(uid):
    def row(items):
        return [dict(text=t, callback_data=f"kda:{a}:{uid}") for a, t in items]

    return {
        "inline_keyboard": [
            row([("3", "3️⃣ Triple Kill")]),
            row([("4", "4️⃣ Maniac"), ("5", "5️⃣ Savage")]),
            row([("yes", "✅ Подтверждаю"), ("no", "❌ Отклонить")]),
            bots_row(uid),
            row([("cut", "✂️ Перемонтировать")]),
        ]
    }


def decide(db, data, mid=None):
    parts = data.split(":")
    if (
        len(parts) != 3
        or parts[0] != "kda"
        or parts[1] not in ("yes", "no", "cut", "bots", "hero", "3", "4", "5")
    ):
        return "Недоступно"
    _, action, uid = parts
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action in ("bots","hero"):
            return flag_bots(db, uid, mid, action=="hero")
        row = db.execute(
            "SELECT tier,score,reason,msg,hero FROM ml_selection LEFT JOIN ml_shown USING(uid) WHERE uid=? AND state='review'",
            (uid,),
        ).fetchone()
        if not row or not row[3] or mid != row[3]:
            return "Уже обработано или идёт перемонтаж"
        old, points, reason, msg, hero = row
        if hero not in HEROES or not 3 <= old <= 5:
            return "Вне отбора"
        if action in ("cut", "no"):
            if action == "cut" and not msg:
                return "Нет сообщения"
            db.execute(
                "UPDATE ml_selection SET state=? WHERE uid=?",
                ("recut" if action == "cut" else "rejected", uid),
            )
            return (
                "Расширю границы и верну на проверку"
                if action == "cut"
                else "Отклонено"
            )
        if count(db) >= CFG["capacity"]:
            return "Очередь заполнена"
        tier = old if action == "yes" else int(action)
        why = re.sub(r"серия \+\d+", f"серия +{tier*9}", reason)
        values = re.findall(
            r"(?:серия|темп|динамика|старт|исходник|OCR|паузы) ([+-]\d+)", why
        )
        total = sum(map(int, values)) if len(values) == 7 else points + 9 * (tier - old)
        score_value = max(0, min(100, total))
        db.execute(
            "INSERT INTO ml_corrections SELECT uid,source,start,end,tier,?,score,?,reason,? FROM ml_selection WHERE uid=?",
            (tier, score_value, time.time(), uid),
        )
        db.execute(
            "UPDATE ml_selection SET state='ready',tier=?,score=?,reason=? WHERE uid=?",
            (tier, score_value, "Ручная проверка · " + why, uid),
        )
    return f"Серия {tier} · {score_value}/100. Без публикации"


def recut_source(db, key, hero, folder):
    import metro_pipeline as pipeline
    import mlbb_mode as mode

    if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", key) or hero not in HEROES:
        raise ValueError("invalid source")
    if db.execute(
        "SELECT source FROM rejected_recordings WHERE source=? UNION SELECT source FROM holds WHERE source=?",
        (key, key),
    ).fetchone():
        raise ValueError("blocked")
    path = pipeline.original(key)
    if path.is_file():
        return path
    from yt_dlp import YoutubeDL

    limit = min(2_000_000_000, shutil.disk_usage(folder).free // 5)

    def check(info, *, incomplete=False):
        if not incomplete and (
            info.get("id") != key
            or mode.blocked(info)
            or not mode.recent(info)
            or mode.eligible(info) != hero
        ):
            return "source unavailable"

    def progress(event):
        if event.get("downloaded_bytes", 0) > limit or not room():
            raise ValueError("disk limit")

    with YoutubeDL(
        dict(
            quiet=True,
            noplaylist=True,
            socket_timeout=20,
            retries=1,
            fragment_retries=1,
            skip_unavailable_fragments=False,
            match_filter=check,
            progress_hooks=[progress],
            max_filesize=limit,
            format="bv[height>=1080][height<=1440]+ba/bv[height=720]+ba/b[height>=720]",
            outtmpl=str(folder / "src.%(ext)s"),
        )
    ) as ydl:
        info = ydl.extract_info("https://www.youtube.com/watch?v=" + key, download=True)
    if not info or check(info):
        raise ValueError("source mismatch")
    (path,) = folder.glob("src.*")
    return path


def recut(db, bot, owner):
    row = db.execute(
        "SELECT uid,source,hero,start,end,tier,msg FROM ml_selection JOIN ml_shown USING(uid) WHERE state='recut' LIMIT 1"
    ).fetchone()
    if not row:
        return False
    uid, key, hero, a, b, tier, mid = row
    try:
        if not room():
            raise ValueError("disk")
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            folder = Path(temp)
            src = recut_source(db, key, hero, folder)
            duration = float(mix.probe(src)["format"]["duration"])
            start = max(0, a - 6, b - 55)
            end = min(duration, b + 5, start + 55)
            if end < b - 0.1 or end - start <= b - a + 0.2:
                raise ValueError("no extra footage")
            full, preview = folder / "full.mp4", folder / "preview.mp4"
            if not mix.render(
                src, full, start, end - start, lead_in=4, long_series=True
            ):
                raise ValueError("render")
            if full.stat().st_size > 49_000_000:
                small = folder / "small.mp4"
                mix.join([full], small, flexible=True, long_series=True)
                small.replace(full)
            mix.make_preview(full, preview)
            for p in (full, preview):
                if (
                    not 0 < p.stat().st_size <= 49_000_000
                    or abs(float(mix.probe(p)["format"]["duration"]) - (end - start))
                    > 0.35
                ):
                    raise ValueError("invalid cut")
            if overlaps(db, key, start, end, uid) or db.execute(
                "SELECT 1 FROM ml_selection WHERE source=? AND start=? AND uid!=?",
                (key, start, uid),
            ).fetchone():
                raise ValueError("duplicate")
            caption = f"✂️ Проверка · {hero} · серия {tier}? Добавлено до боя {a-start:.1f} с, после {end-b:.1f} с. Уточни серию."
            with preview.open("rb") as stream:
                bot.api(
                    "editMessageMedia",
                    data=dict(
                        chat_id=owner,
                        message_id=mid,
                        media=json.dumps(
                            dict(
                                type="video",
                                media="attach://clip",
                                caption=caption,
                                supports_streaming=True,
                            )
                        ),
                        reply_markup=json.dumps(review_markup(uid)),
                    ),
                    files={"clip": stream},
                )
            for p, dest in zip((full, preview), files(uid)):
                p.replace(dest)
            with db:
                quality.log_edit(db,uid,"recut",a,b,start,end)
                db.execute(
                    "UPDATE ml_selection SET start=?,end=?,state='review' WHERE uid=?",
                    (start, end, uid),
                )
    except Exception as exc:
        logging.warning("MLBB recut failed %s", type(exc).__name__)
        with db:
            db.execute("UPDATE ml_selection SET state='review' WHERE uid=?", (uid,))
        bot.api(
            "sendMessage",
            json=dict(
                chat_id=owner,
                reply_to_message_id=mid,
                text="Не удалось расширить ролик. Проверь исходник и доступные границы серии.",
            ),
        )
    return True


def deliver(db, bot, owner):
    # Already rendered. Keep space for DB, temporary data and fallback copy.
    if shutil.disk_usage(".").free < 1_000_000_000:
        return False
    row = db.execute(
        """SELECT uid,source,hero,start,end,tier,score,reason,msg FROM ml_selection JOIN ml_shown USING(uid)
       WHERE state='ready' AND tier BETWEEN 3 AND 5 AND msg IS NOT NULL AND source NOT IN (SELECT source FROM rejected_recordings)
       AND source NOT IN (SELECT source FROM holds) ORDER BY stamp LIMIT 1"""
    ).fetchone()
    existing = None
    if row and row[2] in HEROES:
        existing = row[-1]
        row = row[:-1]
    else:
        if db.execute("SELECT 1 FROM video_requests WHERE id=1").fetchone():
            if not remaining(db):
                return False
        elif not bot.available(db):
            return False
        row = choose(db)
        if not row:
            return False
    uid, source, hero, a, b, tier, score_value, reason = row
    full, preview = files(uid)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if existing is None:
            current = db.execute(
                """SELECT source,hero,start,end,tier FROM ml_selection
                WHERE uid=? AND state='ready' AND version=?
                AND uid NOT IN (SELECT uid FROM ml_shown)""",
                (uid, KDA_VERSION),
            ).fetchone()
            if current != (source, hero, a, b, tier):
                return False
            if not personal_series(db, uid, source, a, b, tier):
                db.execute(
                    "UPDATE ml_selection SET state='review',reason='Личная серия не подтверждена' WHERE uid=?",
                    (uid,),
                )
                return False
        prune_overlaps(db)
        if not db.execute(
            "UPDATE ml_selection SET state='sending' WHERE uid=? AND state='ready'",
            (uid,),
        ).rowcount:
            return False
        key = db.execute(
            "INSERT INTO clips(source,features,start,end) VALUES(?,?,?,?)",
            (str(full), json.dumps([(tier - 4) * 0.5, 0, 0, 0]), a, b),
        ).lastrowid
        db.execute("UPDATE ml_selection SET clip_id=? WHERE uid=?", (key, uid))
    title = (
        f"MLBB · {hero} · "
        + {2: "Double Kill", 3: "Triple Kill", 4: "Maniac", 5: "Savage"}[tier]
    )
    keyboard = [
        [
            dict(text=bot.ACTIONS[x], callback_data=f"{x}:{key}")
            for x in ("yes", "no", "why")
        ],
        bots_row(uid),
        bot.choices(key, "new"),
        bot.download_row(key),
    ]
    bot.OUT.mkdir(exist_ok=True)
    dest = bot.OUT / f"{key}.mp4"
    try:
        try:
            os.link(full, dest)
        except OSError:
            shutil.copyfile(full, dest)
        stream = preview.open("rb")
    except OSError:
        with db:
            db.execute("DELETE FROM clips WHERE id=? AND sent=0", (key,))
            db.execute(
                "UPDATE ml_selection SET state='ready',clip_id=NULL WHERE uid=?", (uid,)
            )
        raise
    # After the API call starts a timeout is ambiguous. Never retry blindly.
    started = time.monotonic()
    with stream:
        if existing:
            bot.api(
                "editMessageCaption",
                json=dict(
                    chat_id=owner,
                    message_id=existing,
                    caption=f"{title} • {b-a:.1f} с\n{score_value}/100 · {reason}\nhttps://youtu.be/{source}?t={int(a)}",
                    reply_markup={"inline_keyboard": keyboard},
                ),
            )
            r = {"message_id": existing}
        else:
            r = bot.api(
                "sendVideo",
                files={"video": stream},
                data={
                    "chat_id": owner,
                    "supports_streaming": "true",
                    "caption": f"Превью · файл 1080p ↓\n{title} • {b-a:.1f} с\n{score_value}/100 · {reason}\nhttps://youtu.be/{source}?t={int(a)}",
                    "reply_markup": json.dumps({"inline_keyboard": keyboard}),
                },
            )
    with db:
        db.execute("INSERT INTO video_length VALUES(?,?)", (key, b - a))
        db.execute(
            "INSERT INTO reels(id,msg,state,title) VALUES(?,?,'new',?)",
            (key, r["message_id"], title),
        )
        db.execute("UPDATE clips SET sent=1 WHERE id=?", (key,))
        stamp = time.time()
        db.execute("INSERT INTO deliveries VALUES(?)", (stamp,))
        db.execute("INSERT INTO batches VALUES(?,?,?,NULL,NULL)", (source, stamp, key))
        db.execute("UPDATE ml_selection SET state='sent' WHERE uid=?", (uid,))
    if not existing:
        measured(db, "Telegram", started)
    full.unlink(missing_ok=True)
    preview.unlink(missing_ok=True)
    return True
