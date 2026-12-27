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
    lines.append(summary(db, "end>=? and end<?", bounds))
    for name, equity, dd in db.execute(
        "select name,equity,dd from marks where day=? order by name", (str(day),)
    ):
        lines.append(f"{name} · с открытыми {equity:.2f} ₽ · просадка {dd:.2f} ₽")
    lines.append(
        "По 10 000 ₽ на стратегию без плеча. Спред и модельное проскальзывание учтены. Без переноса, валютной переоценки и налогов. Реальных сделок нет."
    )
    return "\n".join(lines)


def summary(db, where, args):
    rows = db.execute(
        """select name,count(*),sum(pnl>0),sum(pnl<0),sum(max(pnl,0)),sum(min(pnl,0)),
    sum(reason='target'),sum(reason='stop'),sum(reason='timeout'),sum(reason='gap'),sum(side=1)
    from trades where """ + where + " group by name order by sum(pnl) desc",
        args,
    )
    result = []
    gain = loss = 0
    for name, n, w, l, pos, neg, target, stop, timeout, gap, longs in rows:
        gain += pos
        loss += neg
        result.append(
            f"{name} · {pos+neg:+.2f} ₽\nЗакрыто {n} (лонг {longs}, шорт {n-longs})\nВ плюс {w} (+{pos:.2f} ₽), в минус {l} ({neg:.2f} ₽)\nЦель {target} · стоп {stop} · время {timeout} · разрыв данных {gap}"
        )
    if not result:
        return "Закрытых сделок нет."
    return (
        f"Закрытые сделки, сумма по моделям {gain+loss:+.2f} ₽\nПрибыль +{gain:.2f} ₽ · убытки {loss:.2f} ₽\n\n"
        + "\n\n".join(result)
    )


def health(db, now):
    bad = []
    for name, query, limit in [
        ("Т-Банк", "select max(t) from quotes", 90),
        ("Свечи", "select max(t) from bars", 180),
    ]:
        t = db.execute(query).fetchone()[0]
        if not t or now - t > limit:
            bad.append(name)
    for venue in ("Binance", "Kraken"):
        row = db.execute(
            "select received,source from feed_status where venue=?", (venue,)
        ).fetchone()
        if not row or now - row[0] > 120:
            bad.append(venue)
        elif row[1] == "rest":
            bad.append(venue + " (резервный опрос)")
    return (
        "⚠️ Проверь данные — " + ", ".join(bad)
        if bad
        else "Котировки и свечи поступают."
    )


def notify(db, now, send, save, state):
    today = now.date()
    day = today - dt.timedelta(days=1 if now.hour or now.minute >= 5 else 2)
    last = db.execute("select coalesce(max(rowid),0) from trades").fetchone()[0]
    status = health(db, now.timestamp())
    if not state:
        text = (
            report(db, today)
            + "\n\n"
            + status
            + "\n\nЗа всё время · виртуальные результаты\n"
            + summary(db, "1", ())
        )
        send(text)
        state.update(last=last, day=str(day), status=status)
        save(state)
        return
    if state["day"] < str(day):
        send(report(db, day))
        state.update(day=str(day))
        save(state)
    if last > state["last"] or status != state["status"]:
        text = f"Neo Bitcoin · симуляция · {now:%d.%m %H:%M} МСК\n{status}"
        if last > state["last"]:
            text += "\n\nС прошлого сообщения\n" + summary(
                db, "rowid>? and rowid<=?", (state["last"], last)
            )
        send(text)
        state.update(last=last, status=status)
        save(state)


def main():
    db = sqlite3.connect("file:/var/lib/arvi-paper/paper.db?mode=ro", uri=True)
    db.execute("BEGIN")
    now = dt.datetime.now(MSK)
    if "--preview" in sys.argv:
        print("preview", len(report(db, now.date())))
        return
    cred = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (cred / "bot").read_text().strip()
    owner = int((cred / "owner").read_text())
    if owner <= 0:
        raise ValueError()

    def send(text):
        c = http.client.HTTPSConnection("api.telegram.org", timeout=20)
        c.request(
            "POST",
            "/bot" + token + "/sendMessage",
            json.dumps(dict(chat_id=owner, text=text)),
            {"Content-Type": "application/json"},
        )
        response = json.loads(c.getresponse().read())
        if not response.get("ok"):
            print(
                "Telegram rejected",
                response.get("error_code"),
                (
                    "start_required"
                    if "chat not found" in response.get("description", "")
                    else "check_access"
                ),
                flush=True,
            )
            raise RuntimeError()
        if response["result"]["chat"]["id"] != owner:
            raise ValueError()
        print("Trading report delivered", flush=True)

    marker = Path("btc-report.json")

    def save(state):
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(marker)

    notify(
        db, now, send, save, json.loads(marker.read_text()) if marker.exists() else {}
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
