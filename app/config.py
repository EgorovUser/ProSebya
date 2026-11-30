"""Настройки по умолчанию, приведение типов и проверка значений.

Все настройки хранятся одной плоской структурой (ключ → значение),
чтобы форма на сайте собиралась и отправлялась без лишних преобразований.
"""

import copy
import re

DEFAULTS = {
    # --- Бот и расписание ---
    "bot_enabled": False,
    "interval_min": 5,
    "time_from": "00:00",
    "time_to": "23:59",
    "work_days": [0, 1, 2, 3, 4, 5, 6],  # 0 = понедельник … 6 = воскресенье
    "run_on_start": True,
    # --- Вход на сайт ---
    "phone": "",  # 10 цифр без +7
    # --- Ссылки ---
    "sign_in_url": "https://lk.prosebya.ru/sign-in",
    "after_login_url": "https://lk.prosebya.ru/",
    "specialist_url": (
        "https://lk.prosebya.ru/specialist/"
        "2c299564-e5bb-4fb8-8004-915265a7b9b5/fe44212e-3169-42bb-a8d0-459a80cfdf45"
    ),
    "panel_url": "",
    # --- Telegram ---
    "tg_token": "",
    "tg_chat_id": "",
    "tg_topic_id": "",
    "tg_api_base": "https://api.telegram.org",
    # --- Уведомления ---
    "notify_mode": "per_slot",  # per_slot — по сообщению на каждое окошко; grouped — одним сообщением
    "dedupe_slots": True,
    "notify_empty": False,
    "notify_errors": True,
    "msg_template": (
        "🔔 <b>Появилось окошко для записи</b>\n\n"
        "📅 {date}{rel}\n"
        "🕘 <b>{time}</b> · {group}\n\n"
        "🔗 <a href=\"{url}\">Записаться</a>"
    ),
    "msg_template_grouped": (
        "🔔 <b>Свободные окошки: {count}</b>\n\n{list}\n\n🔗 <a href=\"{url}\">Записаться</a>"
    ),
    "msg_template_empty": "🙁 Свободных окошек нет.",
    "msg_template_error": "⚠️ <b>Бот: ошибка при проверке</b>\n\n{error}",
    # --- Для разработчика: браузер и ожидания ---
    "headless": True,
    "slow_mo_ms": 40,
    "jitter_sec": 0,
    "page_timeout_sec": 30,
    "code_wait_min": 10,
    "phone_wait_min": 30,
    "max_code_attempts": 3,
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
    ),
    # --- Для разработчика: селекторы страницы ---
    "sel_auth_form": "form.auth-form",
    "sel_phone_input": "form.auth-form input[type=tel]",
    "sel_submit_button": "form.auth-form button[type=submit]",
    # Поле кода сайт фокусирует сам, и при фокусе плейсхолдер «СМС-код» исчезает — поэтому ищем
    # по классу обёртки и ограничению длины, а плейсхолдер — только запасной вариант.
    "sel_code_input": (
        "form.auth-form .code-input input, form.auth-form input[maxlength='4'], "
        "form.auth-form input[placeholder='СМС-код']"
    ),
    "sel_error_message": "form.auth-form .v-messages__message",
    # Ошибки от API сайта (лимит СМС, неверный код) показываются не под полем, а всплывающим уведомлением
    "sel_notice": ".notifications-stack .app-notification .title, .notifications-stack .app-notification .description",
    "sel_appointment_tab": ".appointment-tab",
    "sel_tabs": ".appointment-tab .date-selector .segmented-control-option",
    "sel_skip_tab_label": "Другая дата",
    "sel_date_title": ".appointment-tab .selected-date-title",
    "sel_empty_state": ".appointment-tab .empty-state",
    "sel_slots_grid": ".appointment-tab .slots-grid",
    "sel_slot_group": ".slot-group",
    "sel_group_title": ".group-title",
    "sel_slot_button": ".slot-button",
}

BOOL_KEYS = {k for k, v in DEFAULTS.items() if isinstance(v, bool)}
INT_KEYS = {k for k, v in DEFAULTS.items() if isinstance(v, int) and not isinstance(v, bool)}
LIST_KEYS = {k for k, v in DEFAULTS.items() if isinstance(v, list)}
CHOICES = {"notify_mode": ["per_slot", "grouped"]}
LIMITS = {
    "interval_min": (1, 1440),
    "page_timeout_sec": (5, 300),
    "code_wait_min": (1, 120),
    "phone_wait_min": (1, 720),
    "max_code_attempts": (1, 10),
    "jitter_sec": (0, 600),
    "slow_mo_ms": (0, 1000),
}
URL_KEYS = {"sign_in_url", "after_login_url", "specialist_url", "panel_url", "tg_api_base"}
TIME_KEYS = {"time_from", "time_to"}

# ЧЧ:ММ; секунды и доли секунды (их подставляет часовой датчик в некоторых браузерах) допустимы и отбрасываются
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d{1,3})?)?$")

# Прежние значения по умолчанию. Если в базе лежит ровно такое (пользователь значение не менял),
# при загрузке молча заменяем на актуальное — иначе после обновления бот работает по устаревшему селектору.
RETIRED_DEFAULTS = {
    "sel_code_input": ["form.auth-form input[placeholder='СМС-код']"],
}


def normalize_phone(raw) -> str | None:
    """Приводит номер к 10 цифрам без +7/8. Возвращает None, если номер не распознан."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    if len(digits) == 10:
        return digits
    return None


def mask_phone(digits: str) -> str:
    """+7 (909) ***-**-49 — для показа в интерфейсе и сообщениях."""
    if not digits or len(digits) != 10:
        return ""
    return f"+7 ({digits[:3]}) ***-**-{digits[-2:]}"


def coerce(key: str, value):
    """Приводит одно значение к типу по умолчанию. Бросает ValueError с русским пояснением."""
    default = DEFAULTS[key]
    if key in BOOL_KEYS:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes", "да")
        return bool(value)
    if key in INT_KEYS:
        try:
            num = int(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"Поле «{key}» должно быть числом") from None
        low, high = LIMITS.get(key, (0, 10**9))
        return max(low, min(high, num))
    if key in LIST_KEYS:
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"Поле «{key}» должно быть списком")
        if key == "work_days":
            days = sorted({int(d) for d in value if str(d).isdigit() and 0 <= int(d) <= 6})
            return days
        return [str(v) for v in value]
    if key in CHOICES:
        if value not in CHOICES[key]:
            raise ValueError(f"Недопустимое значение для «{key}»")
        return value
    text = "" if value is None else str(value).strip()
    if key in TIME_KEYS:
        m = _TIME_RE.match(text)
        bad = not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or (m.group(3) is not None and int(m.group(3)) > 59)
        if bad:
            raise ValueError("Время нужно указать в формате ЧЧ:ММ")
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    if key in URL_KEYS:
        if text and not re.match(r"^https?://[^\s]+$", text):
            raise ValueError("Ссылка должна начинаться с http:// или https://")
        return text.rstrip("/") if key == "tg_api_base" else text
    if key == "phone":
        if not text:
            return ""
        digits = normalize_phone(text)
        if not digits:
            raise ValueError("Телефон должен содержать 10 цифр после +7 (например, 909 239-02-49)")
        return digits
    if key == "tg_chat_id":
        return re.sub(r"\s+", "", text)
    return text


def merge_settings(stored: dict | None, overrides: dict | None = None) -> dict:
    """Набор настроек по умолчанию, дополненный сохранёнными значениями известных ключей.

    `overrides` подменяет отдельные значения по умолчанию (например, HEADLESS из окружения),
    пока пользователь не сохранил своё.
    """
    result = copy.deepcopy(DEFAULTS)
    for key, value in (overrides or {}).items():
        if key in result:
            try:
                result[key] = coerce(key, value)
            except ValueError:
                pass
    if stored:
        for key in result:
            if key in stored and stored[key] is not None:
                value = stored[key]
                if key in RETIRED_DEFAULTS and value in RETIRED_DEFAULTS[key]:
                    value = copy.deepcopy(DEFAULTS[key])
                try:
                    result[key] = coerce(key, value)
                except ValueError:
                    pass  # битое значение остаётся по умолчанию
    return result


def apply_patch(current: dict, patch: dict) -> dict:
    """Применяет частичное обновление к настройкам, проверяя каждое поле."""
    result = dict(current)
    if not isinstance(patch, dict):
        raise ValueError("Настройки должны быть объектом")
    for key, value in patch.items():
        if key not in DEFAULTS:
            continue
        result[key] = coerce(key, value)
    if result["interval_min"] < 1:
        result["interval_min"] = 1
    return result


def public_settings(settings: dict) -> dict:
    """Настройки для ответа API (копия)."""
    return copy.deepcopy(settings)
