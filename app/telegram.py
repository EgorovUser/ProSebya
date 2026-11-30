"""Клиент Telegram Bot API: отправка сообщений, getMe, приём кода из СМС ответом в чате."""

import asyncio
import re

import httpx

from .slots import render_template

CODE_RE = re.compile(r"^\s*(\d{4})\s*$")
MAX_LEN = 4000


class Telegram:
    def __init__(self, store, log):
        self.store = store
        self.log = log  # callable(level, step, message, details=None)
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=10.0))
        self.bot_username = store.meta_get("bot_username")
        self.last_error = None

    @staticmethod
    def configured(settings: dict) -> bool:
        return bool(settings.get("tg_token") and settings.get("tg_chat_id"))

    # ---------- низкоуровневый вызов ----------
    async def call(self, settings: dict, method: str, payload: dict | None = None, *,
                   read_timeout: float | None = None) -> tuple[bool, object, str | None, bool]:
        """Возвращает (ok, result, текст_ошибки, фатальная_ошибка)."""
        base = settings["tg_api_base"].rstrip("/") + "/bot" + settings["tg_token"]
        timeout = httpx.Timeout(read_timeout + 5, connect=10.0) if read_timeout else None
        try:
            resp = await self._client.post(base + "/" + method, json=payload or {}, timeout=timeout)
        except httpx.HTTPError as exc:
            self.last_error = f"Нет связи с Telegram: {exc.__class__.__name__}"
            return False, None, self.last_error, False
        try:
            data = resp.json()
        except ValueError:
            self.last_error = f"Telegram вернул не JSON (HTTP {resp.status_code})"
            return False, None, self.last_error, resp.status_code in (401, 403)
        if not data.get("ok"):
            desc = str(data.get("description") or f"HTTP {resp.status_code}")
            low = desc.lower()
            fatal = resp.status_code in (401, 403) or any(
                x in low for x in ("chat not found", "bot was blocked", "user is deactivated", "not enough rights")
            )
            if resp.status_code == 429 and not fatal:
                retry_after = float((data.get("parameters") or {}).get("retry_after", 3))
                await asyncio.sleep(min(retry_after, 30) + 0.5)
                return await self.call(settings, method, payload, read_timeout=read_timeout)
            self.last_error = desc
            return False, None, desc, fatal
        self.last_error = None
        return True, data.get("result"), None, False

    # ---------- отправка ----------
    async def send_message(self, settings: dict, text: str, *, parse_mode: str | None = "HTML") -> tuple[bool, str | None, bool]:
        """Отправляет сообщение. При ошибке разбора HTML повторяет без форматирования."""
        if not self.configured(settings):
            return False, "Telegram не настроен (нет токена бота или ID получателя)", False
        payload = {"chat_id": settings["tg_chat_id"], "text": text[:MAX_LEN]}
        if settings.get("tg_topic_id"):
            try:
                payload["message_thread_id"] = int(settings["tg_topic_id"])
            except ValueError:
                pass
        if parse_mode:
            payload["parse_mode"] = parse_mode
        ok, _, err, fatal = await self.call(settings, "sendMessage", payload)
        if not ok and parse_mode and err and ("parse" in err.lower() or "entities" in err.lower()):
            payload.pop("parse_mode", None)
            ok, _, err, fatal = await self.call(settings, "sendMessage", payload)
        if not ok and err and "too long" in err.lower():
            payload["text"] = text[:MAX_LEN]
            ok, _, err, fatal = await self.call(settings, "sendMessage", payload)
        if not ok:
            self.log("error", "Telegram", f"Сообщение не отправлено: {err}", {"text": text[:300]})
        return ok, err, fatal

    async def get_me(self, settings: dict) -> tuple[bool, dict | str]:
        ok, result, err, _ = await self.call(settings, "getMe")
        if not ok:
            return False, err or "Неизвестная ошибка"
        self.bot_username = result.get("username")
        self.store.meta_set("bot_username", self.bot_username)
        return True, result

    async def get_updates(self, settings: dict, offset: int | None, timeout: float) -> tuple[bool, list, str | None]:
        if not settings.get("tg_token"):
            return False, [], "Не указан токен бота"
        base = settings["tg_api_base"].rstrip("/") + "/bot" + settings["tg_token"]
        params = {"timeout": int(timeout), "allowed_updates": "message"}
        if offset is not None:
            params["offset"] = offset
        try:
            resp = await self._client.get(base + "/getUpdates", params=params, timeout=httpx.Timeout(timeout + 10, connect=10.0))
        except httpx.HTTPError as exc:
            return False, [], f"Нет связи с Telegram: {exc.__class__.__name__}"
        try:
            data = resp.json()
        except ValueError:
            return False, [], f"Telegram вернул не JSON (HTTP {resp.status_code})"
        if not data.get("ok"):
            return False, [], str(data.get("description") or f"HTTP {resp.status_code}")
        return True, list(data.get("result") or []), None

    async def recent_chats(self, settings: dict) -> tuple[list[dict], str | None]:
        """Последние чаты, писавшие боту, — чтобы было проще узнать свой ID."""
        ok, updates, err = await self.get_updates(settings, None, 0)
        if not ok:
            return [], err
        chats: dict[str, dict] = {}
        for upd in sorted(updates, key=lambda u: u.get("update_id", 0)):
            msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post") or {}
            chat = msg.get("chat") or {}
            sender = msg.get("from") or {}
            if not chat:
                continue
            cid = str(chat.get("id"))
            name = chat.get("title") or " ".join(x for x in (sender.get("first_name"), sender.get("last_name")) if x) or "—"
            chats[cid] = {
                "chat_id": cid, "user_id": str(sender.get("id")) if sender.get("id") else None,
                "type": chat.get("type"), "name": name, "username": chat.get("username") or sender.get("username"),
                "text": (msg.get("text") or "")[:60], "ts": msg.get("date"),
            }
        return list(chats.values()), None

    # ---------- приём кода из СМС ----------
    async def listen_code(self, future: asyncio.Future, settings: dict, deadline: float) -> None:
        """Ждёт сообщение из чата получателя с 4-значным кодом и закрывает future."""
        chat_id = str(settings["tg_chat_id"]).strip()
        topic_id = settings.get("tg_topic_id")
        # подтверждаем всё, что пришло раньше, чтобы старое сообщение не принято за код
        offset = 0
        ok, updates, err = await self.get_updates(settings, -1, 0)
        if not ok:
            if err and "webhook" in err.lower():
                self.log("warn", "Telegram", "Приём кода через Telegram недоступен: у бота настроен webhook. Введите код в панели.")
            else:
                self.log("warn", "Telegram", f"Приём кода через Telegram недоступен: {err}")
            return
        if updates:
            offset = max(u.get("update_id", 0) for u in updates) + 1
        self.log("info", "Telegram", "Ждём код из СМС ответом в Telegram")
        while not future.done() and asyncio.get_running_loop().time() < deadline:
            ok, updates, err = await self.get_updates(settings, offset, 5)
            if not ok:
                if err and ("webhook" in err.lower() or "409" in err):
                    self.log("warn", "Telegram", f"Приём кода через Telegram остановлен: {err}")
                    return
                await asyncio.sleep(2)
                continue
            for upd in updates:
                offset = max(offset, upd.get("update_id", 0) + 1)
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                if str(chat.get("id")) != chat_id:
                    continue
                if topic_id and str(msg.get("message_thread_id")) != str(topic_id):
                    continue
                text = msg.get("text") or ""
                m = CODE_RE.match(text)
                if m and not future.done():
                    self.log("info", "Telegram", "Код из СМС получен из Telegram")
                    future.set_result(m.group(1))
                    return
        return

    # ---------- служебные уведомления ----------
    @staticmethod
    def _panel_hint(settings: dict) -> str:
        """«по адресу …» или «на странице управления» — куда идти, чтобы что-то ввести."""
        url = settings.get("panel_url")
        return f"по адресу {url}" if url else "на странице управления"

    async def notify_need_phone(self, settings: dict) -> None:
        if not self.configured(settings):
            return
        text = (
            "📱 <b>Нужен номер телефона</b>\n\n"
            "Бот не авторизован на сайте записи. Введите номер телефона "
            f"{self._panel_hint(settings)} — на него придёт код из СМС."
        )
        await self.send_message(settings, text)

    async def notify_need_code(self, settings: dict, phone_masked: str, attempt: int, error: str) -> None:
        if not self.configured(settings):
            return
        lines = ["🔐 <b>Нужен код из СМС</b>"]
        if error:
            lines.append(f"\n⚠️ {render_template(error, {}, html_escape=True)}")
        lines.append(
            f"\nКод отправлен на {phone_masked}. Пришлите его в ответ этим ботом (4 цифры) "
            f"или введите {self._panel_hint(settings)}."
        )
        if attempt > 1:
            lines.append(f"\nПопытка {attempt}.")
        await self.send_message(settings, "\n".join(lines))

    async def send_test(self, settings: dict) -> tuple[bool, str | None]:
        text = "✅ Тестовое сообщение\n\nБот записи подключён, уведомления работают."
        return await self.send_message(settings, text)

    async def aclose(self) -> None:
        await self._client.aclose()
