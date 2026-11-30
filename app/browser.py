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
    """Сбой взаимодействия с сайтом. В `details` — дополнительные данные для журнала (ответ API, адрес)."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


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


async def _texts(page, selector: str) -> list[str]:
    """Тексты видимых элементов по селектору (скрытые заглушки вроде «Номер обязателен» не считаются)."""
    selector = (selector or "").strip()
    if not selector:
        return []
    out: list[str] = []
    try:
        for loc in await page.locator(selector).all():
            try:
                if await loc.is_visible():
                    text = (await loc.inner_text()).strip()
                    if text:
                        out.append(text)
            except Exception:  # noqa: BLE001 — страница перерисовывается
                continue
    except Exception:  # noqa: BLE001
        return out
    return out


async def _error_text(page, settings: dict) -> str:
    """Текст ошибки под полем формы (например, «Номер телефона обязателен»)."""
    return ". ".join(await _texts(page, settings["sel_error_message"]))


async def _site_reason(page, settings: dict, api: dict | None, step: str, notices=()) -> str:
    """Чем сайт объяснил отказ: всплывающее уведомление, текст под полем или ответ API.

    Сайт показывает ошибки API (лимит СМС, неверный код) не под полем, а уведомлением,
    поэтому смотрим везде и объединяем.
    """
    found = [t for t in notices] or await _texts(page, settings.get("sel_notice"))
    if not found:
        err = await _error_text(page, settings)
        found = [err] if err else []
    entry = (api or {}).get(step)
    if entry and entry.get("status", 200) >= 400:
        msg = next((entry[k] for k in ("statusMessage", "message", "detail", "title") if entry.get(k)), "")
        if msg and any(msg in t for t in found):
            msg = ""  # этот текст уже приведён из уведомления
        found.append(f"API сайта: HTTP {entry['status']}" + (f", «{msg}»" if msg else ""))
    return "; ".join(found)


# Адреса API сайта про СМС: отправка номера и подтверждение кода. Нужны только для диагностики ошибок.
SMS_API_MARKERS = ("/Auth/sms",)
_API_TEXT_KEYS = ("statusMessage", "message", "detail", "title", "error")


def _watch_sms_api(page):
    """Подписывается на ответы API сайта про СМС. Возвращает (накопленные ответы, функция отписки)."""
    found: dict[str, dict] = {}

    def on_response(resp):
        if resp.request.method != "POST" or not any(m in resp.url for m in SMS_API_MARKERS):
            return
        name = resp.url.rsplit("/", 1)[-1]
        entry = found.setdefault(name, {"url": resp.url, "status": resp.status})
        entry["status"] = resp.status

        async def read():
            try:
                data = await resp.json()
            except Exception:  # noqa: BLE001
                return
            if isinstance(data, dict):
                for key in _API_TEXT_KEYS:
                    if data.get(key):
                        entry[key] = str(data[key])[:300]

        asyncio.ensure_future(read())

    page.on("response", on_response)
    return found, lambda: page.remove_listener("response", on_response)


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


async def _phone_busy(page, settings: dict) -> bool:
    """Сайт в данный момент отправляет номер: на время запроса к API поле телефона выключено."""
    try:
        return bool(await page.locator(settings["sel_phone_input"]).first.is_disabled(timeout=1500))
    except Exception:  # noqa: BLE001 — поле уже исчезло (форма сменяется)
        return False


async def wait_code_form(page, settings: dict, log, api: dict | None = None, shot=None) -> str:
    """После «Получить код по СМС» ждёт, пока сайт покажет поле кода. Возвращает 'code' или 'authorized'.

    Сайт сначала отправляет номер в свой API (это секунда-две), и только потом с анимацией заменяет форму,
    поэтому сразу после клика на странице всё ещё поле телефона — это не ошибка.
    """
    wait_started = time.monotonic()
    deadline = wait_started + settings["page_timeout_sec"]
    notice_since = None
    notices: set[str] = set()
    refused = False
    while time.monotonic() < deadline:
        state = await auth_state(page, settings)
        if state in ("code", "authorized"):
            if notices:
                log("warn", "Сайт показал уведомление при отправке кода", {"notices": sorted(notices)})
            return state
        notices.update(await _texts(page, settings.get("sel_notice")))
        # Уведомление + поле снова включено (запрос к API завершён) + форма не сменилась — так сайт
        # сообщает, что код не отправлен (например, лимит СМС). Даём 2 с и выходим, не ждём таймаут.
        if notices and not await _phone_busy(page, settings):
            notice_since = notice_since or time.monotonic()
            if time.monotonic() - notice_since >= 2:
                refused = True
                break
        else:
            notice_since = None
        await page.wait_for_timeout(250)

    reason = await _site_reason(page, settings, api, "sms", notices)
    if shot:
        await shot("code_form_missing")
    head = "Сайт не отправил код из СМС" if refused else f"Сайт не показал поле кода за {settings['page_timeout_sec']} с"
    raise BrowserError(
        head + (f": {reason}" if reason else ""),
        {"url": page.url, "waited_sec": round(time.monotonic() - wait_started, 1), "api": dict(api or {})},
    )


async def enter_code(page, settings: dict, code: str, log, api: dict | None = None) -> str:
    """Вводит код. Форма отправляет его сама. Возвращает 'ok' или текст причины отказа."""
    if await auth_state(page, settings) == "authorized":
        return "ok"  # сайт уже авторизовал (например, предыдущим кодом, пока мы ждали нового)
    inp = page.locator(settings["sel_code_input"]).first
    await inp.wait_for(state="visible", timeout=_ms(settings))
    await inp.click()
    if await inp.input_value():
        await inp.fill("")
    await inp.press_sequentially(code, delay=120)
    log("info", "Вводим код из СМС", {"code": code})
    # Сайт очищает поле, когда договорил с API, — и при верном, и при неверном коде. При неверном он показывает
    # уведомление (а API отвечает ошибкой), при верном — молча забирает профиль и переходит на главную: поле всё
    # это время пустое и включённое. Поэтому «пусто и включено» считаем отказом только вместе с объяснением сайта
    # (уведомление или ошибка API), а без него — лишь когда пусто держится долго: возможно, сайт просто медленно логинит.
    started = time.monotonic()
    empty_since = None
    notices: set[str] = set()
    while time.monotonic() - started < max(25, settings["page_timeout_sec"]):
        state = await auth_state(page, settings)
        if state == "authorized":
            await page.wait_for_load_state("domcontentloaded")
            return "ok"
        if state == "phone":
            return "Сайт снова просит номер телефона"
        if state == "code":
            notices.update(await _texts(page, settings.get("sel_notice")))
            try:
                value = await inp.input_value(timeout=1500)
                busy = bool(await inp.is_disabled(timeout=1500))
            except Exception:  # noqa: BLE001 — форма уже исчезла, сайт переходит дальше
                await page.wait_for_timeout(300)
                continue
            api_failed = (api or {}).get("smsConfirm", {}).get("status", 200) >= 400
            if value != "" or busy:
                empty_since = None
            elif empty_since is None:
                empty_since = time.monotonic()
            elif time.monotonic() - empty_since >= (1.5 if notices or api_failed else 8):
                if await auth_state(page, settings) == "authorized":
                    return "ok"
                reason = await _site_reason(page, settings, api, "smsConfirm", notices)
                return "Код не подошёл" + (f": {reason}" if reason else "")
        await page.wait_for_timeout(300)
    reason = await _site_reason(page, settings, api, "smsConfirm", notices)
    return "Сайт не ответил на ввод кода" + (f": {reason}" if reason else "")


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

    api, stop_watch = _watch_sms_api(page)
    try:
        phone = config.normalize_phone(settings["phone"])
        if state == "phone":
            if not phone:
                phone = await ask_phone()
            await enter_phone(page, settings, phone, log)
            state = await wait_code_form(page, settings, log, api, shot)
            if state == "authorized":
                log("ok", "Сайт сразу авторизовал без кода", {"url": page.url})
                return "phone+code"
            log("ok", "Сайт принял номер — ждём код из СМС", {"url": page.url})

        await shot("code_form")
        attempts = 0
        last_error = ""
        while True:
            code = await ask_code(attempts + 1, last_error)
            outcome = await enter_code(page, settings, code, log, api)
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
                await wait_code_form(page, settings, log, api, shot)
        log("ok", "Авторизация выполнена", {"url": page.url})
        await shot("authorized")
        return "phone+code"
    finally:
        stop_watch()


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
