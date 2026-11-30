"""Хранилище: SQLite в папке data (настройки, журнал событий, история проверок, отправленные окошки)."""

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    run_id  INTEGER,
    level   TEXT NOT NULL,
    step    TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    started        REAL NOT NULL,
    finished       REAL,
    trigger        TEXT NOT NULL,
    status         TEXT NOT NULL,
    slots_found    INTEGER NOT NULL DEFAULT 0,
    messages_sent  INTEGER NOT NULL DEFAULT 0,
    error          TEXT,
    result         TEXT
);
CREATE TABLE IF NOT EXISTS sent_slots (
    key        TEXT PRIMARY KEY,
    ts         REAL NOT NULL,
    date_iso   TEXT,
    date_label TEXT,
    time       TEXT,
    run_id     INTEGER
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_id ON events(id);
"""

MAX_EVENTS = 3000
MAX_SENT_SLOTS = 5000


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, default=str)


class Store:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(data_dir / "bot.db"), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.commit()
        self.settings = self._load_settings()

    # ---------- настройки ----------
    def _load_settings(self) -> dict:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = 'main'").fetchone()
        stored = json.loads(row["value"]) if row else {}
        return config.merge_settings(stored, {"headless": os.environ.get("HEADLESS", "true").lower() != "false"})

    def save_settings(self, new_settings: dict) -> dict:
        validated = config.apply_patch(self.settings, new_settings)
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES('main', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_dumps(validated),),
            )
            self._conn.commit()
        self.settings = validated
        return validated

    # ---------- журнал ----------
    def log(self, level: str, step: str, message: str, details=None, run_id=None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events(ts, run_id, level, step, message, details) VALUES(?, ?, ?, ?, ?, ?)",
                (time.time(), run_id, level, step, message, _dumps(details) if details is not None else None),
            )
            event_id = cur.lastrowid
            self._conn.execute(
                "DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", (MAX_EVENTS,)
            )
            self._conn.commit()
        return event_id

    def events_since(self, since_id: int, limit: int = 300) -> list[dict]:
        """События новее `since_id` (от старых к новым). Если since_id == 0 — последние `limit` событий:
        именно их нужно показать открывшей панель вкладке, а не самые старые записи журнала."""
        since_id = int(since_id or 0)
        with self._lock:
            if since_id <= 0:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE id > (SELECT COALESCE(MAX(id), 0) - ? FROM events) "
                    "ORDER BY id ASC LIMIT ?",
                    (int(limit), int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE id > ? ORDER BY id ASC LIMIT ?", (since_id, int(limit))
                ).fetchall()
        return [self._event(r) for r in rows]

    def events_last(self, limit: int = 300, level: str | None = None) -> list[dict]:
        q = "SELECT * FROM events"
        args: tuple = ()
        if level == "problems":
            q += " WHERE level IN ('warn', 'error')"
        q += " ORDER BY id DESC LIMIT ?"
        args = args + (int(limit),)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        out = [self._event(r) for r in rows]
        out.reverse()  # от старых к новым
        return out

    @staticmethod
    def _event(row) -> dict:
        details = None
        if row["details"] is not None:
            try:
                details = json.loads(row["details"])
            except ValueError:
                details = row["details"]
        return {
            "id": row["id"], "ts": row["ts"], "run_id": row["run_id"], "level": row["level"],
            "step": row["step"], "message": row["message"], "details": details,
        }

    def clear_events(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM events")
            self._conn.commit()

    # ---------- история проверок ----------
    def run_start(self, trigger: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO runs(started, trigger, status) VALUES(?, ?, 'running')", (time.time(), trigger)
            )
            self._conn.commit()
            return cur.lastrowid

    def run_finish(self, run_id: int, status: str, slots_found: int = 0, messages_sent: int = 0,
                   error: str | None = None, result=None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET finished = ?, status = ?, slots_found = ?, messages_sent = ?, error = ?, result = ? "
                "WHERE id = ?",
                (time.time(), status, slots_found, messages_sent, error, _dumps(result) if result is not None else None, run_id),
            )
            self._conn.commit()

    def run_get(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def runs_last(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._run(r) for r in rows]

    @staticmethod
    def _run(row) -> dict:
        result = None
        if row["result"] is not None:
            try:
                result = json.loads(row["result"])
            except ValueError:
                result = None
        return {
            "id": row["id"], "started": row["started"], "finished": row["finished"], "trigger": row["trigger"],
            "status": row["status"], "slots_found": row["slots_found"], "messages_sent": row["messages_sent"],
            "error": row["error"], "result": result,
        }

    def stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS runs, SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors, "
                "COALESCE(SUM(slots_found), 0) AS slots_found, COALESCE(SUM(messages_sent), 0) AS messages_sent "
                "FROM runs"
            ).fetchone()
        return {
            "runs": row["runs"] or 0, "errors": row["errors"] or 0,
            "slots_found": row["slots_found"] or 0, "messages_sent": row["messages_sent"] or 0,
        }

    # ---------- отправленные окошки ----------
    def slot_sent(self, key: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM sent_slots WHERE key = ?", (key,)).fetchone() is not None

    def mark_slot_sent(self, key: str, date_iso: str, date_label: str, time_str: str, run_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO sent_slots(key, ts, date_iso, date_label, time, run_id) VALUES(?, ?, ?, ?, ?, ?)",
                (key, time.time(), date_iso, date_label, time_str, run_id),
            )
            self._conn.execute(
                "DELETE FROM sent_slots WHERE key NOT IN "
                "(SELECT key FROM sent_slots ORDER BY ts DESC LIMIT ?)",
                (MAX_SENT_SLOTS,),
            )
            self._conn.commit()

    def sent_slots(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, ts, date_iso, date_label, time FROM sent_slots ORDER BY ts DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def clear_sent_slots(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sent_slots")
            self._conn.commit()

    # ---------- служебные значения ----------
    def meta_get(self, key: str):
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def meta_set(self, key: str, value) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, _dumps(value)),
            )
            self._conn.commit()
