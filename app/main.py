"""FastAPI-приложение: API панели управления, статическая страница, запуск службы бота."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .bot import BotManager, RunInProgress
from .config import DEFAULTS
from .db import Store
from .security import PanelAuth
from .slots import get_zone
from .telegram import Telegram

APP_DIR = Path(__file__).parent
STATIC_DIR = APP_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", str(APP_DIR.parent / "data")))
COOKIE = "pb_session"
PUBLIC_API = {"/api/login", "/api/health"}
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.png$")


class LoginBody(BaseModel):
    password: str


class PhoneBody(BaseModel):
    phone: str


class CodeBody(BaseModel):
    code: str


def create_app() -> FastAPI:
    state: dict = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "browser-profile").mkdir(parents=True, exist_ok=True)
        store = Store(DATA_DIR)
        zone = get_zone(os.environ.get("TZ", "Europe/Moscow"))
        tg = Telegram(store, lambda *a, **k: None)
        bot = BotManager(store, tg, DATA_DIR, zone)
        tg.log = bot.log  # сообщения клиента Telegram пишем в общий журнал
        state.update(store=store, bot=bot, tg=tg, auth=PanelAuth(DATA_DIR))
        await bot.start()
        try:
            yield
        finally:
            await bot.shutdown()
            await tg.aclose()

    app = FastAPI(title="Бот записи Просебя", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def panel_auth(request: Request, call_next):
        auth: PanelAuth = state.get("auth")
        path = request.url.path
        if auth and auth.required and path.startswith("/api/") and path not in PUBLIC_API:
            if not auth.valid(request.cookies.get(COOKIE)):
                return JSONResponse({"detail": "Требуется вход в панель", "auth_required": True}, status_code=401)
        response = await call_next(request)
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    def bot() -> BotManager:
        return state["bot"]

    def store() -> Store:
        return state["store"]

    def tg() -> Telegram:
        return state["tg"]

    # ---------- страница и вход ----------
    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/api/health")
    async def health():
        return {"ok": True, "version": __version__, "state": bot().state}

    @app.post("/api/login")
    async def login(body: LoginBody):
        auth: PanelAuth = state["auth"]
        if not auth.check_password(body.password):
            await asyncio.sleep(1)
            raise HTTPException(status_code=401, detail="Неверный пароль")
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, auth.token(), httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
        return resp

    @app.post("/api/logout")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE)
        return resp

    # ---------- состояние ----------
    @app.get("/api/status")
    async def status(since: int = 0, limit: int = 200):
        snap = bot().snapshot(since, max(1, min(limit, 1000)))
        snap["auth_required"] = bool(state["auth"] and state["auth"].required)
        snap["version"] = __version__
        return snap

    @app.get("/api/logs")
    async def logs(limit: int = 300, level: str = "all"):
        return {"events": store().events_last(max(1, min(limit, 2000)), None if level == "all" else level)}

    @app.post("/api/logs/clear")
    async def logs_clear():
        store().clear_events()
        bot().log("info", "Обслуживание", "Журнал очищен")
        return {"ok": True}

    @app.get("/api/runs")
    async def runs(limit: int = 50):
        return {"runs": store().runs_last(max(1, min(limit, 500)))}

    @app.get("/api/slots_sent")
    async def slots_sent():
        return {"items": store().sent_slots(500)}

    @app.post("/api/slots_sent/clear")
    async def slots_sent_clear():
        store().clear_sent_slots()
        bot().log("info", "Обслуживание", "Список отправленных окошек очищен")
        return {"ok": True}

    # ---------- настройки ----------
    @app.get("/api/settings")
    async def get_settings():
        return {"settings": dict(store().settings), "defaults": dict(DEFAULTS)}

    @app.post("/api/settings")
    async def save_settings(body: dict):
        try:
            new = store().save_settings(body)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        bot().settings_changed()
        bot().log("info", "Настройки", "Настройки сохранены", {"keys": sorted(k for k in body if k in new)})
        return {"ok": True, "settings": dict(new)}

    # ---------- управление ботом ----------
    @app.post("/api/bot/enable")
    async def enable():
        await bot().set_enabled(True)
        return {"ok": True}

    @app.post("/api/bot/disable")
    async def disable():
        await bot().set_enabled(False)
        return {"ok": True}

    @app.post("/api/bot/run")
    async def run_now():
        try:
            await bot().run_now()
        except RunInProgress as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True}

    @app.post("/api/bot/stop")
    async def stop_run():
        stopped = await bot().stop_run()
        if not stopped:
            raise HTTPException(status_code=409, detail="Сейчас нет выполняемой проверки")
        return {"ok": True}

    @app.post("/api/bot/restart")
    async def restart_run():
        await bot().restart_run()
        return {"ok": True}

    # ---------- телефон и код ----------
    @app.post("/api/auth/phone")
    async def auth_phone(body: PhoneBody):
        try:
            accepted = await bot().submit_phone(body.phone)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if not accepted:
            raise HTTPException(status_code=409, detail="Бот сейчас не ждёт номер телефона")
        return {"ok": True}

    @app.post("/api/auth/code")
    async def auth_code(body: CodeBody):
        try:
            accepted = await bot().submit_code(body.code)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if not accepted:
            raise HTTPException(status_code=409, detail="Бот сейчас не ждёт код из СМС")
        return {"ok": True}

    # ---------- Telegram ----------
    @app.post("/api/telegram/test")
    async def telegram_test():
        ok, err, _ = await tg().send_test(store().settings)
        bot().log("ok" if ok else "error", "Telegram", "Тестовое сообщение доставлено" if ok else f"Тест не пройден: {err}")
        return {"ok": ok, "error": err}

    @app.post("/api/telegram/me")
    async def telegram_me():
        ok, data = await tg().get_me(store().settings)
        if not ok:
            return {"ok": False, "error": data}
        return {"ok": True, "bot": {"username": data.get("username"), "first_name": data.get("first_name")}}

    @app.get("/api/telegram/chats")
    async def telegram_chats():
        chats, err = await tg().recent_chats(store().settings)
        if err:
            raise HTTPException(status_code=422, detail=err) from None
        return {"chats": chats}

    # ---------- обслуживание (режим разработчика) ----------
    @app.post("/api/session/reset")
    async def session_reset():
        try:
            bot().reset_session()
        except RunInProgress as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ok": True}

    @app.post("/api/screenshot")
    async def screenshot_now():
        shot = await bot().screenshot_now()
        if not shot:
            raise HTTPException(status_code=409, detail="Браузер сейчас закрыт — скриншот доступен только во время проверки")
        return {"ok": True, "screenshot": shot}

    @app.get("/api/screenshots")
    async def screenshots_list():
        files = sorted((DATA_DIR / "screenshots").glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        return {"items": [{"name": p.name, "ts": p.stat().st_mtime, "size": p.stat().st_size} for p in files[:60]]}

    @app.get("/api/screenshots/{name}")
    async def screenshot_file(name: str):
        if not _SAFE_NAME.match(name):
            raise HTTPException(status_code=404, detail="Не найдено")
        path = DATA_DIR / "screenshots" / name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Не найдено")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})

    return app


app = create_app()
