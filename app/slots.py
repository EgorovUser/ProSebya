"""Разбор дат с сайта, шаблоны сообщений и расчёт расписания."""

import datetime as dt
import html
import re
from zoneinfo import ZoneInfo

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
RELATIVE_DAYS = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
DAY_NAMES_UI = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

_DATE_RE = re.compile(r"(\d{1,2})\s+([а-яё]+)")
_NUMERIC_RE = re.compile(r"(\d{1,2})[.\s]+(\d{1,2})(?:[.\s]+(\d{2,4}))?")


def get_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return ZoneInfo("UTC")


def now_local(zone: ZoneInfo) -> dt.datetime:
    return dt.datetime.now(zone)


def resolve_date(date_text: str, rel_text: str, today: dt.date) -> str | None:
    """Превращает подпись с сайта («1 декабря», «Завтра») в дату ISO. None — если не распознано."""
    for text in (date_text, rel_text):
        if not text:
            continue
        low = text.strip().lower().replace("ё", "е")
        low = re.sub(r"[(),]+", " ", low).strip()
        if low in RELATIVE_DAYS:
            return (today + dt.timedelta(days=RELATIVE_DAYS[low])).isoformat()
        m = _DATE_RE.search(low)
        if m and m.group(2) in MONTHS:
            day, month = int(m.group(1)), MONTHS[m.group(2)]
            for year in (today.year, today.year + 1):
                try:
                    candidate = dt.date(year, month, day)
                except ValueError:
                    continue
                if (candidate - today).days >= -2:
                    return candidate.isoformat()
            continue
        m = _NUMERIC_RE.fullmatch(low.strip())
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year = int(m.group(3)) if m.group(3) else today.year
            if year < 100:
                year += 2000
            for yr in (year, year + 1):
                try:
                    candidate = dt.date(yr, month, day)
                except ValueError:
                    continue
                if (candidate - today).days >= -2:
                    return candidate.isoformat()
    return None


def weekday_name(iso: str | None, short: bool = False) -> str:
    if not iso:
        return ""
    try:
        d = dt.date.fromisoformat(iso)
    except ValueError:
        return ""
    return (WEEKDAYS_SHORT if short else WEEKDAYS)[d.weekday()]


def weekday_ui(iso: str | None) -> str:
    """Вторник → «Вт»."""
    return weekday_name(iso, short=True).capitalize()


def parse_hhmm(text: str) -> dt.time:
    h, m = text.split(":")
    return dt.time(int(h), int(m))


def in_window(now: dt.datetime, time_from: str, time_to: str) -> bool:
    """Попадает ли время в рабочий интервал. Интервал может переходить через полночь (22:00–02:00)."""
    t = now.time().replace(second=0, microsecond=0)
    start, end = parse_hhmm(time_from), parse_hhmm(time_to)
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end


def is_work_day(day: dt.date, work_days: list[int]) -> bool:
    return day.weekday() in set(work_days)


def next_allowed(moment: dt.datetime, settings: dict) -> dt.datetime | None:
    """Ближайший момент не раньше moment, попадающий в расписание (время и день недели)."""
    start_t = parse_hhmm(settings["time_from"])
    end_t = parse_hhmm(settings["time_to"])
    crosses_midnight = start_t > end_t
    for offset in range(0, 9):
        day = (moment + dt.timedelta(days=offset)).date()
        if not is_work_day(day, settings["work_days"]):
            continue
        start = dt.datetime.combine(day, start_t, tzinfo=moment.tzinfo)
        end = dt.datetime.combine(day, end_t, tzinfo=moment.tzinfo)
        if crosses_midnight:
            end += dt.timedelta(days=1)
        candidate = max(moment, start)
        if candidate <= end:
            return candidate
    return None


def describe_window(settings: dict) -> str:
    days = settings["work_days"]
    if not days:
        return "дни не выбраны"
    if len(days) == 7:
        days_text = "ежедневно"
    else:
        names = [DAY_NAMES_UI[d] for d in sorted(days)]
        days_text = ", ".join(names)
    return f"{settings['time_from']}–{settings['time_to']}, {days_text}"


# ---------- шаблоны сообщений ----------
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")


def render_template(template: str, values: dict, *, html_escape: bool = True) -> str:
    """Подставляет {плейсхолды}; неизвестные остаются как есть."""
    def repl(m):
        key = m.group(1)
        if key not in values:
            return m.group(0)
        val = "" if values[key] is None else str(values[key])
        return html.escape(val) if html_escape else val
    return _PLACEHOLDER_RE.sub(repl, template)


def slot_values(date_entry: dict, slot: dict, settings: dict) -> dict:
    """Доступные плейсхолдеры для сообщения об одном окошке."""
    iso = date_entry.get("iso")
    rel = date_entry.get("rel") or ""
    return {
        "date": date_entry.get("label") or iso or "",
        "weekday": weekday_name(iso),
        "weekday_short": weekday_name(iso, short=True),
        "rel": f" — {rel}" if rel else "",
        "rel_only": rel,
        "iso": iso or "",
        "time": slot.get("time", ""),
        "group": slot.get("group", ""),
        "url": settings["specialist_url"],
        "panel_url": settings["panel_url"],
    }


def grouped_lines(items: list[tuple[dict, dict]], settings: dict) -> str:
    lines = []
    for date_entry, slot in items:
        v = slot_values(date_entry, slot, settings)
        rel = f" ({v['rel_only']})" if v["rel_only"] else ""
        group = f", {v['group']}" if v["group"] else ""
        lines.append(f"• {v['date']} ({v['weekday_short']}){rel} — {v['time']}{group}")
    return "\n".join(lines)
