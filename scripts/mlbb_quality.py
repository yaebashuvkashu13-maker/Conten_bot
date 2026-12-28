"""Owner feedback and bounded timing changes for new MLBB cuts."""
import statistics
import time

import cv2
import numpy as np


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ml_cut_plan(
            uid TEXT PRIMARY KEY, method TEXT, first REAL, last REAL,
            original_a REAL, original_b REAL, planned_a REAL, planned_b REAL,
            samples INTEGER, created REAL);
        CREATE TABLE IF NOT EXISTS ml_edit_log(
            uid TEXT, stamp REAL, action TEXT, old_a REAL, old_b REAL, a REAL, b REAL);
        CREATE INDEX IF NOT EXISTS ml_edit_uid ON ml_edit_log(uid);
        CREATE TABLE IF NOT EXISTS ml_wrong_hero(
            uid TEXT PRIMARY KEY,source TEXT,hero TEXT,stamp REAL);
        CREATE INDEX IF NOT EXISTS ml_wrong_source ON ml_wrong_hero(source);
        CREATE TABLE IF NOT EXISTS ml_sequence(uid TEXT PRIMARY KEY, bits BLOB);
    """)


def sparse_start(ts, reads, motion, event, tier, earliest, hits):
    """Bracket the first kill using a stable pre-kill and post-kill KDA.
    Only for review. A missed intermediate reading cannot confirm a kill.
    """
    estimates = []
    for mode in ("live", "replay"):
        stable = []
        prev = None
        for t, d, m in zip(ts, reads, motion):
            if not earliest - 4 <= t <= event + 2.5:
                continue
            if m > 50:
                stable.clear()
                prev = None
            value = d.get(mode)
            if value and value == prev and stable and stable[-1][1] == value:
                stable[-1][2] = t
            elif value and value == prev:
                stable.append([t - 0.5, value, t])
            prev = value
        if not stable:
            continue
        last_t, (kills, deaths, assists), end = stable[-1]
        if end < event or not event - 2 <= last_t <= event + 1.5:
            continue
        for i in range(len(stable)-2, -1, -1):
            t, (k, d, h), until = stable[i]
            if k + tier != kills or d != deaths or h > assists:
                continue
            seq = stable[i:]
            if any(y[0]-x[2] > 3 or y[1][1] != d or not 1 <= y[1][0]-x[1][0] <= 2
                   or y[1][2] < x[1][2] for x,y in zip(seq,seq[1:])):
                break
            if any(earliest <= at < until and 2 <= n < tier for at,n in hits):
                break
            if until > earliest:
                estimates.append(until)
            break
    if len(estimates)==1:
        return estimates[0], "границы KDA"


def quiet_lead(ts, motion, hits, first, event):
    """Remove only a quiet prefix, never skip an earlier burst or banner."""
    block = [(t,m) for t,m in zip(ts,motion) if first-4 <= t <= event]
    if len(block) < 14:
        return
    for i, (t,m) in enumerate(block):
        if m < 7:
            continue
        if i < 10 or t > event - 3:
            return
        if m > 50 or sum(11 <= v <= 50 for _,v in block[i:i+5]) < 3:
            return
        if any(first-4 <= at <= t for at,_ in hits):
            return
        # A visual cue is weaker than OCR. Keep 4 s before activity, save at most 10 s.
        return min(first+10,t), "после затишья"


def history(db, method):
    # Compare final accepted boundaries with the *unadapted* automatic plan.
    # Unedited approvals are zero feedback, successive edits count as a single vote.
    return db.execute("""
        SELECT s.start-p.original_a, s.end-p.original_b
        FROM ml_cut_plan p JOIN ml_selection s USING(uid)
        JOIN vk_queue v ON v.id=s.clip_id
        WHERE p.method=? AND s.state='sent'
        AND NOT EXISTS (SELECT 1 FROM ml_edit_log e WHERE e.uid=p.uid AND e.action='recut')
        ORDER BY v.approved DESC LIMIT 50
    """, (method,)).fetchall()


def adjust(db, method, a, b, first, last, limit):
    rows = history(db, method)
    if len(rows) < 12:
        return a,b,len(rows)
    da,dbound = (statistics.median(c) for c in zip(*rows))
    # Do not learn to advance a speculative start or end before the last kill.
    later = min(1.5, max(0, first - a - 2.5)) if method=="KDA" else 0
    start = max(0, a + max(-2, min(later, da)))
    finish = min(limit, max(last+3, b+max(-2, min(2, dbound))))
    if not 12.4 <= finish-start <= 55:
        return a,b,len(rows)
    return start,finish,len(rows)


def log_edit(db, uid, action, old_a, old_b, a, b):
    db.execute("INSERT INTO ml_edit_log VALUES(?,?,?,?,?,?,?)",
               (uid,time.time(),action,old_a,old_b,a,b))


def summary(db):
    since = time.time()-30*86400
    total, edits = db.execute("""
        SELECT count(*),coalesce(sum(EXISTS(SELECT 1 FROM ml_edit_log e WHERE e.uid=p.uid)),0)
        FROM ml_cut_plan p JOIN ml_selection s USING(uid)
        JOIN vk_queue v ON v.id=s.clip_id WHERE v.approved>=?
    """,(since,)).fetchone()
    text = "Монтаж новых нарезок · 30 дней"
    if total:
        text += f"\nОдобрено без перемонтажа {total-edits}/{total} ({(total-edits)/total:.0%})"
    else:
        text += "\nЖду одобрения новых нарезок"
    n,avg = db.execute("""SELECT count(*),avg(a-old_a) FROM ml_edit_log
                       WHERE stamp>=? AND action='early'""",(since,)).fetchone()
    if n:
        text += f"\nСокращений начала {n}, в среднем на {avg:.1f} с"
    return text


def sequence(times, thumbs, a, b):
    # At 2 fps, under 1 KB per clip. Reuse central gameplay crops already decoded.
    frames = [cv2.resize(f,(9,8),interpolation=cv2.INTER_AREA)
              for t,f in zip(times,thumbs) if a <= t < b]
    if len(frames) < 11:
        return b""
    grid = np.stack(frames)
    return np.packbits(grid[:,:,1:] > grid[:,:,:-1]).tobytes()


_POPCOUNT = np.unpackbits(np.arange(256,dtype=np.uint8)[:,None], axis=1).sum(axis=1,dtype=np.uint8)


def moving_match(bits, old):
    """Match contiguous runs at arbitrary offsets, not just at the kill banner."""
    left = np.frombuffer(bits,np.uint8).reshape(-1,8)
    right = np.frombuffer(old,np.uint8).reshape(-1,8)
    if min(len(left),len(right)) < 11:
        return False
    if any(_POPCOUNT[v ^ v[0]].sum(axis=1).max() < 8 for v in (left,right)):
        return False
    distances = _POPCOUNT[left[:,None,:] ^ right[None,:,:]].sum(axis=2,dtype=np.uint8)

    def totals(arr, size):
        # Each valid cell is a diagonal sum for the next size samples at 2 fps.
        return cv2.filter2D(
            arr, cv2.CV_32F, np.eye(size,dtype=np.float32), anchor=(0,0),
            borderType=cv2.BORDER_CONSTANT)[:len(arr)-size+1,:arr.shape[1]-size+1]

    # Never match a static scoreboard or repeated HUD alone.
    for i,j in zip(*np.where(totals((distances<=8).astype(np.uint8),11)>=8.9)):
        diff = _POPCOUNT[left[i:i+11] ^ left[i]].sum(axis=1)
        if (diff>=16).sum()>=4:
            return True

    if min(len(left),len(right)) < 21:
        return False
    # Sub-frame timing jitter: allow the same neighbouring half-second to either
    # side for a whole 10-second run. Require distinctive temporal alignment.
    for d in (distances,distances.T):
        near = np.minimum(d[:,:-1],d[:,1:])
        candidates = totals(near,20) < 20*23.5
        for i,j in zip(*np.where(candidates)):
            square = d[i:i+20,j:j+21]
            aligned = near[i:i+20,j:j+20].diagonal()
            if (np.count_nonzero(aligned <= 15) >= 3 and
                    square.mean() - aligned.mean() > 7 and
                    max(aligned[:10].mean(),aligned[10:].mean()) < 26):
                return True
    return False


def duplicate(db, bits):
    if not bits:
        return False
    for (old,) in db.execute("""SELECT bits FROM ml_sequence JOIN ml_selection USING(uid)
                              WHERE state NOT IN ('invalid','filtered') ORDER BY ml_sequence.rowid DESC LIMIT 800"""):
        if moving_match(bits,old):
            return True
    return False


def source_bias(db):
    """Bound the influence of prior decisions. Authors without evidence stay neutral."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ml_market'").fetchone():
        return {}
    rows = db.execute("""
        WITH votes AS (
            SELECT lower(m.author) author, count(*) n, count(v.id) yes
            FROM ml_selection s JOIN ml_market m ON m.id=s.source
            LEFT JOIN reels r ON r.id=s.clip_id LEFT JOIN vk_queue v ON v.id=s.clip_id
            WHERE s.created>=? AND m.author!=''
            AND (v.id IS NOT NULL OR r.state='skip' OR s.state='rejected')
            GROUP BY lower(m.author) HAVING count(*)>=5
        )
        SELECT s.uid,n,yes FROM ml_selection s JOIN ml_market m ON m.id=s.source
        JOIN votes ON votes.author=lower(m.author) WHERE s.state IN ('ready','review')
        """, (time.time()-30*86400,))
    return {uid: 6*(2*yes-n)/(n+8) for uid,n,yes in rows}
