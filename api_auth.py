"""Access control of the HTTP API: bearer token on everything except /health, plus a Host check.

The token lives in a file readable only by its owner (0600). The Host check stops a web page in the
user's browser from reaching the local API through a domain that resolves to 127.0.0.1 (DNS rebinding).
"""

import os
import re
import secrets
from pathlib import Path
from typing import Any, Awaitable, Callable, List, MutableMapping

from starlette.responses import JSONResponse

DEFAULT_TOKEN_FILE = Path.home() / ".config" / "telegram-chip" / "api-token"
MIN_TOKEN_LENGTH = 32
OPEN_PATH = "/health"
ALLOWED_HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?", re.IGNORECASE)

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class TokenError(Exception):
    """The token file is missing or unsafe; the message tells the user (in Russian) what to do."""


def token_file() -> Path:
    """Path of the token file: CHIP_API_TOKEN_FILE or the default in the home folder."""
    return Path(os.getenv("CHIP_API_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()


def load_token() -> str:
    """Read the API token.

    Raises:
        TokenError: No file, others can read it, or the token is too short.
    """
    path = token_file()
    try:
        mode = path.stat().st_mode
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise TokenError(
            f"Не найден токен доступа к API: {path}\n"
            "Создайте его в папке telegram-chip командой:\n"
            "  .venv/bin/python create_token.py"
        ) from None
    if mode & 0o077:
        raise TokenError(
            f"Файл с токеном могут прочитать другие пользователи компьютера: {path}\n"
            f"Закройте его командой:\n  chmod 600 '{path}'"
        )
    if len(token) < MIN_TOKEN_LENGTH or not token.isascii():
        raise TokenError(
            f"Токен в файле {path} слишком короткий или испорчен.\n"
            "Создайте новый командой:\n  .venv/bin/python create_token.py --force"
        )
    return token


def _header_values(scope: Scope, name: bytes) -> List[str]:
    return [value.decode("latin-1") for key, value in scope["headers"] if key.lower() == name]


def _refusal(status_code: int, error: str) -> JSONResponse:
    """Refusal in the ApiResponse shape of the other endpoints."""
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return JSONResponse({"success": False, "data": None, "error": error}, status_code=status_code, headers=headers)


class AccessMiddleware:
    """Checks Host and the bearer token before any route runs. Without a loaded token everything is refused."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # the API has no websockets
            return
        hosts = _header_values(scope, b"host")
        if len(hosts) != 1 or not ALLOWED_HOST.fullmatch(hosts[0]):
            await _refusal(400, "недопустимый адрес: обращайтесь к API через 127.0.0.1 или localhost")(
                scope, receive, send)
            return
        if scope["path"] != OPEN_PATH and not self._token_matches(scope):
            await _refusal(
                401,
                "нужен токен: заголовок «Authorization: Bearer <токен>», токен лежит в файле "
                "~/.config/telegram-chip/api-token (создаётся командой .venv/bin/python create_token.py)",
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _token_matches(scope: Scope) -> bool:
        expected = getattr(scope["app"].state, "api_token", None)
        values = _header_values(scope, b"authorization")
        if not expected or len(values) != 1:
            return False
        scheme, _, given = values[0].partition(" ")
        return scheme.lower() == "bearer" and secrets.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
