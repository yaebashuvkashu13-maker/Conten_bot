"""Public RSS only. No account data, no trading calls."""

import email.utils, hashlib, http.client, json, re, time
from pathlib import Path
from xml.etree import ElementTree as ET

PATH = Path("/run/arvi-news/feed.json")
FEEDS = {
    "ФРС": ("www.federalreserve.gov", "/feeds/press_monetary.xml"),
    "CoinDesk": ("www.coindesk.com", "/arc/outboundfeeds/rss/"),
    "Cointelegraph": ("cointelegraph.com", "/rss"),
}


def category(source, title):
    s = title.lower()
    if source == "ФРС":
        return "ФРС: протокол" if "minutes" in s else "ФРС: релиз"
    if re.search(r"\b(fed|fomc|cpi|payrolls|inflation)\b", s):
        return "Макро"
    if not re.search(r"\b(bitcoin|btc)\b", s):
        return
    for pattern, label in [
        ("etfs?|inflows?|outflows?", "BTC фонды"),
        ("hack|exploit|breach", "BTC безопасность"),
        ("sec|regulation|ban|court", "BTC регулирование"),
    ]:
        if re.search(r"\b(" + pattern + r")\b", s):
            return label
    return "BTC обзор"


def parse(source, data, now):
    if len(data) > 2000000 or b"<!DOCTYPE" in data.upper() or b"\x00" in data:
        raise ValueError()
    items = ET.fromstring(data).findall("./channel/item")
    if not items:
        raise ValueError()
    valid = 0
    events = []
    for item in items[:150]:
        title = " ".join((item.findtext("title") or "").split())[:220]
        try:
            dt = email.utils.parsedate_to_datetime(item.findtext("pubDate") or "")
            if not dt.tzinfo and item.findtext("pubDate").endswith("-0000"):
                from datetime import timezone
                dt = dt.replace(tzinfo=timezone.utc)
            if not dt.tzinfo or not title:
                continue
            pub = dt.timestamp()
        except (ValueError, TypeError, OverflowError):
            continue
        valid += 1
        topic = category(source, title)
        if topic and 0 <= now - pub <= 86400:
            key = hashlib.sha256(
                (item.findtext("guid") or item.findtext("link") or title).encode()
            ).hexdigest()
            events.append(
                dict(id=key, source=source, title=title, topic=topic, pub=pub, seen=now)
            )
    if not valid:
        raise ValueError()
    return events


def fetch(source):
    host, path = FEEDS[source]
    c = http.client.HTTPSConnection(host, timeout=6)
    try:
        c.request("GET", path, headers={"User-Agent": "ArviMarketResearch/1.0 RSS"})
        r = c.getresponse()
        if r.status != 200:
            raise ValueError(r.status)
        data = r.read(2000001)
        return parse(source, data, time.time())
    finally:
        c.close()


def load(path=PATH):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return dict(ok={}, events=[])


def poll(state, source, items, now):
    first = source not in state["ok"]
    state["ok"][source] = now
    events = {e["id"]: e for e in state["events"] if now - e["seen"] < 86400}
    for e in items:
        e["fresh"] = not first and 0 <= e["seen"] - e["pub"] <= 300
        events.setdefault(e["id"], e)
    state["events"] = sorted(events.values(), key=lambda e: e["seen"])[-500:]


def context(state, t):
    for e in reversed(state["events"]):
        if e["fresh"] and 0 <= t - e["seen"] <= 900:
            return e["topic"]
    count = sum(0 <= t - x < 240 for x in state["ok"].values())
    return "тишина" if count == len(FEEDS) else "неполные данные"


def run():
    state = load()
    while True:
        for source in FEEDS:
            try:
                poll(state, source, fetch(source), time.time())
            except Exception as exc:
                print(source, type(exc).__name__, flush=True)
                continue
            tmp = PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(PATH)
        time.sleep(90)


if __name__ == "__main__":
    run()
