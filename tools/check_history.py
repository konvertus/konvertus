#!/usr/bin/env python3
"""Проверяет целостность data/history.json (история курсов ЦБ РФ).

    python3 tools/check_history.py                 # проверка, отчёт на русском
    python3 tools/check_history.py --strict        # предупреждения тоже считаются ошибкой (код 2)
    python3 tools/check_history.py --quiet         # только итог (для CI)
    python3 tools/check_history.py --fix           # докачать пропущенные будни из источника
    python3 tools/check_history.py --probe 2026-11-23 --week   # что источник отдаёт на каждый день недели

Коды выхода: 0 — всё хорошо, 1 — файл повреждён, 2 — структура цела, но есть предупреждения (только с --strict).

ОШИБКИ (файл нельзя публиковать):
  • не читается JSON или нет полей updated / codes / rates;
  • набор валют не совпадает с CODES из update_history.py;
  • длина строки не равна числу валют, значение не число или <= 0;
  • неверная дата в ключе, неверный порядок дат;
  • поле updated не равно последней дате;
  • «дыра» внутри ряда валюты (значение было, пропало, потом снова появилось).

ПРЕДУПРЕЖДЕНИЯ (стоит посмотреть):
  • дни без курса: понедельники (норма: источник их не публикует), субботы (дыра: их надо докачать), вероятные праздники, подозрительные;
  • промежутки между датами больше 5 дней;
  • резкие скачки курса между соседними днями (> 15 %), часть из них настоящие (март 2022);
  • последняя дата в файле слишком старая;
  • ключи на воскресенье (обычно курса нет).
"""
import argparse
import datetime as dt
import json
import pathlib
import sys
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT = ROOT / "data" / "history.json"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

MAX_GAP_DAYS = 5          # дольше без единого курса быть не должно (новогодние каникулы — 8–9 дней, их отмечаем отдельно)
JUMP = 0.15               # скачок курса за день, после которого просим проверить
STALE_DAYS = 5

# Праздники с фиксированной датой. Переносы выходных не считаем: это эвристика, а не производственный календарь
FIXED_HOLIDAYS = {(2, 23), (3, 8), (5, 1), (5, 9), (6, 12), (11, 4)}


def iso(s):
    return dt.date.fromisoformat(s)


def is_holiday_like(day: dt.date) -> bool:
    """Январские каникулы (1–11.01), майские (1–11.05) и день ±1 от фиксированного праздника (перенос выходного)."""
    if (day.month == 1 or day.month == 5) and day.day <= 11:
        return True
    return any(((day + dt.timedelta(days=off)).month, (day + dt.timedelta(days=off)).day) in FIXED_HOLIDAYS
               for off in (-1, 0, 1))


def ranges(days):
    """[date, date, ...] -> 'с 01.01 по 03.01', 05.01 ..."""
    out, start, prev = [], None, None
    for d in sorted(days):
        if start is None:
            start = prev = d
        elif (d - prev).days <= 3 and all((prev + dt.timedelta(i)).weekday() >= 5 for i in range(1, (d - prev).days)):
            prev = d  # между ними только выходные — считаем одним промежутком
        else:
            out.append((start, prev)); start = prev = d
    if start is not None:
        out.append((start, prev))
    return [a.strftime("%d.%m.%Y") if a == b else f"{a:%d.%m.%Y}–{b:%d.%m.%Y}" for a, b in out]


class Report:
    def __init__(self):
        self.errors, self.warnings, self.info = [], [], []

    def err(self, msg): self.errors.append(msg)
    def warn(self, msg): self.warnings.append(msg)
    def note(self, msg): self.info.append(msg)


def load(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, f"файл не найден: {path}"
    except (OSError, UnicodeDecodeError) as e:
        return None, f"файл не читается: {e}"
    except json.JSONDecodeError as e:
        return None, f"некорректный JSON (строка {e.lineno}, столбец {e.colno}): {e.msg}"


def check(data, today=None):
    rep = Report()
    today = today or dt.date.today()

    if not isinstance(data, dict) or not all(k in data for k in ("updated", "codes", "rates")):
        rep.err("в файле должны быть поля updated, codes и rates")
        return rep, {}
    codes, rates = data["codes"], data["rates"]
    if not isinstance(codes, list) or not codes or not isinstance(rates, dict) or not rates:
        rep.err("codes должен быть непустым списком, rates — непустым объектом")
        return rep, {}

    try:
        from update_history import CODES
        if codes != CODES:
            rep.err(f"набор валют в файле {codes} не совпадает с CODES в update_history.py {CODES}")
    except Exception:  # без update_history проверка всё равно полезна
        pass

    # ---- ключи и порядок дат
    keys = list(rates)
    valid = []
    for k in keys:
        try:
            iso(k)
            if len(k) != 10:
                raise ValueError
            valid.append(k)
        except ValueError:
            rep.err(f"неверная дата в ключе: {k!r} (нужен формат ГГГГ-ММ-ДД)")
    if len(valid) < 2:
        rep.err("в файле меньше двух дат: график строить не из чего")
        return rep, {}
    if valid != sorted(valid):
        rep.err("даты в rates идут не по порядку (файл должен быть отсортирован)")
    ks = sorted(valid)
    if data["updated"] != ks[-1]:
        rep.err(f"updated = {data['updated']}, а последняя дата в rates = {ks[-1]}")

    # ---- значения
    n = len(codes)
    first_seen, last_seen = {}, {}
    for k in ks:
        row = rates[k]
        if not isinstance(row, list) or len(row) != n:
            rep.err(f"{k}: в строке должно быть {n} значений, а там {len(row) if isinstance(row, list) else 'не список'}")
            continue
        for i, v in enumerate(row):
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v <= 0:
                rep.err(f"{k}: {codes[i]} = {v!r} — курс должен быть положительным числом")
                continue
            first_seen.setdefault(i, k)
            last_seen[i] = k

    # «дыры» внутри ряда конкретной валюты (до первого значения пустота нормальна: ЦБ начал публиковать позже)
    for i, c in enumerate(codes):
        if i not in first_seen:
            rep.err(f"{c}: во всём файле нет ни одного значения")
            continue
        holes = [k for k in ks if first_seen[i] <= k <= last_seen[i]
                 and isinstance(rates[k], list) and len(rates[k]) == n and rates[k][i] is None]
        if holes:
            rep.err(f"{c}: пустые значения внутри ряда ({len(holes)}), например {', '.join(holes[:5])}")
        if first_seen[i] > ks[0]:
            rep.note(f"{c}: курс появляется только с {first_seen[i]} (раньше пусто — это нормально, ЦБ не публиковал)")
        if last_seen[i] < ks[-1]:
            rep.warn(f"{c}: последнее значение {last_seen[i]}, а файл идёт до {ks[-1]}")

    # ---- пропущенные дни
    have = set(ks)
    first, last = iso(ks[0]), iso(ks[-1])
    missing = []
    d = first
    while d <= last:
        if d.weekday() < 6 and d.isoformat() not in have:
            missing.append(d)
        d += dt.timedelta(days=1)

    sunday_keys = [k for k in ks if iso(k).weekday() == 6]
    if sunday_keys:
        rep.note(f"ключей на воскресенье: {len(sunday_keys)} (обычно курса на воскресенье нет): {', '.join(sunday_keys[-3:])}")

    def total(wd):
        return sum(1 for i in range((last - first).days + 1) if (first + dt.timedelta(i)).weekday() == wd)

    # ЦБ публикует курс со вторника по субботу; понедельник и воскресенье источник отдаёт как 404.
    # Поэтому отсутствие понедельников — норма, а отсутствие суббот — настоящая дыра (в выходные курс не запрашивали).
    mondays_miss = [m for m in missing if m.weekday() == 0]
    saturdays_miss = [m for m in missing if m.weekday() == 5]
    rest = [m for m in missing if m.weekday() not in (0, 5)]

    mon_total, sat_total = total(0), total(5)
    mondays_normal = mon_total >= 8 and len(mondays_miss) / mon_total >= 0.5
    if mondays_normal:
        rep.note(f"понедельников в файле нет совсем ({len(mondays_miss)} из {mon_total}): это нормально, "
                 "источник не публикует курс на понедельник (проверка: --probe ДАТА). "
                 "Действует курс субботы, график подставляет его сам")
    elif mondays_miss:
        rep.warn(f"нет понедельников: {len(mondays_miss)} из {mon_total}")

    saturdays_systemic = sat_total >= 8 and len(saturdays_miss) / sat_total >= 0.5
    if saturdays_systemic:
        rep.warn(f"НЕТ СУББОТ: {len(saturdays_miss)} из {sat_total}. ЦБ публикует курс на субботу, а выходные не запрашивались, "
                 "поэтому график тянет пятничный курс через выходные до вторника. "
                 "Исправление: python3 tools/check_history.py --fix (нужен интернет)")
        sat_rest = []
    else:
        sat_rest = saturdays_miss

    candidates = rest + sat_rest
    holiday = [m for m in candidates if is_holiday_like(m)]
    suspicious = [m for m in candidates if not is_holiday_like(m)]
    if holiday:
        rep.note(f"дни без курса, похожие на праздники/каникулы: {len(holiday)} (проверка по фиксированным датам, переносы не учитываются)")
    if suspicious:
        by_year = Counter(m.year for m in suspicious)
        rep.warn(f"подозрительные пропуски: {len(suspicious)} "
                 f"({', '.join(f'{y}: {c}' for y, c in sorted(by_year.items()))}). "
                 f"Последние: {', '.join(m.strftime('%d.%m.%Y') for m in suspicious[-8:])}")

    # что имеет смысл докачивать: подозрительные дни и (если их массово нет) все субботы без курса
    to_fix = sorted(set(suspicious) | set(saturdays_miss if saturdays_systemic else []) | (set() if mondays_normal else set(mondays_miss)))

    # ---- длинные промежутки
    for a, b in zip(ks, ks[1:]):
        gap = (iso(b) - iso(a)).days
        if gap > MAX_GAP_DAYS and not (iso(a).month == 12 and iso(b).month == 1 and gap <= 14) \
                and not (iso(a).month == 4 and iso(b).month == 5 and gap <= 9):
            rep.warn(f"между {a} и {b} нет курсов {gap} дн.")

    # ---- скачки
    jumps = []
    for i, c in enumerate(codes):
        prev = None
        for k in ks:
            row = rates[k]
            v = row[i] if isinstance(row, list) and len(row) == n else None
            if isinstance(v, (int, float)) and v > 0:
                if prev and abs(v / prev[1] - 1) > JUMP:
                    jumps.append((k, c, round((v / prev[1] - 1) * 100, 1)))
                prev = (k, v)
    if jumps:
        shown = ", ".join(f"{k} {c} {p:+}%" for k, c, p in jumps[:10])
        rep.warn(f"скачки курса больше {int(JUMP * 100)}% за день: {len(jumps)} (проверьте, настоящие ли): {shown}"
                 + (" …" if len(jumps) > 10 else ""))

    # ---- свежесть
    age = (today - last).days
    if age > STALE_DAYS:
        rep.warn(f"последняя дата в файле {ks[-1]}, это {age} дн. назад: проверьте, работает ли update-rates.yml")

    stats = {"days": len(ks), "first": ks[0], "last": ks[-1], "missing": missing, "suspicious": suspicious,
             "to_fix": to_fix, "saturdays_systemic": saturdays_systemic, "mondays_normal": mondays_normal}
    return rep, stats


def fix(path, data, stats):
    """Пробует докачать из источника пропущенные дни (субботы и подозрительные пропуски)."""
    import update_history as uh
    targets = stats["to_fix"]
    if not targets:
        print("Докачивать нечего.")
        return 0
    print(f"Запрашиваю у источника {len(targets)} дат…", flush=True)
    import concurrent.futures
    rates = dict(data["rates"])
    added, mapped, empty, failed = 0, Counter(), [], []

    def one(day):
        try:
            return day, uh.fetch_day(day), None
        except Exception as e:  # сеть или источник недоступны
            return day, None, str(e)

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=uh.WORKERS) as pool:
        for day, result, error in pool.map(one, targets):
            done += 1
            if error:
                failed.append((day, error))
            elif not result:
                empty.append(day)
            else:
                got, row = result
                if got != day.isoformat():
                    mapped[(day.strftime("%a"), got)] += 1
                if got not in rates:
                    rates[got] = row
                    added += 1
            if done % 25 == 0 or done == len(targets):
                print(f"  обработано: {done} из {len(targets)}", flush=True)
    print(f"Добавлено дат: {added}. Источник ответил 404 на {len(empty)} дат. Не удалось запросить: {len(failed)}.")
    if mapped:
        print("Источник вернул курс под другой датой, чем запрошено (первые 10):")
        for (wd, got), c in list(mapped.items())[:10]:
            print(f"   запрос в {wd} -> Date = {got} (×{c})")
    if failed:
        print(f"Пример ошибки: {failed[0][0]}: {failed[0][1]}")
        if added == 0:
            print("Нет доступа к cbr-xml-daily.ru: запустите на машине с интернетом.")
            return 1
    if added:
        first = iso(min(rates))
        status = uh.write(rates, first)
        print("Файл обновлён." if status == "written" else "Изменений нет.")
    print("Готово: докачка завершена.")
    return 0


def probe_one(uh, day):
    """Одна строка: что источник отдаёт на запрошенную дату."""
    url = f"{uh.BASE}archive/{day:%Y}/{day:%m}/{day:%d}/daily_json.js"
    try:
        data = uh.get_json(url)
    except Exception as e:
        return f"{day} {day:%a}  ошибка запроса: {e}"
    if data is None:
        return f"{day} {day:%a}  404 (курса нет)"
    usd = (data.get("Valute") or {}).get("USD", {})
    got = (data.get("Date") or "")[:10]
    prev = (data.get("PreviousDate") or "")[:10]
    mark = "" if got == day.isoformat() else "   <-- Date не совпадает с запрошенным днём"
    return f"{day} {day:%a}  Date={got}  PreviousDate={prev}  USD={usd.get('Value')}{mark}"


def probe(days_str, week=False):
    """--probe ДАТА [ДАТА ...]; с --week вместо каждой даты берётся вся неделя (пн–вс) и «живой» файл."""
    import update_history as uh
    days = []
    for s in days_str:
        d = iso(s)
        if week:
            monday = d - dt.timedelta(days=d.weekday())
            days += [monday + dt.timedelta(days=i) for i in range(7)]
        else:
            days.append(d)
    print(f"Источник: {uh.BASE}\n")
    for d in sorted(set(days)):
        print(probe_one(uh, d))
    try:
        live = uh.get_json(uh.BASE + "daily_json.js")
        usd = (live or {}).get("Valute", {}).get("USD", {})
        print(f"\nсейчас (daily_json.js): Date={(live or {}).get('Date', '')[:10]}  "
              f"PreviousDate={(live or {}).get('PreviousDate', '')[:10]}  USD={usd.get('Value')}")
    except Exception as e:
        print("\nсейчас (daily_json.js): ошибка запроса:", e)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Проверка data/history.json")
    ap.add_argument("path", nargs="?", default=str(DEFAULT))
    ap.add_argument("--strict", action="store_true", help="предупреждения тоже дают ненулевой код выхода (2)")
    ap.add_argument("--quiet", action="store_true", help="печатать только итог")
    ap.add_argument("--fix", action="store_true", help="докачать пропущенные будни из источника")
    ap.add_argument("--probe", metavar="ГГГГ-ММ-ДД", nargs="+", help="показать, что источник отдаёт на эти даты, и выйти")
    ap.add_argument("--week", action="store_true", help="с --probe: проверить всю неделю (пн–вс) вокруг каждой даты")
    args = ap.parse_args(argv)

    if args.probe:
        return probe(args.probe, args.week)

    data, problem = load(args.path)
    if problem:
        print("ОШИБКА:", problem)
        return 1
    rep, stats = check(data)

    if not args.quiet:
        if stats:
            print(f"Файл: {args.path}\nДней: {stats['days']}, {stats['first']} … {stats['last']}\n")
        for title, items, mark in (("ОШИБКИ", rep.errors, "✗"), ("ПРЕДУПРЕЖДЕНИЯ", rep.warnings, "!"), ("К СВЕДЕНИЮ", rep.info, "·")):
            if items:
                print(title)
                for m in items:
                    print(f"  {mark} {m}")
                print()
        if stats and stats["to_fix"] and len(stats["to_fix"]) <= 40:
            print("Даты для проверки:", ", ".join(ranges(stats["to_fix"])), "\n")

    if args.fix and stats:
        code = fix(args.path, data, stats)
        if code == 0:
            data, _ = load(args.path)
            rep, stats = check(data)
            print(f"\nПосле докачки: ошибок {len(rep.errors)}, предупреждений {len(rep.warnings)}.")

    if rep.errors:
        print(f"Итог: НЕ ОК, ошибок: {len(rep.errors)}, предупреждений: {len(rep.warnings)}.")
        return 1
    if rep.warnings:
        print(f"Итог: структура цела, предупреждений: {len(rep.warnings)}.")
        return 2 if args.strict else 0
    print("Итог: всё в порядке.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
