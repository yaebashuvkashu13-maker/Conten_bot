"""One private Telegram chat, one worker. Run from the repository root."""
import argparse
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import requests
from yt_dlp import YoutubeDL
from pubg_fight_segment import _score_pcm, _gunfire_active_flags

from metro_visual import visual_candidates

DB = "metro-visual.sqlite3"
ACTIONS = {"yes": "👍", "no": "👎", "late": "Начать раньше",
           "early": "Сократить начало", "tail": "Продлить конец", "short": "Сократить конец"}


REASONS = {"run": "Беготня", "loot": "Лут без боя", "nokill": "Без убийства",
           "npc": "Бот или босс", "menu": "Меню"}
ACTIONS.update(REASONS)


def connect():
    db = sqlite3.connect(DB, timeout=15)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS clips(id INTEGER PRIMARY KEY, source TEXT UNIQUE,
        features TEXT, start REAL, end REAL, vote INTEGER DEFAULT 0,
        pre INTEGER DEFAULT 0, post INTEGER DEFAULT 0, sent INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS rejection_reasons(
        clip INTEGER, reason TEXT, PRIMARY KEY(clip,reason));
    CREATE TABLE IF NOT EXISTS empty(source TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS cursor_state(id INTEGER PRIMARY KEY, offset INTEGER);
    INSERT OR IGNORE INTO cursor_state VALUES(1,0);
    """)
    return db


def profile(db):
    weights = np.zeros(4)
    for data, vote in db.execute("SELECT features,vote FROM clips WHERE sent AND vote!=0 ORDER BY id"):
        x = np.array(json.loads(data))
        weights += .45 * vote * x / (1 + np.exp(np.clip(vote * (weights @ x), -30, 30)))
    a, b = db.execute("SELECT total(pre),total(post) FROM clips WHERE sent").fetchone()
    return weights, float(np.clip(.8 + .4*a, .2, 3)), float(np.clip(3 + .5*b, 1, 6))


def choose(pcm, settings):
    weights, pre, post = settings
    rate = 11025
    duration = len(pcm)/rate
    rows = []
    for i in range(0, len(pcm)-rate+1, rate):
        gun, burst, rms = _score_pcm(pcm[i:i+rate])
        rows.append(dict(gun=gun, burst=burst, rms=rms))
    hot = [i for i, flag in enumerate(_gunfire_active_flags(rows, 0))
           if flag and rows[i]["burst"] >= 3]
    groups = []
    for i in hot:
        if not groups or i-groups[-1][-1] > 2 or i-groups[-1][0] >= 12:
            groups.append([])
        groups[-1].append(i)
    candidates = []
    for group in groups:
        span = group[-1]-group[0]+1
        if len(group) < 3 or span < 5:
            continue
        gun, burst, rms = np.mean([[rows[i][k] for k in ("gun","burst","rms")]
                                   for i in group], axis=0)
        if gun < .055 or burst < 4.8:
            continue
        x = np.minimum([gun/.15, burst/12, rms/.12, span/12], 1.) - .5
        score = (weights + [.8,.5,.1,.3]) @ x + .4*len(group)/span
        candidates.append((score, max(0., group[0]-pre),
                           min(duration, group[-1]+1+post), x.tolist()))
    return max(candidates, default=None)


def extract(path, output, settings):
    base = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
    raw = subprocess.check_output(base + ["-i", str(path), "-vn", "-ac", "1",
        "-ar", "11025", "-f", "s16le", "-"], timeout=300)
    best = max(visual_candidates(path, np.frombuffer(raw, dtype="<i2"), settings), default=None)
    if best and best[2]-best[1] < 12:
        return None
    if best:
        _, start, end, _ = best
        subprocess.run(base + ["-ss", str(start), "-i", str(path), "-t", str(end-start),
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", "-preset", "veryfast", "-maxrate", "8M",
            "-bufsize", "12M", "-c:a", "aac", "-movflags", "+faststart", str(output)],
            check=True, timeout=180)
    return best


def api(method, **kwargs):
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/{method}"
    response = requests.post(url, timeout=90, **kwargs)
    if not response.ok:
        raise RuntimeError(f"Telegram {method} HTTP {response.status_code}")
    return response.json()["result"]


def feedback(db, update, owner):
    q = update.get("callback_query", {})
    msg = q.get("message", {})
    match = re.fullmatch(r"([a-z]+):(\d{1,15})", q.get("data",""))
    accepted = False
    with db:
        if (match and q["from"]["id"] == owner and msg["chat"]["id"] == owner
                and match[1] in ACTIONS):
            action = match[1]
            reason = action if action in REASONS else None
            if reason:
                action = "no"
            field, value = {"yes": ("vote",1), "no": ("vote",-1),
                "late": ("pre",1), "early": ("pre",-1),
                "tail": ("post",1), "short": ("post",-1)}[action]
            accepted = db.execute(f"UPDATE clips SET {field}=? WHERE id=?",
                                  (value, int(match[2]))).rowcount == 1
            if accepted and reason:
                db.execute("INSERT OR IGNORE INTO rejection_reasons VALUES(?,?)",
                           (int(match[2]), reason))
            elif accepted and action == "yes":
                db.execute("DELETE FROM rejection_reasons WHERE clip=?", (int(match[2]),))
        db.execute("UPDATE cursor_state SET offset=?", (update["update_id"]+1,))
    return accepted


def poll(owner):
    db = connect()
    while True:
        try:
            offset = db.execute("SELECT offset FROM cursor_state").fetchone()[0]
            for update in api("getUpdates", json={"offset":offset,"timeout":25,
                                                  "allowed_updates":["callback_query"]}):
                ok = feedback(db, update, owner)
                if "callback_query" in update:
                    api("answerCallbackQuery", json={"callback_query_id":update["callback_query"]["id"],
                        "text":"Учту в следующих клипах" if ok else "Недоступно"})
        except Exception as exc:
            logging.warning("Telegram polling: %s", type(exc).__name__)
            time.sleep(10)


def process(db, source, owner, folder):
    url = "https://www.youtube.com/watch?v=" + source
    with YoutubeDL({"outtmpl":str(folder/"src.%(ext)s"), "noplaylist":True,
                    "format":"bv[height<=720]+ba/b[height<=720]", "quiet":True,
                    "match_filter":limit}) as ydl:
        ydl.extract_info(url, download=True)
    inputs = list(folder.glob("src.*"))
    if len(inputs) != 1:
        return False
    output = folder/"clip.mp4"
    best = extract(inputs[0], output, profile(db))
    if not best:
        with db:
            db.execute("INSERT OR IGNORE INTO empty VALUES(?)", (source,))
        return False
    _, start, end, x = best
    with db:
        key = db.execute("INSERT OR REPLACE INTO clips(source,features,start,end) VALUES(?,?,?,?)",
                         (source,json.dumps(x),start,end)).lastrowid
    buttons = [{"text":label,"callback_data":f"{action}:{key}"} for action,label in ACTIONS.items()]
    keyboard = {"inline_keyboard":[buttons[i:i+2] for i in range(0,len(buttons),2)]}
    with output.open("rb") as stream:
        api("sendVideo", files={"video":stream}, data={"chat_id":owner,
            "caption":f"PUBG • {end-start:.1f} с\n{url}&t={int(start)}s",
            "reply_markup":json.dumps(keyboard)})
    with db:
        db.execute("UPDATE clips SET sent=1 WHERE id=?", (key,))
    return True


def limit(info, *, incomplete=False):
    if incomplete is not True and (info.get("is_live") or not 30 <= (info.get("duration") or 0) <= 1800):
        return "Только записи от 30 секунд до 30 минут"


def cycle(db, owner):
    query = os.getenv("PUBG_QUERY","PUBG Mobile Metro Royale gameplay no commentary")
    with YoutubeDL({"extract_flat":True,"quiet":True}) as ydl:
        entries = ydl.extract_info("ytsearch30:"+query, download=False)["entries"]
    attempts = 0
    entries = [e for e in entries if e]
    if entries:
        shift = (int(time.time() // 3600) * 4) % len(entries)
        entries = entries[shift:] + entries[:shift]
    for entry in entries:
        if not entry or not re.fullmatch(r"[\w-]{11}",entry.get("id","")):
            continue
        source = entry["id"]
        if db.execute("SELECT source FROM clips WHERE sent AND source=? UNION SELECT source FROM empty WHERE source=?",
                      (source,source)).fetchone():
            continue
        if not 30 <= (entry.get("duration") or 60) <= 1800:
            continue
        try:
            with tempfile.TemporaryDirectory() as tmp:
                if process(db, source, owner, Path(tmp)):
                    return
        except Exception as exc:
            logging.warning("%s: %s", source, type(exc).__name__)
        attempts += 1
        if attempts >= 4:
            break


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", type=Path)
    args = parser.parse_args()
    db = connect()
    if args.local:
        target = args.local.with_suffix(".highlight.mp4")
        if target.exists():
            parser.error(f"Уже существует {target}")
        print(target if extract(args.local,target,profile(db)) else "Нет подходящей перестрелки")
        return
    owner = int(os.environ["OWNER_ID"])
    api("getMe")
    threading.Thread(target=poll,args=(owner,),daemon=True).start()
    while True:
        try:
            cycle(db, owner)
        except Exception as exc:
            logging.warning("Search: %s", type(exc).__name__)
        time.sleep(3600)


if __name__ == "__main__":
    main()
