"""Private on-demand statistics. Never updates accounting or timer markers."""
import book_study
import flow_report
import experiment_report
import neo_tape
TAPE = "📗 Лента сделок"
import afterexit
import fills
import expectancy
EV = "📐 Матожидание"
NEWS = "📰 Рынок"
EV_COMMANDS = {EV: "/ev", NEWS: "/news", "/news": "/news", "/ev": "/ev",
               **{f"/ev{i}": f"/ev{i}" for i in range(1,len(fills.NAMES)+1)}}
EXEC = "📉 Исполнение"
FILL_COMMANDS = {EXEC: 5, "/fills": 5, **{f"/fills{i}": 5+i for i in range(1,len(fills.NAMES)+1)}}
AFTER = "⏱ После выхода"
import frames
import protect
import regimes
REGIMES = "🔬 Режимы рынка"
PROTECT = "🛡 Защита"
FRAMES = "📈 Таймфреймы"
import level2

import datetime as dt
import http.client, json, os, sqlite3, time
from pathlib import Path
from contextlib import closing
from report import MODELS, MSK, report, summary, health

BUTTON = "📊 Статистика"


MENU = (
    ("stats", BUTTON), ("tape", TAPE), ("flow", flow_report.BUTTON),
    ("books", "Перевес стаканов"), ("limits", flow_report.LIMIT), ("tests", experiment_report.BUTTON),
    ("testpast", experiment_report.ARCHIVE), ("frames", FRAMES),
    ("protect", PROTECT), ("regimes", REGIMES), ("after", AFTER),
    ("fills", EXEC), ("ev", EV), ("news", NEWS),
)


def configure_menu(api, owner):
    scope = dict(type="chat", chat_id=owner)
    commands = [dict(command=k, description=v) for k,v in MENU]
    api("setMyCommands", scope=scope, commands=commands)
    api("setChatMenuButton", chat_id=owner, menu_button={"type":"commands"})
    if api("getMyCommands", scope=scope) != commands:
        raise RuntimeError("menu verification")
    print("Private command menu verified",flush=True)


def response(detail):
    return dict(text=render(detail)[:4000], reply_markup={"remove_keyboard":True})


def requested(update, owner):
    msg = update.get("message", {})
    chat = msg.get("chat", {})
    return (
        owner > 0
        and chat.get("type") == "private"
        and chat.get("id") == owner == msg.get("from", {}).get("id")
        and msg.get("text", "").strip() in ("/menu", TAPE, "/tape", *experiment_report.COMMANDS, *flow_report.COMMANDS, *book_study.COMMANDS, *EV_COMMANDS, *FILL_COMMANDS, AFTER, "/after", REGIMES, "/regimes", PROTECT, "/protect", FRAMES, "/frames", BUTTON, "Статистика", "/stats", "/start")
    )


def daily(db, day):
    start = dt.datetime.combine(day, dt.time(), MSK).timestamp()
    names = tuple(MODELS)
    placeholders = ",".join("?" for _ in names)
    gains, losses = db.execute(
        f"""SELECT coalesce(sum(max(pnl,0)),0),coalesce(sum(min(pnl,0)),0)
        FROM trades WHERE end>=? AND end<? AND name IN ({placeholders})""",
        (start, start + 86400, *names),
    ).fetchone()
    cash = equity = opening = 0.0
    missing = False
    for name in names:
        row = db.execute("SELECT state FROM models WHERE name=?", (name,)).fetchone()
        if not row:
            return "Нет данных по всем стратегиям"
        state = json.loads(row[0])
        balance = state["cash"]
        cash += balance
        last = db.execute(
            "SELECT equity FROM marks WHERE name=? AND day=?",
            (name, day.isoformat()),
        ).fetchone()
        previous = db.execute(
            "SELECT equity FROM marks WHERE name=? AND day<? ORDER BY day DESC LIMIT 1",
            (name, day.isoformat()),
        ).fetchone()
        opening += previous[0] if previous else 10000
        if state["side"] and not last:
            missing = True
        equity += last[0] if last else balance
    lines = [
        f"Сегодня · {day:%d.%m} МСК · {len(names)} виртуальных стратегий",
        f"Прибыль {gains:+,.2f} ₽ · убытки {losses:,.2f} ₽",
        f"Итог закрытых сделок {gains+losses:+,.2f} ₽",
        f"Баланс {cash:,.2f} ₽",
    ]
    if missing:
        lines.append("Открытые позиции пока без оценки")
    else:
        lines.extend([
            f"Открытые позиции {equity-cash:+,.2f} ₽",
            f"Депозит с позициями {equity:,.2f} ₽",
            f"Изменение за день {equity-opening:+,.2f} ₽",
        ])
    return "\n".join(lines).replace(",", " ")


def snapshot():
    with closing(
        sqlite3.connect("file:/var/lib/arvi-paper/paper.db?mode=ro", uri=True)
    ) as db:
        db.execute("BEGIN")
        now = dt.datetime.now(MSK)
        return (
            f"📊 {now:%H:%M:%S} МСК · {health(db,now.timestamp())}\n"
            + daily(db, now.date()) + "\n\n"
            + level2.status() + "\n\n"
            + report(db, now.date())
            + "\n\nЗа всё время · виртуальные сделки\n"
            + summary(db, "1", ())
        )


def detail_for(text):
    text = text.strip()
    if text == "/menu":
        return text
    if text in (TAPE,"/tape"):
        return "/tape"
    if text in experiment_report.COMMANDS:
        return experiment_report.COMMANDS[text]
    if text in book_study.COMMANDS:
        return text
    if text in flow_report.COMMANDS:
        return flow_report.COMMANDS[text]
    if text in EV_COMMANDS:
        return EV_COMMANDS[text]
    if text in FILL_COMMANDS:
        return FILL_COMMANDS[text]
    if text in (AFTER, "/after"):
        return 4
    if text in (REGIMES, "/regimes"):
        return 3
    if text in (PROTECT, "/protect"):
        return 2
    return int(text in (FRAMES, "/frames"))


def render(detail):
    if detail == "/menu":
        return "\n".join(f"/{k} · {v}" for k,v in MENU)
    if detail == "/tape":
        return neo_tape.report()
    if detail in experiment_report.COMMANDS:
        return experiment_report.read(detail)
    if detail in book_study.COMMANDS:
        return book_study.read(detail)
    if detail in flow_report.COMMANDS:
        return flow_report.read(detail)
    if isinstance(detail, str):
        return expectancy.read(level2.SOURCE, detail)
    if detail >= 5:
        return fills.report(level2.STATE, detail-5)
    handlers = (None, frames.report, protect.report, regimes.report, afterexit.report)
    return handlers[detail](level2.STATE) if detail else snapshot()[:4000]


def main():
    directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (directory / "bot").read_text().strip()
    owner = int((directory / "owner").read_text())
    if owner <= 0:
        raise ValueError()

    def api(method, **data):
        with closing(http.client.HTTPSConnection("api.telegram.org", timeout=42)) as c:
            c.request(
                "POST",
                "/bot" + token + "/" + method,
                json.dumps(data),
                {"Content-Type": "application/json"},
            )
            result = json.loads(c.getresponse().read())
            if not result.get("ok"):
                raise RuntimeError()
            return result["result"]

    marker = Path("stats-offset")

    def send(detail=False):
        result = api(
            "sendMessage",
            chat_id=owner,
            **response(detail),
        )
        if result["chat"]["id"] != owner:
            raise ValueError()
        print("Requested report delivered", flush=True)

    offset = int(marker.read_text()) if marker.exists() else 0
    menu_retry = 0
    while True:
        if time.monotonic() >= menu_retry:
            try:
                configure_menu(api,owner)
                menu_retry = float("inf")
            except Exception:
                menu_retry = time.monotonic()+300
                print("Menu registration pending",flush=True)
        try:
            updates = api(
                "getUpdates",
                offset=offset,
                timeout=25 if marker.exists() else 0,
                allowed_updates=["message"],
            )
            requests = {detail_for(u["message"]["text"]) for u in updates if requested(u,owner)}
            for detail in requests:
                send(detail)
            if updates or not marker.exists():
                if updates:
                    offset = updates[-1]["update_id"] + 1
                tmp = marker.with_suffix(".tmp")
                tmp.write_text(str(offset))
                tmp.replace(marker)
        except Exception as exc:
            print("Stats retry", type(exc).__name__, flush=True)
            time.sleep(10)


if __name__ == "__main__":
    main()
