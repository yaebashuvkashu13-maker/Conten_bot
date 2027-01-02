"""Private throughput report and shadow portrait/skill matching. No send decisions."""
import datetime as dt
import json
import logging

import cv2
import numpy as np


# Relative centres in the normalized gameplay frame, not the vertical export.
# The first crop is the attacker on the left of the banner.
SLOTS = {
    "live": ((.375,.22),(.745,.91),(.79,.74),(.89,.64)),
    "replay": ((.375,.22),(.40,.946),(.45,.946),(.50,.946)),
}


def features(frame):
    h,w = frame.shape[:2]
    result = {}
    for layout, centres in SLOTS.items():
        patches = []
        for i,(x,y) in enumerate(centres):
            cx,cy = int(x*w),int(y*h)
            r = int(w * (.018 if i == 0 or layout == "replay" else .029))
            patch = frame[cy-r:cy+r,cx-r:cx+r]
            patches.append(cv2.resize(patch,(10,10),interpolation=cv2.INTER_AREA))
        result[layout] = np.stack(patches)
    return result


def signature(samples, layout):
    # Reject flat or moving backgrounds. Require a stable portrait and two skills.
    if len(samples) < 2:
        return None
    data = np.stack([s[layout] for s in samples]).astype(np.float32)
    center = np.median(data, axis=0)
    stable = (np.abs(data-center).mean(axis=(2,3,4)) < 18).sum(axis=0) >= 2
    stable &= center.std(axis=(1,2)).mean(axis=1) > 16
    if not stable[0] or stable[1:].sum() < 2:
        return None
    center[~stable] = 0
    return center.astype(np.uint8)


def compare(current, ref):
    def norm(a):
        v = a.astype(np.float32)
        v -= v.mean(axis=(1,2),keepdims=True)
        v = v.reshape(4,-1)
        return v / np.maximum(1,np.linalg.norm(v,axis=1,keepdims=True))
    scores = (norm(current)*norm(ref)).sum(axis=1)
    if sum(scores[1:] >= .76) < 2:
        return "unknown"
    return "match" if scores[0] >= .78 else "different" if scores[0] < .35 else "unknown"


def shadow(db, key, hero, samples, evidence):
    """Use only other recordings with proven KDA as paired visual references."""
    try:
        layouts = [evidence.layout] if evidence.layout in SLOTS else SLOTS
        votes = set()
        saved = {}
        for layout in layouts:
            sig = signature(samples,layout)
            if sig is None:
                continue
            refs = db.execute("""SELECT e.details FROM ml_selection s JOIN ml_evidence e
                ON e.source=s.source AND e.event BETWEEN s.start AND s.end
                WHERE s.hero=? AND s.source<>? AND s.state IN ('ready','sent')
                AND s.source NOT IN (SELECT source FROM ml_wrong_hero)
                AND json_extract(e.details,'$.uid')=s.uid
                AND json_extract(e.details,'$.state')='ready'
                AND json_extract(e.details,'$.visual.ref') IS NOT NULL
                ORDER BY s.created DESC LIMIT 20""",(hero,key))
            profiles = [json.loads(raw)["visual"] for raw, in refs]
            profiles.extend(json.loads(raw) for raw, in db.execute("""
                SELECT result FROM ml_visual_archive JOIN ml_selection USING(uid)
                WHERE hero=? AND source<>? AND state IN ('ready','sent')
                AND source NOT IN (SELECT source FROM ml_wrong_hero)
                AND json_extract(result,'$.ref') IS NOT NULL LIMIT 20""",(hero,key)))
            for visual in profiles:
                if visual["layout"] == layout:
                    ref = np.frombuffer(bytes.fromhex(visual["ref"]),np.uint8).reshape(sig.shape)
                    votes.add(compare(sig,ref))
            if evidence.state == "ready" and evidence.layout == layout:
                saved = dict(layout=layout,ref=sig.tobytes().hex())
        votes.discard("unknown")
        return dict(saved, vote=votes.pop() if len(votes)==1 else "unknown")
    except Exception as exc:
        logging.warning("Hero shadow unavailable %s",type(exc).__name__)
        return {"vote":"unknown"}


def readability(reads):
    if not reads:
        return 0
    return max(sum(row.get(name) is not None for row in reads) for name in SLOTS)/len(reads)


def report(db, now, available, target):
    start = now.replace(hour=23,minute=0,second=0,microsecond=0)
    if now < start:
        start -= dt.timedelta(days=1)
    end = start + dt.timedelta(hours=10)
    rows = db.execute("""SELECT json_extract(details,'$.state'),json_extract(details,'$.visual.vote')
        FROM ml_evidence WHERE json_valid(details) AND json_extract(details,'$.checked') BETWEEN ? AND ?""",
        (start.timestamp(),min(end,now).timestamp())).fetchall()
    made = sum(state=="ready" for state,_ in rows)
    both = sum(state=="ready" and vote=="match" for state,vote in rows)
    compared = sum(state=="ready" and vote in ("match","different") for state,vote in rows)
    line = f"Ночь с {start:%d.%m} 23:00 МСК · проверено {len(rows)}, подготовлено {made}."
    if now < end and target>available:
        rate = (target-available)*3600/(end-now).total_seconds()
        line += f" К 09:00 нужно ещё {target-available} ({rate:.1f}/ч)."
    scanned, matched = db.execute("""SELECT count(*),sum(json_extract(result,'$.vote')='match')
        FROM ml_visual_archive JOIN ml_selection USING(uid) WHERE state='review'
        AND json_extract(result,'$.vote') IN ('match','different','unknown')""").fetchone()
    line += f"\nАрхив спорных · проверено {scanned}, совпадений {matched or 0}."
    return line + f"\nПортрет и навыки · совпало с KDA {both} из {compared} сравнений."


def archived_samples(path, position):
    """Sample just the banner from a vertical master. Exclude captions in padding."""
    import subprocess
    data = subprocess.check_output([
        'ffmpeg','-nostdin','-v','error','-threads','1','-filter_threads','1',
        '-ss',str(position),'-i',str(path),'-an','-vf','fps=3,scale=720:1280',
        '-frames:v','3','-pix_fmt','bgr24','-f','rawvideo','-'
    ], stderr=subprocess.DEVNULL,timeout=12)
    frames = np.frombuffer(data,np.uint8).reshape(-1,1280,720,3)
    if len(frames)<2:
        return []
    active = np.flatnonzero(frames[:,370:910].mean(axis=(0,2,3))>18)
    if not len(active) or not 270<=active[-1]-active[0]<=490:
        return []
    return [features(f[370+active[0]:371+active[-1]]) for f in frames]


def backfill(db, ready):
    """One old master per analysis turn. Never rewrite historical evidence."""
    from pathlib import Path
    from types import SimpleNamespace
    row = db.execute("""SELECT s.uid,s.source,s.hero,s.start,s.end,s.tier,s.clip_id,
        s.state,e.event,json_extract(e.details,'$.layout')
        FROM ml_selection s JOIN ml_evidence e ON s.source=e.source
        AND e.event BETWEEN s.start AND s.end AND s.tier=e.tier
        WHERE s.state IN ('review','ready','sent') AND (s.state='review' OR s.version=?)
        AND s.uid NOT IN (SELECT uid FROM ml_visual_archive)
        AND json_valid(e.details) AND json_extract(e.details,'$.uid')=s.uid
        AND json_extract(e.details,'$.visual') IS NULL
        AND s.source NOT IN (SELECT source FROM ml_wrong_hero)
        ORDER BY s.state='review',s.created DESC LIMIT 1""",(ready.KDA_VERSION,)).fetchone()
    if not row:
        return
    uid,key,hero,a,b,tier,clip,state,event,layout = row
    path = Path('social-review')/f'{clip}.mp4' if state=='sent' else ready.files(uid)[0]
    result = {"vote":"missing"}
    if path.is_file():
        try:
            proven = state!='review' and ready.personal_series(db,uid,key,a,b,tier)
            evidence = SimpleNamespace(state='ready' if proven else 'review',layout=layout)
            result = shadow(db,key,hero,archived_samples(path,event-a),evidence)
        except Exception as exc:
            logging.warning('Archived visual check %s',type(exc).__name__)
            result = {"vote":"error"}
    with db:
        db.execute("INSERT OR IGNORE INTO ml_visual_archive VALUES(?,?)",(uid,json.dumps(result)))
