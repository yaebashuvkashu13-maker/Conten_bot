"""Supervisor for the Metro worker. Telegram polling stays in the parent."""

import json
import logging
import os
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

STATS = "📊 Статистика"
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
                "reply_markup": {"remove_keyboard": True} if os.getenv("HIGHLIGHT_GAME")=="mlbb" else {
                    "keyboard": [[{"text": button}], [{"text": STATS}]],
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


def tick():
    if time.monotonic() - last_poll > 300:
        raise RuntimeError("Telegram polling stalled")
    notify()
