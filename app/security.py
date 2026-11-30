"""Вход в панель по паролю (необязательный). Пароль задаётся переменной окружения PANEL_PASSWORD."""

import hashlib
import hmac
import os
import secrets
from pathlib import Path


class PanelAuth:
    def __init__(self, data_dir: Path):
        self.password = os.environ.get("PANEL_PASSWORD", "").strip()
        secret_file = Path(data_dir) / ".secret"
        try:
            self.secret = secret_file.read_bytes()
            if not self.secret:
                raise ValueError("empty")
        except (OSError, ValueError):
            self.secret = secrets.token_bytes(32)
            try:
                secret_file.write_bytes(self.secret)
                secret_file.chmod(0o600)
            except OSError:
                pass

    @property
    def required(self) -> bool:
        return bool(self.password)

    def check_password(self, password: str) -> bool:
        return hmac.compare_digest((password or "").encode(), self.password.encode())

    def token(self) -> str:
        return hmac.new(self.secret, b"panel-session", hashlib.sha256).hexdigest()

    def valid(self, cookie_value: str | None) -> bool:
        return bool(cookie_value) and hmac.compare_digest(cookie_value, self.token())
