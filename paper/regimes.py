"""Chronological, read-only shadow filter. No account data or order access."""
import datetime as dt
import json
import math
import statistics
import time

from exits import SLIP

NOMINAL = 10_000
MIN_HISTORY = 30
LIMIT = 100
WIDE = 0.00025
VERSION = "regime_v1"
MSK = dt.timezone(dt.timedelta(hours=3))


def context(db, signal):
    # Only observations received by the original decision, with a full minute of history.
    rows = db.execute(
        "SELECT t,bid,ask FROM quotes WHERE t BETWEEN ? AND ? ORDER BY t",
        (signal - 65, signal),
    ).fetchall()
    if not rows or rows[-1][0] != signal or rows[0][0] > signal - 60:
        return
    if any(not 0 < b < a for _, b, a in rows) or any(
        y[0] - x[0] > 8 for x, y in zip(rows, rows[1:])
    ):
        return
    mid = [(b + a) / 2 for _, b, a in rows]
    move = mid[-1] / mid[0] - 1
    amplitude = max(mid) / min(mid) - 1
    spread = (rows[-1][2] - rows[-1][1]) / mid[-1]
    if amplitude >= 0.003:
        mode = "Скачки"
    elif abs(move) < 0.0007 or abs(move) < 0.55 * amplitude:
        mode = "Боковик"
    else:
        mode = "Рост" if move > 0 else "Падение"
    return mode, spread


def decision(hist, spread):
    # Conservative heuristic only. No claim of statistical significance.
    if spread > WIDE:
        return "wide"
    if len(hist) < MIN_HISTORY:
        return "warm"
    mean = statistics.mean(hist)
    return "take" if mean > statistics.stdev(hist) / math.sqrt(len(hist)) else "weak"


def returns(entry, exit_price, side):
    # Original prices already incorporate bid/ask and one SLIP per leg.
    # Stress execution at the SAME timestamps, doubling slippage on both legs.
    def net(price_in, price_out):
        return NOMINAL * side * (price_out / price_in - 1)
    stress_in = entry / (1 + side * SLIP) * (1 + 2 * side * SLIP)
    stress_out = exit_price / (1 - side * SLIP) * (1 - 2 * side * SLIP)
    return net(entry, exit_price), net(stress_in, stress_out)


def group():
    return dict(n=0, miss=0, wide=0, warm=0, weak=0, take=0, wins=0,
                base=0., kept=0., stress=0., cost=0., base_peak=0.,
                kept_peak=0., base_dd=0., kept_dd=0., buckets={})


def advance(db, state, names, now=None):
    now = time.time() if now is None else now
    record = state.setdefault(VERSION, dict(cut=now, models={}))
    record["updated"] = now
    record["latest"] = db.execute("SELECT max(t) FROM quotes").fetchone()[0]
    for name in names:
        model = record["models"].setdefault(name, dict(cursor=0, last=0, history={},
                                                      past=group(), new=group()))
        rows = db.execute("""SELECT rowid,signal,start,end,side,entry,exit,reason
              FROM trades WHERE name=? AND rowid>? ORDER BY rowid LIMIT 500""",
                          (name, model["cursor"]))
        for rid, signal, start, end, side, entry, price, reason in rows:
            model["cursor"] = rid
            stats = model["new" if signal and signal > record["cut"] else "past"]
            if (not signal or reason == "gap" or side not in (-1, 1)
                    or not 0 < start - signal <= 8 or end <= start
                    or signal <= model["last"] or min(entry, price) <= 0):
                stats["miss"] += 1
                continue
            ctx = context(db, signal)
            if not ctx:
                stats["miss"] += 1
                continue
            mode, spread = ctx
            history = model["history"].setdefault(mode, [])
            action = decision(history, spread)
            base, stress = returns(entry, price, side)
            # Update AFTER decision, including opportunities rejected by the filter.
            model["last"] = end
            if action != "wide":
                history.append(stress)
                del history[:-LIMIT]
            stats["n"] += 1
            stats[action] += 1
            stats["base"] += base
            stats["cost"] += spread * NOMINAL
            if action == "take":
                stats["kept"] += base
                stats["wins"] += int(base > 0)
                stats["stress"] += stress
            for key in ("base", "kept"):
                peak = stats[key + "_peak"] = max(stats[key + "_peak"], stats[key])
                stats[key + "_dd"] = max(stats[key + "_dd"], peak - stats[key])
            bucket = stats["buckets"].setdefault(mode, [0, 0., 0, 0.])
            bucket[0] += 1
            bucket[1] += base
            if action == "take":
                bucket[2] += 1
                bucket[3] += base


def report(path):
    try:
        s = json.loads(path.read_text()).get(VERSION)
    except (OSError, ValueError):
        s = None
    if not s:
        return "Режимы рынка · ждём первый расчёт."
    cut = dt.datetime.fromtimestamp(s["cut"], MSK)
    lines = ["Режимы рынка · симуляция", f"Новые сигналы после {cut:%d.%m %H:%M} МСК",
             "На каждый вход 10 000 ₽. Сравнение на одинаковых сигналах, без изменения депозита."]
    if time.time() - min(s["updated"], s["latest"] or 0) > 300:
        lines.append("⚠️ Котировки или расчёт устарели.")
    for key, title in (("new", "После запуска"), ("past", "История · подбор условий")):
        lines.append("\n" + title)
        for name, model in s["models"].items():
            g = model[key]
            n, taken = g["n"], g["take"]
            lines.append(f"{name} · {n} сигналов, исключено {g['miss']}")
            if not n:
                continue
            lines.append(f"База {g['base']:+.2f} ₽ · среднее {g['base']/n:+.2f} ₽")
            lines.append(f"Средний спред на сигнале {g['cost']/n:.2f} ₽ на 10 000 ₽")
            lines.append(f"Пропусков по спреду {g['wide']}, мало данных {g['warm']}, слабых {g['weak']}")
            if taken:
                lines += [
                    f"Входов {taken}, прибыльных {g['wins']} · итог {g['kept']:+.2f} ₽",
                    f"Среднее за вход {g['kept']/taken:+.2f} ₽ · разница с базой {g['kept']-g['base']:+.2f} ₽",
                    f"Двойное проскальзывание {g['stress']:+.2f} ₽",
                    f"Макс. просадка по закрытиям {g['base_dd']:.2f} → {g['kept_dd']:.2f} ₽",
                ]
            else:
                lines.append("Фильтр не выбрал ни одного входа.")
            for mode, (count, total, used, pnl) in sorted(g["buckets"].items()):
                lines.append(f"  {mode} · {count} ({total:+.2f} ₽) → {used} ({pnl:+.2f} ₽)")
    lines += ["\nСлева все сигналы, справа отобранные. Спред и проскальзывание учтены.",
              "Для входа нужен спред до 0,025% и минимум 30 наблюдений по стратегии в этом режиме. Прошлый плюс не гарантирует прибыль."]
    return "\n".join(lines)
