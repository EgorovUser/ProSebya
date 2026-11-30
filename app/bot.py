"""Менеджер бота: планировщик по расписанию, состояние «ожидание → проверка → ожидание»,
запрос телефона и кода у пользователя, отправка уведомлений."""

import asyncio
import json
import random
import shutil
import time
import traceback
from datetime import timedelta
from pathlib import Path

from playwright.async_api import async_playwright

from . import browser, config
from .slots import (
    describe_window, grouped_lines, in_window, next_allowed, now_local, render_template, slot_values,
)

STEP_NAMES = [
    "Запуск браузера", "Страница входа", "Авторизация", "Страница специалиста",
    "Сбор окошек", "Отправка уведомлений", "Готово",
]
STATES = {
    "off": "Бот выключен",
    "idle": "Ожидание проверки",
    "running": "Идёт проверка",
    "need_phone": "Нужен номер телефона",
    "need_code": "Нужен код из СМС",
}
TRIGGER_NAMES = {"schedule": "по расписанию", "manual": "вручную", "startup": "при старте"}
ERROR_NOTIFY_COOLDOWN = 3600  # не чаще раза в час одно и то же сообщение об ошибке
SCREENSHOTS_KEEP = 40


class BotAbort(Exception):
    """Проверка прервана: пользователь не ввёл телефон/код."""


class RunInProgress(Exception):
    """Проверка уже идёт."""


class BotManager:
    def __init__(self, store, tg, data_dir: Path, zone):
        self.store = store
        self.tg = tg
        self.data_dir = Path(data_dir)
        self.profile_dir = self.data_dir / "browser-profile"
        self.cookies_file = self.data_dir / "session_cookies.json"
        self.shots_dir = self.data_dir / "screenshots"
        self.zone = zone
        self.shots_dir.mkdir(parents=True, exist_ok=True)

        self.state = "off"
        self.state_since = time.time()
        self.step_text = ""
        self.steps: list[dict] = []
        self.next_run_at: float | None = None
        self.current_run: dict | None = None
        self.last_run: dict | None = None
        self.last_slots: list[dict] = []
        self.last_screenshot: dict | None = None
        self.page = None
        self.telegram_error: str | None = None

        self._wake = asyncio.Event()
        self._wake_reason = ""
        self._loop_task: asyncio.Task | None = None
        self._run_task: asyncio.Task | None = None
        self._phone_future: asyncio.Future | None = None
        self._code_future: asyncio.Future | None = None
        self._code_attempt = 0
        self._code_error = ""
        self._auth_deadline: float | None = None
        self._reset_profile_after_run = False
        self._last_error_text = ""
        self._last_error_ts = 0.0
        self._off_logged = False
        self._no_days_logged = False

    # ================= журнал =================
    def log(self, level: str, step: str, message: str, details=None) -> None:
        run_id = self.current_run["id"] if self.current_run else None
        self.store.log(level, step, message, details, run_id)

    def _step(self, index: int, status: str = "active") -> None:
        if 0 <= index < len(self.steps):
            if status == "active":
                for st in self.steps[:index]:  # предыдущие шаги считаются выполненными
                    if st["status"] == "active":
                        st["status"] = "done"
            self.steps[index]["status"] = status
            self.steps[index]["ts"] = time.time()
            self.step_text = self.steps[index]["name"]

    def _reset_steps(self) -> None:
        self.steps = [{"name": n, "status": "pending", "ts": None} for n in STEP_NAMES]
        self.step_text = ""

    def _finish_steps(self, failed_index: int | None, active_status: str = "skipped") -> int | None:
        """Помечает оставшиеся шаги. Возвращает индекс шага, на котором произошёл сбой."""
        failed = None
        for i, st in enumerate(self.steps):
            if st["status"] == "active":
                if i == failed_index:
                    st["status"], failed = "failed", i
                else:
                    st["status"] = active_status
            elif st["status"] == "pending":
                st["status"] = "skipped"
        return failed

    # ================= запуск и остановка службы =================
    async def start(self) -> None:
        last = self.store.runs_last(1)
        if last:
            self.last_run = last[0]
            self.last_slots = self._slots_from_result(last[0].get("result"))
        self._loop_task = asyncio.create_task(self._scheduler(), name="bot-scheduler")

    async def shutdown(self) -> None:
        for task in (self._loop_task, self._run_task):
            if task and not task.done():
                task.cancel()
        for task in (self._loop_task, self._run_task):
            if task:
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    @property
    def settings(self) -> dict:
        return self.store.settings

    def is_running(self) -> bool:
        return self._run_task is not None and not self._run_task.done()

    # ================= планировщик =================
    def _wake_up(self, reason: str) -> None:
        self._wake_reason = reason
        self._wake.set()

    async def _wait_wake(self, delay: float | None) -> str:
        self._wake.clear()
        if delay is None:
            await self._wake.wait()
        else:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.0, delay))
            except asyncio.TimeoutError:
                return "timeout"
        return self._wake_reason or "wake"

    async def _scheduler(self) -> None:
        self.log("info", "Планировщик", "Служба бота запущена")
        first = True
        while True:
            try:
                s = self.settings
                if not s["bot_enabled"]:
                    if not self._off_logged:
                        self.log("info", "Планировщик", "Бот выключен — проверки не выполняются")
                        self._off_logged = True
                    self.state, self.next_run_at = "off", None
                    first = True
                    await self._wait_wake(None)
                    continue
                self._off_logged = False
                now = now_local(self.zone)
                trigger = "startup" if first else "schedule"
                if first and s["run_on_start"]:
                    target = now
                else:
                    target = now + timedelta(minutes=s["interval_min"])
                    if s["jitter_sec"]:
                        target += timedelta(seconds=random.uniform(-s["jitter_sec"], s["jitter_sec"]))
                target = next_allowed(target, s)
                if target is None:
                    if not self._no_days_logged:
                        self.log("warn", "Планировщик", "В расписании не выбран ни один день недели — проверки не выполняются")
                        self._no_days_logged = True
                    self.state, self.next_run_at = "idle", None
                    await self._wait_wake(60)
                    continue
                self._no_days_logged = False
                self.next_run_at = target.timestamp()
                if not self.is_running():
                    self.state = "idle"
                delay = (target - now_local(self.zone)).total_seconds()
                reason = await self._wait_wake(delay)
                first = False
                if reason != "timeout":
                    continue  # настройки изменились — пересчитаем время заново
                if not self.settings["bot_enabled"] or self.is_running():
                    continue
                self._start_run(trigger)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log("error", "Планировщик", f"Сбой планировщика: {exc}", {"trace": traceback.format_exc()})
                await asyncio.sleep(5)

    # ================= управление =================
    async def set_enabled(self, enabled: bool) -> None:
        self.store.save_settings({"bot_enabled": bool(enabled)})
        self.log("info", "Управление", "Бот включён" if enabled else "Бот выключен")
        if not enabled:
            await self.stop_run("Бот выключен — текущая проверка остановлена")
        self._wake_up("enabled" if enabled else "disabled")

    async def run_now(self) -> None:
        if self.is_running():
            raise RunInProgress("Проверка уже выполняется")
        self._start_run("manual")

    def _start_run(self, trigger: str) -> None:
        if self.is_running():
            raise RunInProgress("Проверка уже выполняется")
        self._run_task = asyncio.create_task(self._run(trigger), name=f"bot-run-{trigger}")

    async def stop_run(self, reason: str = "Остановлен пользователем") -> bool:
        if not self.is_running():
            return False
        self.log("warn", "Управление", reason)
        self._run_task.cancel()
        try:
            await self._run_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        return True

    async def restart_run(self) -> None:
        """«Запросить код заново»: останавливает текущую проверку и сразу запускает новую."""
        if self.is_running():
            self._run_task.cancel()
            try:
                await self._run_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            await asyncio.sleep(0.3)
        self._start_run("manual")

    def settings_changed(self) -> None:
        """Вызывается после сохранения настроек, чтобы планировщик пересчитал время."""
        self._wake_up("settings")

    # ================= ввод телефона и кода =================
    async def submit_phone(self, raw: str, source: str = "panel") -> bool:
        digits = config.normalize_phone(raw)
        if not digits:
            raise ValueError("Телефон должен содержать 10 цифр после +7")
        fut = self._phone_future
        if fut is None or fut.done():
            return False
        self.store.save_settings({"phone": digits})
        self.log("ok", "Авторизация", f"Номер телефона получен ({source}): {config.mask_phone(digits)}")
        fut.set_result(digits)
        return True

    async def submit_code(self, raw: str, source: str = "panel") -> bool:
        digits = "".join(ch for ch in str(raw) if ch.isdigit())
        if len(digits) != 4:
            raise ValueError("Код должен состоять из 4 цифр")
        fut = self._code_future
        if fut is None or fut.done():
            return False
        self.log("ok", "Авторизация", f"Код из СМС получен ({source})")
        fut.set_result(digits)
        return True

    async def _ask_phone(self) -> str:
        s = self.settings
        self._code_error = ""
        self.state, self.state_since = "need_phone", time.time()
        self._auth_deadline = time.time() + s["phone_wait_min"] * 60
        self._phone_future = asyncio.get_running_loop().create_future()
        self.log("warn", "Авторизация", "Нужен номер телефона — ждём ввода на панели или в Telegram")
        await self.tg.notify_need_phone(s)
        try:
            return await asyncio.wait_for(self._phone_future, timeout=s["phone_wait_min"] * 60)
        except asyncio.TimeoutError:
            raise BotAbort(f"Номер телефона не введён за {s['phone_wait_min']} мин — проверка отменена") from None
        finally:
            self._phone_future = None
            self._auth_deadline = None
            if self.state == "need_phone":
                self.state = "running"

    async def _ask_code(self, attempt: int, error: str) -> str:
        s = self.settings
        self._code_attempt, self._code_error = attempt, error or ""
        self.state, self.state_since = "need_code", time.time()
        self._auth_deadline = time.time() + s["code_wait_min"] * 60
        self._code_future = asyncio.get_running_loop().create_future()
        self.log("warn", "Авторизация", f"Ждём код из СМС (попытка {attempt})" + (f": {error}" if error else ""))
        await self._shot("need_code")
        listener = None
        if self.tg.configured(s):
            listener = asyncio.create_task(self.tg.listen_code(self._code_future, s, self._auth_deadline + 5))
            listener.add_done_callback(self._log_task_exception)
        await self.tg.notify_need_code(s, config.mask_phone(s.get("phone", "")), attempt, error)
        try:
            return await asyncio.wait_for(self._code_future, timeout=s["code_wait_min"] * 60)
        except asyncio.TimeoutError:
            raise BotAbort(f"Код из СМС не введён за {s['code_wait_min']} мин — проверка отменена") from None
        finally:
            self._code_future = None
            self._auth_deadline = None
            if listener:
                listener.cancel()
            if self.state == "need_code":
                self.state = "running"

    def _log_task_exception(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            self.log("error", "Telegram", f"Сбой фоновой задачи Telegram: {exc}", {"trace": traceback.format_exception(exc)})

    # ================= скриншоты =================
    async def _shot(self, tag: str) -> None:
        if self.page is None:
            return
        name = f"{int(time.time())}_{tag}.png"
        try:
            await asyncio.wait_for(self.page.screenshot(path=str(self.shots_dir / name), full_page=False), timeout=15)
        except Exception:  # noqa: BLE001
            return
        self.last_screenshot = {"name": name, "ts": time.time()}
        files = sorted(self.shots_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[SCREENSHOTS_KEEP:]:
            try:
                old.unlink()
            except OSError:
                pass

    async def screenshot_now(self) -> dict | None:
        await self._shot("manual")
        return self.last_screenshot

    def reset_session(self) -> None:
        """Удаляет профиль браузера (cookie) — следующий запуск попросит телефон и код заново."""
        if self.is_running():
            raise RunInProgress("Дождитесь окончания проверки")
        self._drop_session_files()
        self.log("warn", "Обслуживание", "Сессия сброшена: профиль браузера удалён, потребуется новый вход")

    # ================= уведомления =================
    @staticmethod
    def _slot_view(date_entry: dict, slot: dict) -> dict:
        return {
            "date": date_entry["label"], "rel": date_entry.get("rel", ""), "iso": date_entry.get("iso"),
            "weekday": date_entry.get("weekday", ""), "group": slot["group"], "time": slot["time"],
        }

    @staticmethod
    def _slots_from_result(result) -> list[dict]:
        out = []
        for d in (result or {}).get("dates", []):
            for slot in d.get("slots", []):
                out.append({"date": d["label"], "rel": d.get("rel", ""), "iso": d.get("iso"), "weekday": d.get("weekday", ""),
                            "group": slot["group"], "time": slot["time"]})
        return out

    async def _notify(self, result: dict) -> int:
        s = self.settings
        all_slots = [(d, slot) for d in result["dates"] for slot in d["slots"]]
        self.last_slots = [self._slot_view(d, slot) for d, slot in all_slots]
        if not self.tg.configured(s):
            self.telegram_error = "not_configured"
            self.log("warn", "Уведомления", "Telegram не настроен (нет токена бота или ID получателя) — сообщения не отправлены")
            return 0

        if not all_slots:
            if s["notify_empty"]:
                ok, err, _ = await self.tg.send_message(s, s["msg_template_empty"])
                self.log("ok" if ok else "error", "Уведомления", "Отправлено сообщение «нет окошек»" if ok else f"Сообщение не отправлено: {err}")
                return 1 if ok else 0
            self.log("info", "Уведомления", "Свободных окошек нет — сообщение не требуется")
            return 0

        items = []
        for d, slot in all_slots:
            key = f"{d.get('iso') or d['label']}|{slot['time']}"
            if s["dedupe_slots"] and self.store.slot_sent(key):
                continue
            items.append((d, slot, key))
        if not items:
            self.log("info", "Уведомления", f"Новых окошек нет — все {len(all_slots)} уже отправлялись ранее")
            return 0

        run_id = self.current_run["id"] if self.current_run else None
        sent = 0
        self.telegram_error = None
        if s["notify_mode"] == "grouped":
            values = {"count": len(items), "list": grouped_lines([(d, slot) for d, slot, _ in items], s), "url": s["specialist_url"], "panel_url": s["panel_url"]}
            ok, err, _ = await self.tg.send_message(s, render_template(s["msg_template_grouped"], values))
            if ok:
                sent = 1
                for d, slot, key in items:
                    self.store.mark_slot_sent(key, d.get("iso") or "", d["label"], slot["time"], run_id)
                self.log("ok", "Уведомления", f"Отправлено одно сообщение со списком: {len(items)} окошек")
            else:
                self.telegram_error = err
                self.log("error", "Уведомления", f"Сообщение не отправлено: {err}")
            return sent

        for d, slot, key in items:
            text = render_template(s["msg_template"], slot_values(d, slot, s))
            ok, err, fatal = await self.tg.send_message(s, text)
            if ok:
                sent += 1
                self.store.mark_slot_sent(key, d.get("iso") or "", d["label"], slot["time"], run_id)
                self.log("ok", "Уведомления", f"Сообщение отправлено: {d['label']} {slot['time']}" + (f" ({slot['group']})" if slot["group"] else ""))
            else:
                self.telegram_error = err
                self.log("error", "Уведомления", f"Сообщение не отправлено ({d['label']} {slot['time']}): {err}")
                if fatal:
                    break
        return sent

    async def _notify_error(self, error: str) -> None:
        s = self.settings
        if not s["notify_errors"] or not self.tg.configured(s):
            return
        now = time.time()
        if error == self._last_error_text and now - self._last_error_ts < ERROR_NOTIFY_COOLDOWN:
            return
        self._last_error_text, self._last_error_ts = error, now
        await self.tg.send_message(s, render_template(s["msg_template_error"], {"error": error}))

    # ================= проверка =================
    async def _launch_browser(self):
        s = self.settings
        pw = await async_playwright().start()
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=bool(s["headless"]),
            locale="ru-RU",
            timezone_id=str(self.zone),
            viewport={"width": 1280, "height": 900},
            user_agent=s["user_agent"] or None,
            slow_mo=int(s["slow_mo_ms"]),
            args=[
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--lang=ru-RU",
            ],
            ignore_default_args=["--enable-automation"],
        )
        # Сессионные cookie (без срока действия) Chromium не хранит между запусками —
        # восстанавливаем их из файла, сохранённого после прошлой проверки.
        if self.cookies_file.exists():
            try:
                cookies = json.loads(self.cookies_file.read_text()).get("cookies", [])
                if cookies:
                    await context.add_cookies(cookies)
                    self.log("info", "Браузер", f"Восстановлено cookie прошлой сессии: {len(cookies)}")
            except Exception as exc:  # noqa: BLE001
                self.log("warn", "Браузер", f"Не удалось восстановить cookie: {exc}")
        return pw, context

    async def _save_cookies(self, context) -> None:
        try:
            state = await asyncio.wait_for(context.storage_state(), timeout=10)
            self.cookies_file.write_text(json.dumps({"cookies": state.get("cookies", [])}))
        except Exception:  # noqa: BLE001
            pass

    def _drop_session_files(self) -> None:
        shutil.rmtree(self.profile_dir, ignore_errors=True)
        try:
            self.cookies_file.unlink()
        except OSError:
            pass

    async def _run(self, trigger: str) -> None:
        run_id = self.store.run_start(trigger)
        self.current_run = {"id": run_id, "started": time.time(), "trigger": trigger}
        self._reset_steps()
        self.state, self.state_since = "running", time.time()
        self.telegram_error = None
        self.log("info", "Проверка", f"Запуск проверки ({TRIGGER_NAMES.get(trigger, trigger)})")
        pw = context = None
        try:
            self._step(0)
            pw, context = await self._launch_browser()
            page = context.pages[0] if context.pages else await context.new_page()
            self.page = page

            self._step(1)
            state = await browser.open_sign_in(page, self.settings, self._blog, self._shot)

            self._step(2)
            method = await browser.complete_login(page, self.settings, state, self._blog, self._ask_phone, self._ask_code, self._shot)
            if method == "phone+code":
                self.log("ok", "Авторизация", "Вход выполнен: телефон и код приняты")
            self.steps[1]["status"], self.steps[2]["status"] = "done", "done"

            self._step(3)
            await browser.open_specialist(page, self.settings, self._blog, self._shot)
            self.steps[3]["status"] = "done"

            self._step(4)
            result = await browser.collect_slots(page, self.settings, self._blog, self._shot, self.zone)
            result["auth_method"] = method
            self.steps[4]["status"] = "done"
            self.log("ok", "Сбор окошек", "Свободных окошек нет" if result["empty"] else f"Найдено свободных окошек: {result['count']}")

            self._step(5)
            sent = await self._notify(result)
            self.steps[5]["status"] = "done"
            self._step(6, "done")
            self.store.run_finish(run_id, "ok", result["count"], sent, None, result)
            self.log("ok", "Проверка", f"Проверка завершена: окошек {result['count']}, сообщений отправлено {sent}")
            self.last_run = self.store.run_get(run_id)
            self.last_slots = self._slots_from_result(result)
        except asyncio.CancelledError:
            self._finish_steps(None, active_status="cancelled")
            self.store.run_finish(run_id, "cancelled", error="Остановлен пользователем")
            self.last_run = self.store.run_get(run_id)
            self.log("warn", "Проверка", "Проверка остановлена")
        except BotAbort as exc:
            self._finish_steps(2)
            self.store.run_finish(run_id, "aborted", error=str(exc))
            self.last_run = self.store.run_get(run_id)
            self.log("warn", "Проверка", str(exc))
        except browser.NotAuthorized as exc:
            self._reset_profile_after_run = True  # сессия устарела — следующий запуск попросит телефон заново
            await self._handle_error(run_id, 3, exc)
        except Exception as exc:  # noqa: BLE001
            active = next((i for i, st in enumerate(self.steps) if st["status"] == "active"), None)
            await self._handle_error(run_id, active, exc)
        finally:
            self.page = None
            if context is not None:
                if not self._reset_profile_after_run:
                    await self._save_cookies(context)
                await browser.close_context(context)
            if pw is not None:
                try:
                    await pw.stop()
                except Exception:  # noqa: BLE001
                    pass
            if self._reset_profile_after_run:
                self._drop_session_files()
                self._reset_profile_after_run = False
            self.current_run = None
            self.state = "idle" if self.settings["bot_enabled"] else "off"
            self.state_since = time.time()
            self._wake_up("run_finished")

    async def _handle_error(self, run_id: int, index, exc: Exception) -> None:
        failed_index = self._finish_steps(index if index is not None and self.steps[index]["status"] == "active" else None)
        error = str(exc) or exc.__class__.__name__
        details = {"type": exc.__class__.__name__, "trace": traceback.format_exc()}
        details.update(getattr(exc, "details", None) or {})  # например, ответ API сайта из BrowserError
        self.log("error", self.steps[failed_index]["name"] if failed_index is not None else "Проверка",
                 f"Ошибка: {error}", details)
        await self._shot("error")
        self.store.run_finish(run_id, "error", error=error)
        self.last_run = self.store.run_get(run_id)
        self.last_slots = []
        try:
            await self._notify_error(error)
        except Exception:  # noqa: BLE001
            pass

    def _blog(self, level: str, message: str, details=None) -> None:
        step = self.step_text or "Браузер"
        self.log(level, step, message, details)

    # ================= снимок состояния для API =================
    def snapshot(self, since_event: int = 0, log_limit: int = 200) -> dict:
        s = self.settings
        now = now_local(self.zone)
        return {
            "now": time.time(),
            "tz": str(self.zone),
            "enabled": bool(s["bot_enabled"]),
            "state": self.state,
            "state_text": STATES.get(self.state, self.state),
            "state_since": self.state_since,
            "step": self.step_text,
            "steps": list(self.steps),
            "next_run_at": self.next_run_at,
            "in_schedule": in_window(now, s["time_from"], s["time_to"]) and now.weekday() in set(s["work_days"]),
            "schedule_text": describe_window(s),
            "interval_min": s["interval_min"],
            "running": self.is_running(),
            "current_run": dict(self.current_run) if self.current_run else None,
            "last_run": self.last_run,
            "last_slots": self.last_slots,
            "stats": self.store.stats(),
            "auth": {
                "need_phone": self.state == "need_phone",
                "need_code": self.state == "need_code",
                "phone_set": bool(s["phone"]),
                "phone_masked": config.mask_phone(s["phone"]),
                "code_attempt": self._code_attempt,
                "code_error": self._code_error,
                "max_code_attempts": s["max_code_attempts"],
                "deadline": self._auth_deadline,
            },
            "telegram": {
                "configured": self.tg.configured(s),
                "bot_username": self.tg.bot_username,
                "error": self.telegram_error,
            },
            "screenshot": self.last_screenshot,
            "logs": self.store.events_since(since_event, log_limit),
        }
