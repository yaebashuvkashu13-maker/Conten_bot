"""Supervisor for the Metro worker. Telegram polling stays in the parent."""

import fcntl
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

BUTTON = "🔄 Возобновить"
RUNNING = "🟢 Поиск запущен · Перезапустить"
REQUEST = threading.Event()
last_poll = time.monotonic()


def pulse():
    global last_poll
    last_poll = time.monotonic()


def notify():
    address = os.getenv("NOTIFY_SOCKET")
    if address:
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(3)
            sock.sendto(b"WATCHDOG=1", address)


def protect_delivery():
    # Keep the lock until this one-cycle worker exits after committing delivery.
    global delivery_lock
    if os.getenv("METRO_PROGRESS"):
        delivery_lock = open(os.environ["METRO_PROGRESS"] + ".lock", "a")
        fcntl.flock(delivery_lock, fcntl.LOCK_EX)


def progress(stage, source=""):
    file = os.getenv("METRO_PROGRESS")
    if file:
        path = Path(file)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps([time.monotonic(), stage, source]))
        tmp.replace(path)


def request(update, owner):
    msg = update.get("message", {})
    return (
        msg.get("from", {}).get("id") == owner
        and msg.get("chat", {}).get("id") == owner
        and msg.get("chat", {}).get("type") == "private"
        and msg.get("text") in (BUTTON, RUNNING, "/resume")
        and abs(time.time() - msg.get("date", 0)) < 180
    )


def send(api, owner, text, button=BUTTON):
    try:
        api(
            "sendMessage",
            json={
                "chat_id": owner,
                "text": text,
                "reply_markup": {
                    "keyboard": [[{"text": button}]],
                    "resize_keyboard": True,
                    "is_persistent": True,
                },
            },
        )
    except Exception as exc:
        logging.warning("Control notification failed: %s", type(exc).__name__)


def timeout(stage):
    return {"search": 300, "download": 600, "analysis": 1500, "delivery": 240}.get(
        stage, 300
    )


def stop(proc):
    # The entire session belongs to this single worker, including FFmpeg.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def run_once(script, db, started=None):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "progress"
        env = dict(os.environ, METRO_PROGRESS=str(path), TMPDIR=folder)
        env.pop("NOTIFY_SOCKET", None)
        proc = subprocess.Popen(
            [sys.executable, script, "--worker"], env=env, start_new_session=True
        )
        logging.info("Metro worker started")
        if started:
            started()
        last, stage, source = time.monotonic(), "startup", ""
        while proc.poll() is None:
            tick()
            if path.exists():
                last, stage, source = json.loads(path.read_text())
            if time.monotonic() - last > timeout(stage):
                logging.warning("Worker timeout during %s", stage)
                stop(proc)
                if source:
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO cooldown VALUES(?,?)",
                            (source, time.time() + 7200),
                        )
                return "timeout"
            if REQUEST.is_set():
                with open(str(path) + ".lock", "a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        stop(proc)
                        return "manual"
            time.sleep(1)
        return "error" if proc.returncode else "done"


def tick():
    if time.monotonic() - last_poll > 300:
        raise RuntimeError("Telegram polling stalled")
    notify()


def next_delay(db, now):
    interval = max(300, int(os.getenv("INTERVAL", "3600")))
    _, last = db.execute(
        "SELECT COUNT(*),MAX(stamp) FROM deliveries WHERE stamp>?", (now - 86400,)
    ).fetchone()
    if last and now - last < interval:
        return interval
    pending = db.execute(
        "SELECT 1 FROM pending GROUP BY source HAVING count(*)=3"
    ).fetchone()
    return min(interval, 900 if pending else 1800)


def supervise(script, db, api, owner, poll):
    pulse()
    threading.Thread(target=poll, args=(owner,), daemon=True).start()
    send(
        api,
        owner,
        "Metro Royale запущен. Кнопка возобновляет поиск и сохраняет очередь.",
    )
    failures = 0
    while True:
        manual = REQUEST.is_set()
        REQUEST.clear()
        started = None
        if manual:

            def started():
                send(api, owner, "✅ Поиск запущен. Оценки сохранены.", RUNNING)

        result = run_once(script, db, started)
        if result == "manual":
            continue
        if result == "done":
            failures = 0
            delay = next_delay(db, time.time())
            if manual:
                send(
                    api,
                    owner,
                    f"Цикл завершён. Следующий поиск через {delay // 60} мин.",
                )
            logging.info("Next cycle in %d seconds", delay)
        else:
            failures += 1
            delay = min(1800, 30 * 2 ** min(6, failures - 1))
            if failures in (1, 5):
                send(api, owner, f"Обработка прервалась. Повтор через {delay} с.")
        until = time.monotonic() + delay
        while time.monotonic() < until and not REQUEST.is_set():
            tick()
            REQUEST.wait(3)
