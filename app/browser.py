"""Действия бота в браузере (Playwright): вход на сайт и сбор свободных окошек.

Каждая функция получает уже открытую страницу `page`, настройки `settings`
и функцию `log(level, message, details=None)` для записи действий в журнал.
"""

import asyncio
import time
from urllib.parse import urlsplit

from . import config
from .slots import now_local, resolve_date, weekday_name


class BrowserError(Exception):
    """Сбой взаимодействия с сайтом."""


class NotAuthorized(BrowserError):
    """Сайт вернул на страницу входа."""


# ---------- вспомогательные ----------
def same_url(a: str, b: str) -> bool:
    """Сравнивает адреса без query, якоря и завершающего слэша."""
    def norm(url: str):
        parts = urlsplit(url or "")
        return parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/")
    return norm(a) == norm(b)


def _ms(settings: dict) -> float:
    return float(settings["page_timeout_sec"]) * 1000


async def _visible(page, selector: str) -> bool:
    loc = page.locator(selector)
    if not await loc.count():
        return False
    try:
        return bool(await loc.first.is_visible())
    except Exception:  # noqa: BLE001 — страница могла перерисоваться
        return False


async def _error_text(page, settings: dict) -> str:
    """Текст ошибки под полем формы (например, «Номер телефона обязателен»)."""
    try:
        texts = await page.locator(settings["sel_error_message"]).all_inner_texts()
    except Exception:  # noqa: BLE001
        return ""
    return ". ".join(t.strip() for t in texts if t.strip())


# ---------- состояние страницы входа ----------
async def auth_state(page, settings: dict) -> str | None:
    """'authorized' | 'phone' | 'code' | None (сайт ещё грузится)."""
    url = page.url
    if not same_url(url, settings["sign_in_url"]):
        if same_url(url, settings["after_login_url"]):
            return "authorized"
        try:
            if await page.locator(settings["sel_auth_form"]).count() == 0:
                return "authorized"
        except Exception:  # noqa: BLE001
            pass
    if await _visible(page, settings["sel_code_input"]):
        return "code"
    if await _visible(page, settings["sel_phone_input"]):
        return "phone"
    return None


async def wait_auth_state(page, settings: dict, log, timeout: float | None = None) -> str:
    deadline = time.monotonic() + (timeout or settings["page_timeout_sec"])
    while time.monotonic() < deadline:
        state = await auth_state(page, settings)
        if state:
            return state
        await page.wait_for_timeout(250)
    raise BrowserError(f"Не удалось определить состояние страницы входа (адрес: {page.url})")


# ---------- шаги входа ----------
async def enter_phone(page, settings: dict, phone: str, log) -> None:
    """Вводит 10 цифр номера в маску и нажимает «Получить код по СМС»."""
    inp = page.locator(settings["sel_phone_input"])
    await inp.wait_for(state="visible", timeout=_ms(settings))
    await inp.click()
    if await inp.input_value():
        await inp.fill("")
        await page.wait_for_timeout(200)
    await inp.press_sequentially(phone, delay=70)
    await page.wait_for_timeout(400)
    log("info", f"Вводим номер телефона {config.mask_phone(phone)}",
        {"value": await inp.input_value(), "placeholder": await inp.get_attribute("placeholder")})

    btn = page.locator(settings["sel_submit_button"])
    await btn.wait_for(state="visible", timeout=_ms(settings))
    for _ in range(30):
        if await btn.is_enabled():
            break
        await page.wait_for_timeout(200)
    else:
        raise BrowserError(f"Кнопка «Получить код по СМС» остаётся неактивной. {await _error_text(page, settings)}")
    await btn.click()
    log("info", "Нажимаем «Получить код по СМС»")


async def enter_code(page, settings: dict, code: str, log) -> str:
    """Вводит код. Форма отправляет его сама. Возвращает 'ok' или текст причины отказа."""
    inp = page.locator(settings["sel_code_input"])
    await inp.wait_for(state="visible", timeout=_ms(settings))
    await inp.click()
    if await inp.input_value():
        await inp.fill("")
    await inp.press_sequentially(code, delay=120)
    log("info", "Вводим код из СМС", {"code": code})
    started = time.monotonic()
    while time.monotonic() - started < 20:
        state = await auth_state(page, settings)
        if state == "authorized":
            await page.wait_for_load_state("domcontentloaded")
            return "ok"
        if state == "phone":
            return "Сайт снова просит номер телефона"
        if state == "code":
            value = await inp.input_value()
            if value == "" and time.monotonic() - started > 1.5:
                # форма очистилась — даём сайту секунду на случай медленного ответа и перепроверяем
                await page.wait_for_timeout(2000)
                if await auth_state(page, settings) == "authorized":
                    return "ok"
                msg = await _error_text(page, settings)
                return "Код не подошёл" + (f": {msg}" if msg else "")
        await page.wait_for_timeout(300)
    msg = await _error_text(page, settings)
    return "Сайт не ответил на ввод кода" + (f": {msg}" if msg else "")


async def open_sign_in(page, settings: dict, log, shot) -> str:
    """Открывает страницу входа. Возвращает 'authorized' | 'phone' | 'code'."""
    log("info", f"Открываем страницу входа {settings['sign_in_url']}")
    resp = await page.goto(settings["sign_in_url"], wait_until="domcontentloaded", timeout=_ms(settings))
    if resp is not None and resp.status >= 400:
        raise BrowserError(f"Страница входа ответила HTTP {resp.status}")
    state = await wait_auth_state(page, settings, log)
    await shot("signin")
    if state == "authorized":
        log("ok", "Перекинуло на главную — авторизация уже пройдена, сессия сохранена", {"url": page.url})
    elif state == "code":
        log("info", "Сайт сразу просит код из СМС", {"url": page.url})
    else:
        log("info", "Требуется вход: на странице форма номера телефона", {"url": page.url})
    return state


async def complete_login(page, settings: dict, state: str, log, ask_phone, ask_code, shot) -> str:
    """Доводит вход до конца. Возвращает 'session' (уже был вход) или 'phone+code'."""
    if state == "authorized":
        return "session"

    phone = config.normalize_phone(settings["phone"])
    if state == "phone":
        if not phone:
            phone = await ask_phone()
        await enter_phone(page, settings, phone, log)
        state = await wait_auth_state(page, settings, log)
        if state == "authorized":
            log("ok", "Сайт сразу авторизовал без кода", {"url": page.url})
            return "phone+code"
        if state != "code":
            raise BrowserError(f"Сайт не перешёл к вводу кода. {await _error_text(page, settings)}")

    await shot("code_form")
    attempts = 0
    last_error = ""
    while True:
        code = await ask_code(attempts + 1, last_error)
        outcome = await enter_code(page, settings, code, log)
        if outcome == "ok":
            break
        attempts += 1
        last_error = outcome
        await shot(f"code_failed_{attempts}")
        if attempts >= settings["max_code_attempts"]:
            raise BrowserError(f"Код из СМС не подошёл с {attempts} попыток. {outcome}")
        if outcome.startswith("Сайт снова просит номер") and phone:
            log("warn", "Сайт вернул к вводу номера — вводим номер заново")
            await enter_phone(page, settings, phone, log)
            await wait_auth_state(page, settings, log)
    log("ok", "Авторизация выполнена", {"url": page.url})
    await shot("authorized")
    return "phone+code"


# ---------- страница специалиста ----------
async def open_specialist(page, settings: dict, log, shot) -> None:
    log("info", f"Открываем страницу специалиста {settings['specialist_url']}")
    resp = await page.goto(settings["specialist_url"], wait_until="domcontentloaded", timeout=_ms(settings))
    if resp is not None and resp.status >= 400:
        raise BrowserError(f"Страница специалиста ответила HTTP {resp.status}")
    deadline = time.monotonic() + settings["page_timeout_sec"]
    while time.monotonic() < deadline:
        state = await auth_state(page, settings)
        if state in ("phone", "code"):
            raise NotAuthorized("Сессия не действует: сайт вернул на страницу входа")
        if await page.locator(settings["sel_appointment_tab"]).count():
            break
        await page.wait_for_timeout(300)
    else:
        await shot("specialist_missing")
        raise BrowserError("Страница специалиста не загрузилась: блок записи не найден")
    try:
        await page.wait_for_selector(
            f"{settings['sel_empty_state']}, {settings['sel_slots_grid']}, {settings['sel_tabs']}",
            timeout=_ms(settings),
        )
    except Exception:  # noqa: BLE001 — ниже разберёмся по содержимому
        pass
    await page.wait_for_timeout(800)
    await shot("specialist")


async def _parse_date(page, settings: dict, tab_label: str, today, log) -> dict:
    title = page.locator(settings["sel_date_title"])
    date_text, rel_text = "", ""
    if await title.count():
        texts = [t.strip() for t in await title.first.locator(":scope > div").all_inner_texts() if t.strip()]
        date_text = texts[0] if texts else ""
        rel_text = texts[1] if len(texts) > 1 else ""
    if not date_text:
        date_text = tab_label
    iso = resolve_date(date_text, rel_text, today)

    slots, skipped = [], 0
    grid = page.locator(settings["sel_slots_grid"])
    if await grid.count():
        for group in await grid.first.locator(settings["sel_slot_group"]).all():
            group_title = ""
            gt = group.locator(settings["sel_group_title"])
            if await gt.count():
                group_title = (await gt.first.inner_text()).strip()
            for button in await group.locator(settings["sel_slot_button"]).all():
                if await button.is_disabled():
                    skipped += 1
                    continue
                slot_time = (await button.inner_text()).strip()
                if slot_time:
                    slots.append({"group": group_title, "time": slot_time})
    has_empty_state = await page.locator(settings["sel_empty_state"]).count() > 0
    entry = {
        "label": date_text, "rel": rel_text, "iso": iso, "weekday": weekday_name(iso),
        "slots": slots, "empty": not slots, "empty_state": has_empty_state,
    }
    if skipped:
        log("warn", f"{date_text}: пропущено недоступных окошек — {skipped}")
    return entry


async def _wait_tab_content(page, settings: dict, label: str, log) -> None:
    """После клика по вкладке ждём содержимое и сверяем заголовок с подписью вкладки."""
    await page.wait_for_timeout(400)
    try:
        await page.wait_for_selector(
            f"{settings['sel_empty_state']}, {settings['sel_slots_grid']}", timeout=_ms(settings)
        )
    except Exception:  # noqa: BLE001
        log("warn", f"Вкладка «{label}»: содержимое не появилось за {settings['page_timeout_sec']} с")
    if label and await page.locator(settings["sel_date_title"]).count():
        for _ in range(10):
            text = (await page.locator(settings["sel_date_title"]).first.inner_text()).strip().lower()
            if label.lower() in text:
                break
            await page.wait_for_timeout(300)
    await page.wait_for_timeout(500)


async def collect_slots(page, settings: dict, log, shot, zone) -> dict:
    """Собирает свободные окошки по всем вкладкам дат, кроме «Другая дата»."""
    today = now_local(zone).date()
    tabs = page.locator(settings["sel_tabs"])
    count = await tabs.count()
    dates: list[dict] = []

    if count == 0:
        entry = await _parse_date(page, settings, "", today, log)
        dates.append(entry)
        log("info", f"Вкладок дат нет — читаем текущую дату ({entry['label'] or 'без подписи'})")
    else:
        skip_label = (settings.get("sel_skip_tab_label") or "").strip().lower()
        for i in range(count):
            label = (await tabs.nth(i).inner_text()).strip()
            if skip_label and label.lower().startswith(skip_label):
                log("info", f"Вкладка «{label}» пропущена (выбор произвольной даты не поддерживается)")
                continue
            await tabs.nth(i).click()
            await _wait_tab_content(page, settings, label, log)
            entry = await _parse_date(page, settings, label, today, log)
            dates.append(entry)
            log("info", f"Дата «{entry['label']}»: {'свободных окошек нет' if entry['empty'] else f'окошек: {len(entry['slots'])}'}",
                {"iso": entry["iso"], "slots": entry["slots"]})

    all_slots = [(d, s) for d in dates for s in d["slots"]]
    await shot("slots")
    return {
        "empty": len(all_slots) == 0, "count": len(all_slots), "dates": dates, "url": page.url,
        "has_empty_state": any(d["empty_state"] for d in dates),
    }


async def close_context(context) -> None:
    try:
        await asyncio.wait_for(context.close(), timeout=20)
    except Exception:  # noqa: BLE001
        pass
