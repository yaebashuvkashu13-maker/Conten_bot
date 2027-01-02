"""Owner-requested reports. The collector does not send notifications."""
import datetime as dt
import json
import sqlite3
import venue_status
import neo_market
from flow_eval import PAPER
import time
from contextlib import closing

URI = "file:/var/lib/arvi-flow/flow.db?mode=ro"
MSK = dt.timezone(dt.timedelta(hours=3))
BUTTON = "📚 Стаканы"
LIMIT = "↔️ Лимитки"
COMMANDS = {BUTTON: "/flow", LIMIT: "/limits",
            **{s: s for s in ("/flow", "/flowday", "/limits", "/limitsday")}}


def line(title, rows, n):
    if not rows:
        return f"{title} · 0/{n} входов"
    count = len(rows)
    wins = sum(r > 0 for r in rows)
    return (f"{title} · {count}/{n} · {100*wins/count:.1f}% · "
            f"{sum(rows):+.2f} ₽ · {sum(rows)/n:+.3f} ₽/сигнал")


def pressure(db, start, now, cut):
    latest = db.execute("SELECT max(t) FROM samples").fetchone()[0]
    rows = db.execute("""SELECT base, gross, dynamic, dynamic_gross, trigger,
                         b55,b60,b65,b70,tape,combined,
                         min(json_extract(features,'$.books[0]'),json_extract(features,'$.books[1]'))
                         FROM pairs JOIN trials USING(id)
                         WHERE signal>=? ORDER BY signal""", (max(start, cut),)).fetchall()
    missing = db.execute("SELECT count(*) FROM missed WHERE signal>=?", (max(start, cut),)).fetchone()[0]
    beginning = dt.datetime.fromtimestamp(max(start, cut), MSK)
    lines = [f"Стаканы · Следование за биржами · с {beginning:%d.%m %H:%M} МСК"]
    if not latest:
        lines.append("Синхронизация Binance и Kraken. Для первого сигнала нужна история за 30 с.")
    else:
        status = "⚠ Нет свежих данных" if now-latest > 5 else "Binance и Kraken"
        lines.append(f"{status} · последний общий снимок {max(0,int(now-latest))} с назад")
    n = len(rows)
    lines.append(f"Сравнимых сделок {n} · пропусков из-за данных {missing}")
    if n:
        lines.append("Входы/сигналы · винрейт · итог · среднее с учётом пропусков")
        for i, label in enumerate(("База", "Стакан 55%", "Стакан 60%", "Стакан 65%",
                                   "Стакан 70%", "Агрессоры 60%", "Оба 60% + отставание",
                                   "Ранний выход")):
            if i==5:
                for k in (75,80):
                    extra = [r for r in rows if r[-1] is not None and r[-1]>=k/100]
                    lines.append(line(f"Стакан {k}%", [r[0] for r in extra], n))
                    if extra:
                        lines.append(f"  До затрат {sum(r[1] for r in extra):+.2f} ₽")
            selected = rows if i in (0, 7) else [r for r in rows if r[4+i]]
            pos = 2 if i == 7 else 0
            lines.append(line(label, [r[pos] for r in selected], n))
            if selected:
                lines.append(f"  До затрат {sum(r[pos+1] for r in selected):+.2f} ₽")
        lines.append(f"Выход раньше базы в {sum(r[4]!='base' for r in rows)} сделках.")
    lines += ["Доля в сторону сделки на каждой бирже. Стакан по 10 уровням, "
              "агрессоры по объёму сделок за 30 с.",
              "На 10 000 ₽ за вход. После затрат — по стакану Т-Банка на 25 контрактов. "
              "До затрат — по середине спреда. Пропущенный вход даёт 0 ₽.",
              "/books1 отдельный тест с запуска · /books все стратегии\n/flowday сегодня · /flow весь тест · /limits зеркало и лимитки"]
    return "\n".join(lines)


def limits(db, start, cut):
    lines = ["Следование за биржами · зеркало и лимитки",
             "Входы/сигналы · винрейт · итог · среднее с учётом пропусков"]
    for lo, hi, title in ((max(start,cut), 1e12, "После запуска"), (start, cut, "Архив до запуска")):
        if lo >= hi:
            continue
        rows = db.execute("""SELECT gross,base,mirror,touch,through,mirror_touch,mirror_through
                             FROM pairs WHERE signal>=? AND signal<? ORDER BY signal""", (lo, hi)).fetchall()
        n = len(rows)
        lines.append(f"\n{title} · {n} пар")
        if not n:
            continue
        gross = sum(r[0] for r in rows)
        lines.append(f"Без затрат · база {gross:+.2f} ₽ · зеркало {-gross:+.2f} ₽")
        lost = [r for r in rows if r[1] < 0]
        both = sum(r[2] < 0 for r in lost)
        rescued = sum(r[2] > 0 for r in lost)
        lines.append(f"Из {len(lost)} минусов базы зеркало дало плюс в {rescued}, "
                     f"ноль в {len(lost)-both-rescued}, оба в минусе в {both}.")
        for i, name in ((1, "База"), (2, "Зеркало")):
            lines.append(line(name+" по рынку", [r[i] for r in rows], n))
            for j, label in enumerate(("Касание или проход", "Строгий проход")):
                k = 2*i+1+j
                lines.append(line(label, [r[k] for r in rows if r[k] is not None], n))
                missed = [r[i] for r in rows if r[k] is None]
                lines.append(f"  Пропущено {len(missed)}, из них прибыльных по рынку {sum(x>0 for x in missed)}")
    lines += ["Лимит по лучшей цене своей стороны на входе, до 10 с. "
              "Проверяем встречную котировку. Место в очереди и исполнение неизвестны.",
              "Выход по рынку в тот же момент, что у базы. Размер по стакану 25 контрактов, "
              "пересчёт на 10 000 ₽. Архив только по сохранённым котировкам.",
              "/limitsday сегодня · /limits все пары · /flow стаканы"]
    return "\n".join(lines)


def venue(now, source=PAPER, file=venue_status.FILE):
    lines = []
    try:
        with closing(sqlite3.connect(source, uri=True, timeout=.5)) as local:
            last = local.execute("SELECT max(t) FROM quotes").fetchone()[0]
        if last:
            when = dt.datetime.fromtimestamp(last, MSK)
            lines.append(f"Т-Банк · котировка {when:%d.%m %H:%M:%S} МСК")
            if now-last > 20:
                lines.append("Нет свежей цены. Новые входы ждут обновления стакана.")
    except sqlite3.Error:
        lines.append("Котировки Т-Банка недоступны.")
    try:
        v = json.loads(file.read_text())
        if not 0 <= now-v["t"] <= 240:
            raise ValueError("expired")
        tick = v.get("tick")
        lines.append("Шаг цены Neo Bitcoin · "+(neo_market.display(tick)+" $" if tick else "нет данных"))
        states = {"NORMAL_TRADING": "обычные торги", "NOT_AVAILABLE_FOR_TRADING": "торги недоступны",
                  "SESSION_CLOSE": "сессия закрыта", "SESSION_OPEN": "открытие сессии",
                  "BREAK_IN_TRADING": "перерыв", "TRADING_SUSPENDED": "торги приостановлены",
                  "CLOSING_PERIOD": "период закрытия", "OPENING_PERIOD": "период открытия"}
        flag = {True: "да", False: "нет", None: "нет данных"}
        status = states.get(v["state"], v["state"])
        ts = dt.datetime.fromtimestamp(v["t"], MSK)
        lines.append(f"Статус на {ts:%H:%M} МСК · {status}\n"
                     f"Лимитные заявки · {flag[v['limit']]} · торговля через API · {flag[v['api']]}")
    except (OSError, KeyError, TypeError, ValueError):
        lines.append("Нет свежего статуса торгов.")
    return "\n".join(lines)


def read(cmd, uri=URI, now=None):
    now = time.time() if now is None else now
    start = dt.datetime.fromtimestamp(now, MSK).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp() if cmd.endswith("day") else 0
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            row = db.execute("SELECT cut FROM meta").fetchone()
            if row:
                if cmd.startswith("/limits"):
                    text = limits(db, start, row[0])
                else:
                    text = pressure(db, start, now, row[0])
                return text + "\n\n" + venue(now)
    except sqlite3.Error:
        pass
    return "Расчёт стаканов временно недоступен. Повтори запрос позже."
