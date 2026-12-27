import learner
import os, sqlite3, datetime as dt, json, http.client, sys
from pathlib import Path
from paper import MSK, MODELS


def report(db, day):
    start = dt.datetime.combine(day, dt.time(), MSK).timestamp()
    bounds = (start, start + 86400)
    count, spread = db.execute(
        "select count(*),avg((ask/bid-1)*100) from quotes where t>=? and t<?", bounds
    ).fetchone()
    lines = [f"Neo Bitcoin · симуляция · {day:%d.%m} МСК", f"Снимков стакана {count:,}"]
    if count:
        lines.append(f"Средний спред {spread:.4f}%")
    for venue, diff in db.execute(
        "select venue,avg((local/mid-1)*100) from refs where t>=? and t<? group by venue",
        bounds,
    ):
        lines.append(
            f"Отклонение от {venue} {'USD' if venue=='Kraken' else 'USDT'} {diff:+.3f}%"
        )
    lines.append(learner.status(db))
    for name in MODELS:
        row = db.execute(
            "select equity,dd from marks where day=? and name=?", (str(day), name)
        ).fetchone()
        if not row:
            continue
        n, w, p, g = db.execute(
            "select count(*),sum(pnl>0),sum(pnl),sum(reason='gap') from trades where name=? and end>=? and end<?",
            (name, *bounds),
        ).fetchone()
        lines.append(
            f"\n{name} · {row[0]:.2f} ₽ с учётом открытых позиций\nЗакрыто {n}, в плюс {w or 0} · итог закрытых {p or 0:+.2f} ₽\nПросадка {row[1]:.2f} ₽ · выходов после разрыва данных {g or 0}"
        )
    lines.append(
        "\nПо 10 000 ₽ без плеча. Спред и модельное проскальзывание учтены. Без переноса, валютной переоценки и налогов. Реальных сделок нет."
    )
    return "\n".join(lines)


def main():
    db = sqlite3.connect("file:/var/lib/arvi-paper/paper.db?mode=ro", uri=True)
    today = dt.datetime.now(MSK).date()
    preview = "--preview" in sys.argv
    day = today if preview else today - dt.timedelta(days=1)
    text = report(db, day)
    if preview:
        print("preview", len(text))
        return
    marker = Path("last-report")
    if marker.exists() and marker.read_text() == str(day):
        return
    cred = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (cred / "bot").read_text().strip()
    owner = int((cred / "owner").read_text())
    if owner <= 0:
        raise ValueError()
    c = http.client.HTTPSConnection("api.telegram.org", timeout=15)
    c.request(
        "POST",
        "/bot" + token + "/sendMessage",
        json.dumps(dict(chat_id=owner, text=text)),
        {"Content-Type": "application/json"},
    )
    if not json.loads(c.getresponse().read()).get("ok"):
        raise RuntimeError()
    marker.write_text(str(day))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
