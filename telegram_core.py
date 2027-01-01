"""
Telegram Core Module - the Telegram client and all logic behind the HTTP API (api.py).
"""

import fcntl
import os
import json
import logging
import math
import re
import asyncio
import random
import time
import traceback
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Tuple, Union
from pathlib import Path
from functools import wraps
from contextlib import asynccontextmanager, contextmanager
import secrets as _secrets
import unicodedata

from dotenv import load_dotenv
from pythonjsonlogger import jsonlogger
from telethon import TelegramClient, functions, utils
from telethon.sessions import StringSession
from telethon.errors import FloodWaitError as TelethonFloodWaitError
from telethon.errors import (
    AuthKeyError,
    AuthKeyNotFound,
    ChannelInvalidError,
    ChannelPrivateError,
    ChatIdInvalidError,
    ChatNotModifiedError,
    FloodPremiumWaitError,
    PeerIdInvalidError,
    RPCError,
    ServerError,
    SlowModeWaitError,
    TimedOutError,
    UnauthorizedError,
    UserNotParticipantError,
)
from telethon.tl.types.messages import InvitedUsers
from telethon.tl.types import (
    User,
    Chat,
    ChatForbidden,
    Channel,
    ChatAdminRights,
    ChatBannedRights,
    ChannelParticipantBanned,
    ChannelParticipantLeft,
    ChannelParticipantsKicked,
    ChannelParticipantsAdmins,
    InputFolderPeer,
    InputNotifyPeer,
    InputPeerNotifySettings,
    InputReplyToMessage,
    ReactionEmoji,
)

# Load environment variables
load_dotenv()

_api_id = os.getenv("TELEGRAM_API_ID", "").strip()
TELEGRAM_API_ID = int(_api_id) if _api_id.isdecimal() else 0  # 0 = not filled in: start() explains it
TELEGRAM_API_HASH = os.getenv("TELEGRAM_API_HASH", "").strip()
TELEGRAM_SESSION_NAME = os.getenv("TELEGRAM_SESSION_NAME", "telegram_session")

# In the home folder, not in /tmp: there another user of the computer can plant a file or a symlink.
DEFAULT_LOCK_PATH = Path.home() / ".config" / "telegram-chip" / "telegram-core.lock"
LOCK_PATH = Path(os.getenv("TELEGRAM_CORE_LOCK_PATH") or DEFAULT_LOCK_PATH).expanduser()

from media_info import (  # noqa: E402  (local module, after env load)
    TRANSCRIBABLE_KINDS,
    describe_media,
    media_marker,
    message_text_with_marker,
)

# ---- Media download / transcription settings (additive, 2026-10-16) ----
SKILL_DIR = Path(__file__).resolve().parent


def _work_folder(variable: str, default: str) -> Path:
    """Folder from an environment variable. «~» is expanded; a relative path starts from the chip folder."""
    return SKILL_DIR / Path(os.getenv(variable) or default).expanduser()


MEDIA_CACHE_DIR = _work_folder("CHIP_MEDIA_CACHE_DIR", "media-cache")
MEDIA_MAX_BYTES = int(os.getenv("CHIP_MEDIA_MAX_BYTES", str(50 * 1024 * 1024)))
MEDIA_DOWNLOAD_TIMEOUT_S = 300.0
# Groq Whisper transcription.
GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MAX_BYTES = 25 * 1024 * 1024
GROQ_MODEL = os.getenv("CHIP_TRANSCRIBE_MODEL", "whisper-large-v3-turbo")
GROQ_LANGUAGE = os.getenv("CHIP_TRANSCRIBE_LANGUAGE", "ru")
GROQ_KEY_FILE_CANDIDATES = [
    Path.home() / ".config" / "telegram-chip" / "groq-api-key",
]
# File sandbox: files are sent only from OUTBOX_DIR; exports and explicit downloads land only in EXPORT_DIR.
OUTBOX_DIR = _work_folder("CHIP_OUTBOX_DIR", "outbox")
EXPORT_DIR = _work_folder("CHIP_EXPORT_DIR", "exports")


class RequestRefusedError(Exception):
    """Base of the refusals the API layer answers with success:false and this HTTP status."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class FloodRefusedError(RequestRefusedError):
    """Telegram (or the chip's own limit) asks to wait; the write was not executed. HTTP 429 with retry_after."""

    def __init__(self, retry_after: float, message: str):
        super().__init__(429, message)
        self.retry_after = max(1, math.ceil(retry_after))


# Every «wait N seconds» answer of Telegram: the request was rejected, nothing was executed.
_FLOOD_ERRORS = (TelethonFloodWaitError, FloodPremiumWaitError, SlowModeWaitError)
# Telegram no longer knows the session: only a new one helps.
_DEAD_SESSION_ERRORS = (AuthKeyError, AuthKeyNotFound, UnauthorizedError)
# Raised through the write methods up to the API layer instead of becoming a generic error text.
_PASS_THROUGH = (RequestRefusedError, *_FLOOD_ERRORS)


def write_operation(outcome: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Mark a TelegramCore method that changes something in Telegram: no FloodWait is waited out, nothing is resent.

    A caller that gave up during the wait would see no result, repeat the request, and both would be
    executed. So neither the chip nor Telethon sleeps: FloodRefusedError is raised at once. It is true that
    nothing was executed only because Telethon makes a single attempt (see _single_attempt).

    Args:
        outcome: What the refusal means, e.g. «nothing was sent».
    """
    def decorate(method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(method)
        async def wrapper(self: "TelegramCore", *args: Any, **kwargs: Any) -> Any:
            with self._single_attempt():
                try:
                    return await method(self, *args, **kwargs)
                except _FLOOD_ERRORS as e:
                    raise FloodRefusedError(
                        e.seconds, f"Telegram FloodWait {e.seconds}s – {outcome}, repeat only after the wait"
                    ) from e
        return wrapper
    return decorate


class InvalidInputError(RequestRefusedError):
    """A value in the request is unusable (bad chat id, empty title…); Telegram was not contacted."""

    def __init__(self, message: str):
        super().__init__(400, message)


class PathRefusedError(RequestRefusedError):
    """A file path points outside the folder it is allowed in."""

    def __init__(self, message: str):
        super().__init__(403, message)


def create_work_folders() -> None:
    """Create the outbox and export folders (0700), so the user can put files there right away."""
    for folder in (OUTBOX_DIR, EXPORT_DIR):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)


def resolve_inside(folder: Path, raw_path: str, folder_name: str, allow_folder_itself: bool = False) -> Path:
    """Resolve raw_path (relative to folder, or absolute) and make sure it stays inside folder.

    Symlinks are resolved before the check and «..» is never accepted. Creates the folder (0700).

    Args:
        folder: The only folder the path may point into.
        raw_path: Path from the request.
        folder_name: Folder name for the refusal text.
        allow_folder_itself: Accept the folder itself (a download «into the directory»).

    Returns:
        The absolute path without symlinks.

    Raises:
        PathRefusedError: The path is outside the folder or the folder holds the chip with its secrets.
    """
    refusal = PathRefusedError(f"path refused: only files inside the {folder_name} folder ({folder}) are allowed")
    base = folder.resolve()
    if base == SKILL_DIR or base in SKILL_DIR.parents:
        raise PathRefusedError(f"path refused: the {folder_name} folder ({folder}) contains the chip and its secrets – "
                               "choose a separate folder")
    if not raw_path or ".." in Path(raw_path).parts:
        raise refusal
    try:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = (base / raw_path).resolve()
    except (OSError, RuntimeError, ValueError):  # symlink loop, NUL byte, unusable folder
        raise refusal from None
    if not target.is_relative_to(base) or (target == base and not allow_folder_itself):
        raise refusal
    return target


class MediaFetchError(Exception):
    """Media endpoint failure with an HTTP status code for the API layer."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# ---- Chat folders (dialog filters), additive 2026-10-16 ----
FOLDER_ID_MIN = 2  # 0 = "All chats", 1 = archive; user folders use 2..255
FOLDER_ID_MAX = 255
FOLDER_MAX_PEERS = 200  # premium dialog_filters_chats_limit (pinned + included)
FOLDER_TITLE_MAX = 12  # Telegram folder title limit
FOLDER_MODES = ("replace", "add", "remove")


class FolderError(Exception):
    """Folder endpoint failure with an HTTP status code for the API layer."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


FIRST_WRITE_PAGE_SIZE = 100
FIRST_WRITE_MAX_PAGES = 20  # up to 2000 messages scanned for an incoming one
FIRST_WRITE_REFUSAL = "no dialog: contact never wrote first – sending is forbidden (ban risk)"
INVITE_REFUSAL = "no dialog: contact {user} never wrote first – inviting is forbidden (ban risk)"


class SendRefusedError(RequestRefusedError):
    """Send blocked by the never-write-first rule (owner hard rule)."""

    def __init__(self, message: str = FIRST_WRITE_REFUSAL):
        super().__init__(403, message)


HISTORY_SCHEMA_VERSION = 1  # bump only on an incompatible change of the JSON history envelope
DIALOGS_WARMUP_INTERVAL_S = 600.0  # unknown chat ids reload the dialog list at most this often


class HistoryError(Exception):
    """JSON history failure: a stable error code, the HTTP status and, for FloodWait, the pause in seconds."""

    def __init__(self, status_code: int, code: str, retry_after: Optional[int] = None):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.retry_after = retry_after


REACTION_DEFAULT_EMOJI = "🔥"


class ReactionRefusedError(RequestRefusedError):
    """Reaction blocked by the guard: only an incoming message in an existing private user dialog."""


def _folder_title_text(title_obj: Any) -> str:
    """Plain text of a folder title (str in old layers, TextWithEntities in layer >= 190)."""
    if title_obj is None:
        return ""
    return title_obj.text if hasattr(title_obj, "text") else str(title_obj)


def _make_folder_title(title: str) -> Any:
    """Build a title value matching the installed Telethon DialogFilter constructor."""
    import inspect
    from telethon.tl.types import DialogFilter

    annotation = inspect.signature(DialogFilter.__init__).parameters["title"].annotation
    if "TextWithEntities" in str(annotation):
        from telethon.tl.types import TextWithEntities
        return TextWithEntities(text=title, entities=[])
    return title


def _input_peer_key(peer: Any) -> str:
    """Stable identity for an InputPeer (marked peer id), used for dedupe."""
    try:
        return str(utils.get_peer_id(peer))
    except Exception:
        return f"{type(peer).__name__}:{getattr(peer, 'user_id', None) or getattr(peer, 'chat_id', None) or getattr(peer, 'channel_id', None)}"


def _chats_from_result(result: Any) -> List[Any]:
    """Chats from an Updates result; unwraps messages.InvitedUsers (layer >= 166)."""
    if isinstance(result, InvitedUsers):
        result = result.updates
    return list(getattr(result, "chats", None) or [])


PRIVACY_REASON = "privacy settings forbid inviting this user"


def _missing_invitees(result: Any) -> List[int]:
    """Ids of the people Telegram did not add because of their privacy settings."""
    return [m.user_id for m in (getattr(result, "missing_invitees", None) or [])]


# Telegram-side internal errors: the request may still have been executed.
_AMBIGUOUS_RPC_ERRORS = (ServerError, TimedOutError)


def _is_definite_rejection(error: Exception) -> bool:
    """True only for an RPCError by which Telegram refused the request (nothing was executed)."""
    return isinstance(error, RPCError) and not isinstance(error, _AMBIGUOUS_RPC_ERRORS)


def _safe_component(value: Any) -> str:
    """Sanitize an id for use as a single path component."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", str(value))[:64]
    return cleaned or "_"


FILE_NAME_MAX_BYTES = 150


def _safe_file_name(raw: Optional[str], fallback: str, extension: str) -> str:
    """File name for disk from a name chosen by the sender of the message, which is hostile input.

    Keeps letters of any alphabet, digits, space, «.», «_» and «-» of the last path component; leading dots
    and dashes go away (hidden files, command line options).

    Args:
        raw: Name from Telegram.
        fallback: Name without extension when nothing usable is left.
        extension: Added when the name has none, e.g. «.pdf».
    """
    name = re.split(r"[/\\]", unicodedata.normalize("NFC", raw or ""))[-1]
    name = re.sub(r"[^\w. -]", "_", name).lstrip(". -").rstrip(". ") or fallback
    stem, suffix = os.path.splitext(name)
    if not suffix or len(suffix) > 16:
        stem, suffix = name, extension
    room = FILE_NAME_MAX_BYTES - len(suffix.encode("utf-8"))
    return stem.encode("utf-8")[:room].decode("utf-8", errors="ignore") + suffix


def _free_path(folder: Path, name: str) -> Path:
    """A path in folder that does not exist yet: name.pdf, name-2.pdf, name-3.pdf…"""
    stem, suffix = os.path.splitext(name)
    candidate, number = folder / name, 2
    while os.path.lexists(candidate):
        candidate, number = folder / f"{stem}-{number}{suffix}", number + 1
    return candidate


def load_groq_api_key() -> Optional[str]:
    """Read the Groq key at call time: env GROQ_API_KEY, GROQ_API_KEY_FILE, then key files.

    Never logged, never returned in responses.
    """
    key = (os.getenv("GROQ_API_KEY") or "").strip()
    if key:
        return key
    candidates: List[Path] = []
    key_file_env = os.getenv("GROQ_API_KEY_FILE")
    if key_file_env:
        candidates.append(Path(key_file_env))
    candidates.extend(GROQ_KEY_FILE_CANDIDATES)
    for path in candidates:
        try:
            if path.is_file():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except OSError:
            continue  # e.g. systemd ProtectHome: home dirs are invisible
    return None


def redact_secret(text: str, secret: Optional[str]) -> str:
    """Replace every occurrence of secret in text with [REDACTED]."""
    if not secret or not text:
        return text
    return text.replace(secret, "[REDACTED]")


class StartError(Exception):
    """The chip cannot start; the message tells the user (in Russian) what to do."""


_lock_fd: Optional[int] = None


def _acquire_lock() -> None:
    """Take the single-instance lock. The system drops it when the process ends, so a crash leaves nothing behind.

    Raises:
        StartError: Another copy is running, or the lock file is unusable (a symlink is never followed).
    """
    global _lock_fd
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise StartError(f"Не удалось открыть файл блокировки {LOCK_PATH}: {e.strerror}") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = os.read(fd, 20).decode("ascii", errors="replace").strip()
        os.close(fd)
        raise StartError(f"Chip уже запущен (PID {holder or '?'}). Двух копий с одной сессией быть не должно.") from None
    os.fchmod(fd, 0o600)
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode("ascii"))
    _lock_fd = fd


def _release_lock() -> None:
    """Drop the lock. The file stays: removing it would let two new copies lock different files."""
    global _lock_fd
    if _lock_fd is not None:
        os.close(_lock_fd)
        _lock_fd = None


NEW_SESSION_HINT = "Создайте новую сессию в папке telegram-chip командой:\n  ./generate-session.sh"


def _load_session() -> Union[StringSession, str]:
    """Session for the Telegram client: the string from .env or an existing session file.

    Raises:
        StartError: There is nothing to log in with. Telethon would start an interactive login here.
    """
    if not TELEGRAM_API_ID or not TELEGRAM_API_HASH:
        raise StartError("В файле .env не заполнены TELEGRAM_API_ID и TELEGRAM_API_HASH.\n"
                         "Как их получить: README.md, раздел «Как получить api_id и api_hash».")
    if SESSION_STRING:
        try:
            return StringSession(SESSION_STRING.strip())
        except Exception:
            raise StartError(f"Строка сессии в файле .env испорчена.\n{NEW_SESSION_HINT}") from None
    session_file = Path(f"{TELEGRAM_SESSION_NAME}.session")
    if session_file.is_file():
        session_file.chmod(0o600)
        return TELEGRAM_SESSION_NAME
    raise StartError(f"В файле .env нет строки сессии TELEGRAM_SESSION_STRING.\n{NEW_SESSION_HINT}")


SESSION_STRING = os.getenv("TELEGRAM_SESSION_STRING")


class ErrorCategory(str, Enum):
    CHAT = "CHAT"
    MSG = "MSG"
    CONTACT = "CONTACT"
    GROUP = "GROUP"
    MEDIA = "MEDIA"
    PROFILE = "PROFILE"
    AUTH = "AUTH"
    ADMIN = "ADMIN"


# Setup logging
logger = logging.getLogger("telegram_core")
logger.setLevel(logging.ERROR)

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.ERROR)
console_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s")
console_handler.setFormatter(console_formatter)
logger.addHandler(console_handler)

# Telethon logs a request it cannot pack as a whole, message text included. Its errors reach us as exceptions.
logging.getLogger("telethon").setLevel(logging.CRITICAL)

LOG_PATH = SKILL_DIR / "telegram_core.log"


def _private_log_handler(path: Path) -> logging.Handler:
    """Handler that appends JSON lines to a file only its owner can read. Raises OSError."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setLevel(logging.ERROR)
    handler.setFormatter(jsonlogger.JsonFormatter(
        "%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    ))
    return handler


try:
    logger.addHandler(_private_log_handler(LOG_PATH))
except OSError:
    pass  # a read-only chip folder: the console log is enough

# Everything else a caller passes (search queries, titles, names) is private and stays out of the log.
_LOGGED_FIELDS = {"chat_id", "user_id", "message_id", "from_chat_id", "to_chat_id", "user", "limit", "page",
                  "chat_type", "mode", "note"}


def json_serializer(obj):
    """Helper function to convert non-serializable objects for JSON serialization."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


def log_and_format_error(
    function_name: str,
    error: Exception,
    prefix: Optional[Union[ErrorCategory, str]] = None,
    user_message: str = None,
    **kwargs,
) -> str:
    """Write the error to the log and return its text for the caller.

    The log gets the type of the exception and the place in the code, not its text: Telethon quotes there the
    names and phone numbers that were looked up.
    """
    if isinstance(prefix, str) and prefix == "VALIDATION-001":
        error_code = prefix
    else:
        if prefix is None:
            for category in ErrorCategory:
                if category.name.lower() in function_name.lower():
                    prefix = category
                    break
        prefix_str = prefix.value if isinstance(prefix, ErrorCategory) else (prefix or "GEN")
        error_code = f"{prefix_str}-ERR-{abs(hash(function_name)) % 1000:03d}"

    context = ", ".join(f"{k}={v}" for k, v in kwargs.items() if k in _LOGGED_FIELDS)
    frames = "".join(traceback.format_tb(error.__traceback__))
    logger.error(f"Error in {function_name} ({context}) - Code: {error_code} - {type(error).__name__}\n{frames}")

    if user_message:
        return user_message
    return f"An error occurred (code: {error_code}). Check logs for details."


def validate_id_value(value, param_name: str):
    """Validate a single ID value. Returns (validated_value, error_message)."""
    if isinstance(value, int):
        if not (-(2**63) <= value <= 2**63 - 1):
            return None, f"Invalid {param_name}: {value}. ID is out of range."
        return value, None

    if isinstance(value, str):
        if value.startswith("+"):
            return None, f"Invalid {param_name}: a phone number is not an id. Must be integer ID or username."
        # Not int(): it also takes «+7999…», « 7999…» and «1_0», so a phone number would become somebody's id.
        if re.fullmatch(r"-?[0-9]{1,20}", value):
            return validate_id_value(int(value), param_name)
        if re.fullmatch(r"@?[a-zA-Z][a-zA-Z0-9_]{4,}", value):
            return value, None
        return None, f"Invalid {param_name}: '{value}'. Must be integer ID or username."

    return None, f"Invalid {param_name}: {value}. Type must be int or str."


def validate_ids(param_name: str, param_value):
    """Validate ID parameter(s). Returns (validated_value, error_message)."""
    if param_value is None:
        return None, None

    if isinstance(param_value, list):
        validated_list = []
        for item in param_value:
            validated_item, error_msg = validate_id_value(item, param_name)
            if error_msg:
                return None, error_msg
            validated_list.append(validated_item)
        return validated_list, None
    else:
        return validate_id_value(param_value, param_name)


def format_entity(entity) -> Dict[str, Any]:
    """Helper function to format entity information consistently."""
    result = {"id": entity.id}

    if hasattr(entity, "title"):
        result["name"] = entity.title
        result["type"] = "group" if isinstance(entity, Chat) else "channel"
    elif hasattr(entity, "first_name"):
        name_parts = []
        if entity.first_name:
            name_parts.append(entity.first_name)
        if hasattr(entity, "last_name") and entity.last_name:
            name_parts.append(entity.last_name)
        result["name"] = " ".join(name_parts)
        result["type"] = "user"
        if hasattr(entity, "username") and entity.username:
            result["username"] = entity.username
        if hasattr(entity, "phone") and entity.phone:
            result["phone"] = entity.phone

    return result


def format_message(message) -> Dict[str, Any]:
    """Helper function to format message information consistently."""
    result = {
        "id": message.id,
        "date": message.date.isoformat(),
        "text": message.message or "",
    }

    if message.from_id:
        result["from_id"] = utils.get_peer_id(message.from_id)

    if message.media:
        result["has_media"] = True
        result["media_type"] = type(message.media).__name__

    # Extract entities with URLs (TextUrl type)
    if message.entities:
        entities_list = []
        text = message.message or ""
        for entity in message.entities:
            entity_info = {
                "type": type(entity).__name__,
                "offset": entity.offset,
                "length": entity.length,
                "text": text[entity.offset:entity.offset + entity.length] if text else "",
            }
            if hasattr(entity, "url") and entity.url:
                entity_info["url"] = entity.url
            if hasattr(entity, "user_id") and entity.user_id:
                entity_info["user_id"] = entity.user_id
            entities_list.append(entity_info)
        if entities_list:
            result["entities"] = entities_list

    return result


def history_record(message: Any) -> Dict[str, Any]:
    """One record of the JSON history: author and media are separate fields, never part of the text."""
    media = describe_media(message.media)
    return {
        "id": message.id,
        "date": message.date.isoformat(),
        "kind": "service" if getattr(message, "action", None) is not None else "message",
        "out": bool(message.out),
        "sender_id": message.sender_id,
        "text": message.message or "",
        "has_media": media is not None,
        # The photo/file of a link preview was not sent by the person.
        "media_kind": None if media is None else ("webpage" if media.via_webpage else media.kind),
    }


def get_sender_name(message) -> str:
    """Helper function to get sender name from a message."""
    if not message.sender:
        return "Unknown"

    if hasattr(message.sender, "title") and message.sender.title:
        return message.sender.title
    elif hasattr(message.sender, "first_name"):
        first_name = getattr(message.sender, "first_name", "") or ""
        last_name = getattr(message.sender, "last_name", "") or ""
        full_name = f"{first_name} {last_name}".strip()
        return full_name if full_name else "Unknown"
    else:
        return "Unknown"


def get_engagement_info(message) -> str:
    """Helper function to get engagement metrics from a message."""
    engagement_parts = []
    views = getattr(message, "views", None)
    if views is not None:
        engagement_parts.append(f"views:{views}")
    forwards = getattr(message, "forwards", None)
    if forwards is not None:
        engagement_parts.append(f"forwards:{forwards}")
    reactions = getattr(message, "reactions", None)
    if reactions is not None:
        results = getattr(reactions, "results", None)
        total_reactions = sum(getattr(r, "count", 0) or 0 for r in results) if results else 0
        engagement_parts.append(f"reactions:{total_reactions}")
    return f" | {', '.join(engagement_parts)}" if engagement_parts else ""


AUTH_CHECK_INTERVAL_S = 60.0
AUTH_CHECK_TIMEOUT_S = 5.0


class TelegramCore:
    """Core Telegram functionality behind the HTTP API."""

    def __init__(self):
        self.client: Optional[TelegramClient] = None
        self._authorized: Optional[bool] = None  # last answer of Telegram about the session
        self._authorized_checked_at: Optional[float] = None
        self._started = False
        
        # Rate limiting tracking
        self._last_request_time: Optional[float] = None
        self._last_message_time_per_chat: Dict[Union[int, str], float] = {}
        self._last_edit_time: Optional[float] = None
        self._edit_count_last_hour: int = 0
        self._edit_count_reset_time: Optional[float] = None
        self.min_request_delay: float = 0.2  # 5 req/s
        self._rate_lock = asyncio.Lock()  # serializes _wait_for_rate_limit permits
        self._writes_running = 0  # while > 0, Telethon neither sleeps on FloodWait nor resends
        self._saved_limits: Tuple[float, int] = (0, 0)  # its flood_sleep_threshold and _request_retries
        self._dialogs_warmed_at: Optional[float] = None  # monotonic time of the last history cache warm-up
        self._folder_lock = asyncio.Lock()  # serializes folder read-modify-write (upsert)
        # At most 2 concurrent media downloads (protects the account + disk).
        self._media_semaphore = asyncio.Semaphore(2)
        # At most 2 concurrent Groq transcriptions.
        self._transcribe_semaphore = asyncio.Semaphore(2)
        # Per-key locks (refcounted) so one attachment is never fetched twice at once.
        self._media_locks: Dict[Any, List[Any]] = {}

    async def start(self) -> None:
        """Connect to Telegram with the saved session. Never asks for a phone or a code.

        Raises:
            StartError: No usable session, no connection, or another copy is running.
        """
        if self._started:
            return

        session = _load_session()
        _acquire_lock()

        try:
            client = TelegramClient(session, TELEGRAM_API_ID, TELEGRAM_API_HASH)
            self.client = client
            try:
                await client.connect()
                # Not is_user_authorized(): it answers False to every error, a FloodWait included.
                await client(functions.updates.GetStateRequest())
                await client.get_me()  # Telethon remembers our own id: «out» and sender_id depend on it
            except _DEAD_SESSION_ERRORS:
                raise StartError("Сессия Telegram не действует: её завершили в настройках Telegram или она "
                                 f"использовалась в двух программах сразу.\n{NEW_SESSION_HINT}") from None
            except OSError as e:  # includes ConnectionError and timeouts
                raise StartError(f"Нет связи с Telegram ({type(e).__name__}). Проверьте интернет и запустите chip "
                                 "ещё раз.") from None
            except _FLOOD_ERRORS as e:
                raise StartError(f"Telegram просит подождать {e.seconds} с. Запустите chip позже. Новая сессия "
                                 "не нужна.") from None
            except Exception as e:
                raise StartError(f"Telegram не ответил как обычно ({type(e).__name__}). Запустите chip позже. "
                                 "Новая сессия не нужна.") from None
        except BaseException:
            if self.client is not None:
                await self.client.disconnect()
                self.client = None
            _release_lock()
            raise
        self._authorized, self._authorized_checked_at = True, time.monotonic()
        self._started = True

    async def stop(self):
        """Stop the Telegram client."""
        if self.client and self._started:
            await self.client.disconnect()
            self._started = False
        _release_lock()

    async def connection_status(self) -> Dict[str, Optional[bool]]:
        """Real state for /health: is the connection up, and does Telegram still accept the session.

        telegram_authorized is None while unknown (no connection, no answer). Telegram is asked at most once
        per AUTH_CHECK_INTERVAL_S: /health is open to every local program.
        """
        client = self.client
        if client is None or not client.is_connected():
            return {"telegram_connected": False, "telegram_authorized": None}
        now = time.monotonic()
        if self._authorized_checked_at is None or now - self._authorized_checked_at >= AUTH_CHECK_INTERVAL_S:
            self._authorized_checked_at = now
            try:
                await asyncio.wait_for(client(functions.updates.GetStateRequest()), timeout=AUTH_CHECK_TIMEOUT_S)
                self._authorized = True
            except _DEAD_SESSION_ERRORS:
                self._authorized = False
            except Exception:  # timeout, FloodWait, connection lost: says nothing about the session
                self._authorized = None
        return {"telegram_connected": bool(client.is_connected()), "telegram_authorized": self._authorized}

    # ==================== Rate Limiting ====================
    
    async def _wait_for_rate_limit(self):
        """Ожидание перед следующим запросом для соблюдения rate limits."""
        import time
        # Serialize permit issuance: read -> compute -> sleep -> record happens
        # under one lock, so concurrent callers are spaced by min_request_delay
        # instead of all passing after the same sleep (fix 2026-10-16).
        async with self._rate_lock:
            await self._space_requests_locked()

    async def _space_requests_locked(self):
        """Sleep until min_request_delay has passed since the last permit. Caller holds _rate_lock."""
        import time
        current_time = time.time()

        if self._last_request_time is not None:
            elapsed = current_time - self._last_request_time
            if elapsed < self.min_request_delay:
                sleep_time = self.min_request_delay - elapsed
                # Добавляем небольшой jitter для избежания синхронизации
                sleep_time += random.uniform(0, 0.05)
                await asyncio.sleep(sleep_time)

        self._last_request_time = time.time()

    @contextmanager
    def _single_attempt(self) -> Iterator[None]:
        """Make Telethon send every request once and raise every FloodWait, until the last running write ends.

        Resending is off because the first copy may have been executed although Telegram answered «internal
        error»: a FloodWait on the second copy would then look like «nothing was sent». Telethon makes
        _request_retries + 1 attempts (helpers.retry_range), so 0 = one attempt.

        Telethon ignores the per-call flood_sleep_threshold argument when Telegram answers FloodWait, so
        client-wide values are changed. Writes overlap, hence the counter: the first one saves the values, the
        last one restores them. A read that runs at the same moment gets its errors raised at once too.
        """
        client = self.client
        if client is None:  # not started: the method fails on its own
            yield
            return
        if self._writes_running == 0:
            self._saved_limits = (client.flood_sleep_threshold, client._request_retries)
            client.flood_sleep_threshold = client._request_retries = 0
        self._writes_running += 1
        try:
            yield
        finally:
            self._writes_running -= 1
            if self._writes_running == 0:
                client.flood_sleep_threshold, client._request_retries = self._saved_limits

    async def _strict_call(self, request: Any) -> Any:
        """Run one write RPC, a single attempt, while every caller of _wait_for_rate_limit waits."""
        async with self._rate_lock:
            await self._space_requests_locked()
            with self._single_attempt():
                return await self.client(request)

    async def _send_once(self, operation: str, send: Awaitable[Any], **context: Any) -> Tuple[Any, Optional[str]]:
        """Await the call that delivers a message. Returns (result, None) or (None, text that says what happened).

        A FloodWait is raised: Telegram refused the request, nothing was sent.
        """
        try:
            return await send, None
        except _FLOOD_ERRORS:
            raise
        except Exception as e:
            if _is_definite_rejection(e):
                text = f"Error: Telegram rejected the message ({type(e).__name__}) – nothing was sent"
            else:  # timeout, connection loss, Telegram internal error: it may have been delivered
                text = (f"Error: outcome unknown ({type(e).__name__}) – the message may have been sent; "
                        "read the chat before repeating")
            return None, log_and_format_error(operation, e, user_message=text, **context)

    async def _check_edit_rate_limit(self):
        """Проверка лимита редактирования (5 edits/s, 120 edits/hour)."""
        import time
        current_time = time.time()
        
        # Сброс счетчика каждый час
        if self._edit_count_reset_time is None or current_time >= self._edit_count_reset_time:
            self._edit_count_last_hour = 0
            self._edit_count_reset_time = current_time + 3600
        
        # Проверка лимита 120 редактирований в час
        if self._edit_count_last_hour >= 120:
            raise FloodRefusedError(
                self._edit_count_reset_time - current_time,
                "edit limit of the chip: 120 per hour – nothing was changed, repeat only after the wait",
            )
        
        # Проверка лимита 5 редактирований в секунду
        if self._last_edit_time is not None:
            elapsed = current_time - self._last_edit_time
            if elapsed < 0.2:  # 5 edits/s = 1 edit per 0.2s
                sleep_time = 0.2 - elapsed + random.uniform(0, 0.02)
                await asyncio.sleep(sleep_time)
        
        self._last_edit_time = time.time()
        self._edit_count_last_hour += 1

    async def _check_message_rate_limit(self, chat_id: Union[int, str]):
        """Проверка лимита отправки сообщений (1 msg/s в один чат)."""
        import time
        current_time = time.time()
        
        if chat_id in self._last_message_time_per_chat:
            elapsed = current_time - self._last_message_time_per_chat[chat_id]
            if elapsed < 1.0:  # Минимум 1 секунда между сообщениями в один чат
                sleep_time = 1.0 - elapsed + random.uniform(0, 0.1)
                await asyncio.sleep(sleep_time)
        
        self._last_message_time_per_chat[chat_id] = time.time()

    # ==================== Poll Operations ====================

    async def poll_new_dms(self, since_ts: float, limit_per_chat: int = 10) -> str:
        """Return private messages newer than since_ts (Unix timestamp).

        Walks all private dialogs via the existing chip session (no new Telethon
        instance). Rate limiting is applied per get_dialogs + per chat read.
        Only dialogs with messages after since_ts are returned. A chat that could not be read is returned with
        read_failed=true and an error, otherwise its messages would be lost when since_ts moves on. After a
        FloodWait nothing more is read: the remaining chats are returned as failed. A message without text (voice, photo,
        file) is returned with a marker such as «[голосовое 0:10]» and its media_kind.
        """
        from datetime import timezone
        since_dt = datetime.fromtimestamp(since_ts, tz=timezone.utc)

        results = []
        try:
            await self._wait_for_rate_limit()
            dialogs = await self.client.get_dialogs(limit=200)
        except _FLOOD_ERRORS as e:
            raise FloodRefusedError(e.seconds, f"Telegram FloodWait {e.seconds}s – nothing was read, "
                                               "repeat only after the wait with the same since_ts") from e
        except Exception as e:
            return log_and_format_error("poll_new_dms", e)

        flood: Optional[str] = None
        for dialog in dialogs:
            entity = dialog.entity
            if not isinstance(entity, User):
                continue  # private DMs only

            # Skip if last message is older than our cutoff
            if dialog.date and dialog.date < since_dt:
                continue

            failure = flood
            if failure is None:
                try:
                    await self._wait_for_rate_limit()
                    messages = await self.client.get_messages(entity, limit=limit_per_chat)
                except _FLOOD_ERRORS as e:
                    failure = flood = f"FloodWait {e.seconds}s"
                except Exception as e:
                    log_and_format_error("poll_new_dms", e, chat_id=entity.id)
                    failure = type(e).__name__
            if failure is not None:
                chat_info = format_entity(entity)
                results.append({
                    "chat_id": chat_info.get("id"),
                    "name": chat_info.get("name"),
                    "username": chat_info.get("username"),
                    "messages": [],
                    "read_failed": True,
                    "error": failure,
                })
                continue

            new_msgs = []
            for msg in messages:
                if not msg.date or msg.date <= since_dt:
                    continue
                text = message_text_with_marker(msg.message, msg.media)
                if not text:
                    continue  # service message: no text and no media
                media = describe_media(msg.media)
                sender_name = get_sender_name(msg)
                new_msgs.append({
                    "msg_id": msg.id,
                    "sender_name": sender_name,
                    "date": msg.date.isoformat(),
                    "text": text,
                    "media_kind": media.kind if media else None,
                    "out": msg.out,
                })

            if new_msgs:
                chat_info = format_entity(entity)
                results.append({
                    "chat_id": chat_info.get("id"),
                    "name": chat_info.get("name"),
                    "username": chat_info.get("username"),
                    "messages": new_msgs,
                })

        return json.dumps(results, ensure_ascii=False, default=json_serializer)

    # ==================== Chat Operations ====================

    async def get_chats(self, page: int = 1, page_size: int = 20) -> str:
        """Get a paginated list of chats."""
        try:
            await self._wait_for_rate_limit()
            dialogs = await self.client.get_dialogs()
            start = (page - 1) * page_size
            end = start + page_size
            if start >= len(dialogs):
                return "Page out of range."
            chats = dialogs[start:end]
            lines = []
            for dialog in chats:
                entity = dialog.entity
                chat_id = entity.id
                title = getattr(entity, "title", None) or getattr(entity, "first_name", "Unknown")
                lines.append(f"Chat ID: {chat_id}, Title: {title}")
            return "\n".join(lines)
        except TelethonFloodWaitError as e:
            return log_and_format_error("get_chats", e, note=f"FloodWait: {e.seconds}s")
        except Exception as e:
            return log_and_format_error("get_chats", e)

    async def list_chats(
        self,
        limit: int = 50,
        chat_type: Optional[str] = None,
        archived: bool = False,
        unread_only: bool = False,
    ) -> str:
        """Get a filtered list of chats with metadata."""
        try:
            await self._wait_for_rate_limit()
            dialogs = await self.client.get_dialogs(limit=limit, archived=archived)

            results = []
            for dialog in dialogs:
                entity = dialog.entity

                if chat_type:
                    if chat_type == "user" and not isinstance(entity, User):
                        continue
                    elif chat_type == "group" and not isinstance(entity, Chat):
                        continue
                    elif chat_type == "channel" and not isinstance(entity, Channel):
                        continue

                if unread_only and dialog.unread_count == 0:
                    continue

                chat_info = format_entity(entity)
                chat_info["unread_count"] = dialog.unread_count
                chat_info["is_pinned"] = dialog.pinned
                chat_info["is_bot"] = bool(getattr(entity, "bot", False))
                chat_info["is_self"] = bool(getattr(entity, "is_self", False))  # Saved Messages
                chat_info["last_message_date"] = dialog.date.isoformat() if dialog.date else None
                # Read receipts (raw messages.Dialog fields).
                # read_outbox_max_id: peer прочитал наши исходящие <= этому id.
                # read_inbox_max_id: мы прочитали входящие <= этому id.
                # top_message: id последнего сообщения в чате (для сравнения).
                raw = getattr(dialog, "dialog", None)
                chat_info["read_outbox_max_id"] = getattr(raw, "read_outbox_max_id", None)
                chat_info["read_inbox_max_id"] = getattr(raw, "read_inbox_max_id", None)
                chat_info["top_message_id"] = getattr(raw, "top_message", None)

                results.append(chat_info)

            return json.dumps(results, indent=2, default=json_serializer)
        except TelethonFloodWaitError as e:
            return log_and_format_error("list_chats", e, note=f"FloodWait: {e.seconds}s")
        except Exception as e:
            return log_and_format_error("list_chats", e, limit=limit, chat_type=chat_type)

    async def list_folders(self, include_chats: bool = True) -> str:
        """List Telegram folders (dialog filters) with optional chats inside.

        Returns array of folders. Each folder has id, title, type,
        pinned_count, include_count. If include_chats=True, also `chats` array
        (pinned first, then included; resolved via get_entity).
        """
        try:
            from telethon.tl.functions.messages import GetDialogFiltersRequest
            from telethon.tl.types import DialogFilter, DialogFilterChatlist

            await self._wait_for_rate_limit()
            result = await self.client(GetDialogFiltersRequest())
            raw_filters = getattr(result, "filters", result if isinstance(result, list) else [])

            folders = []
            for f in raw_filters:
                title_obj = getattr(f, "title", "")
                title = title_obj.text if hasattr(title_obj, "text") else str(title_obj)

                if not isinstance(f, (DialogFilter, DialogFilterChatlist)):
                    folders.append({"id": getattr(f, "id", 0), "title": title or "All chats", "type": "default"})
                    continue

                folder_info = {
                    "id": f.id,
                    "title": title,
                    "type": "chatlist" if isinstance(f, DialogFilterChatlist) else "filter",
                    "color": getattr(f, "color", None),
                    "emoticon": getattr(f, "emoticon", None),
                    "pinned_count": len(getattr(f, "pinned_peers", []) or []),
                    "include_count": len(getattr(f, "include_peers", []) or []),
                    "exclude_count": len(getattr(f, "exclude_peers", []) or []),
                    "pinned_peer_ids": [_input_peer_key(p) for p in (getattr(f, "pinned_peers", []) or [])],
                    "include_peer_ids": [_input_peer_key(p) for p in (getattr(f, "include_peers", []) or [])],
                }

                if include_chats:
                    chats = []
                    peers = list(getattr(f, "pinned_peers", []) or []) + list(getattr(f, "include_peers", []) or [])
                    for peer in peers:
                        try:
                            await self._wait_for_rate_limit()
                            entity = await self.client.get_entity(peer)
                            chats.append(format_entity(entity))
                        except Exception:
                            continue
                    folder_info["chats"] = chats

                folders.append(folder_info)

            return json.dumps(folders, indent=2, default=json_serializer, ensure_ascii=False)
        except TelethonFloodWaitError as e:
            return log_and_format_error("list_folders", e, note=f"FloodWait: {e.seconds}s")
        except Exception as e:
            return log_and_format_error("list_folders", e)

    async def _resolve_input_peer(self, chat_id: Union[int, str], warmed: List[bool]) -> Any:
        """Resolve chat_id to an InputPeer; warm the entity cache once via get_dialogs on miss."""
        await self._wait_for_rate_limit()
        try:
            return await self.client.get_input_entity(chat_id)
        except ValueError:
            if warmed[0]:
                raise
        # "Could not find the input entity": load dialogs once per request, then retry.
        warmed[0] = True
        await self._warm_entity_cache()
        await self._wait_for_rate_limit()
        return await self.client.get_input_entity(chat_id)

    async def _warm_entity_cache(self, page_size: int = 100, max_pages: int = 50) -> None:
        """Load dialogs page by page (one GetDialogs RPC per limiter permit) to fill the entity cache."""
        offset_date, offset_id, offset_peer = None, 0, None
        for _ in range(max_pages):
            await self._wait_for_rate_limit()
            kwargs: Dict[str, Any] = {"limit": page_size, "offset_date": offset_date, "offset_id": offset_id}
            if offset_peer is not None:
                kwargs["offset_peer"] = offset_peer
            page = await self.client.get_dialogs(**kwargs)
            if not page or len(page) < page_size:
                return
            # A dialog without messages cannot be an offset: continue from the last one that has them.
            last = next((d for d in reversed(page) if getattr(d, "message", None) is not None), None)
            if last is None:
                return
            offset_date, offset_id, offset_peer = last.message.date, last.message.id, last.input_entity

    @write_operation("nothing was changed")
    async def upsert_folder(
        self,
        title: str,
        include_chat_ids: List[Union[int, str]],
        mode: str = "replace",
        color: Optional[int] = None,
        set_color: bool = False,
        emoticon: Optional[str] = None,
        set_emoticon: bool = False,
    ) -> Dict[str, Any]:
        """Create or update ONE folder found by exact title; only its peers/color/emoticon change.

        Other folders are never read-modified or deleted. Raises InvalidInputError for bad input and
        FolderError(status, msg): 422 limits/unresolved peers/empty result, 409 title is a shared chatlist or no free id,
        502 upstream failure. FloodWait: FloodRefusedError.
        """
        title = title or ""
        if not title.strip():
            raise InvalidInputError("title is required")
        if title != title.strip():
            raise InvalidInputError("title must not have leading/trailing spaces")
        if len(title) > FOLDER_TITLE_MAX:
            raise InvalidInputError(f"title longer than {FOLDER_TITLE_MAX} chars")
        if mode not in FOLDER_MODES:
            raise InvalidInputError(f"mode must be one of {list(FOLDER_MODES)}")
        if set_color and color is not None and not (0 <= color <= 6):
            raise InvalidInputError("color must be 0..6 or null")
        validated, error = validate_ids("include_chat_ids", list(include_chat_ids or []))
        if error:
            raise InvalidInputError(error)

        async with self._folder_lock:
            return await self._upsert_folder_locked(
                title, validated, mode, color, set_color, emoticon, set_emoticon
            )

    async def _upsert_folder_locked(
        self,
        title: str,
        validated: List[Union[int, str]],
        mode: str,
        color: Optional[int],
        set_color: bool,
        emoticon: Optional[str],
        set_emoticon: bool,
    ) -> Dict[str, Any]:
        """Body of upsert_folder; caller holds self._folder_lock."""
        from telethon.tl.functions.messages import GetDialogFiltersRequest, UpdateDialogFilterRequest
        from telethon.tl.types import DialogFilter, DialogFilterChatlist

        try:
            # Resolve requested peers first: nothing is written if any id is unknown.
            warmed = [False]
            requested: Dict[str, Any] = {}
            unresolved: List[str] = []
            for cid in validated:
                try:
                    peer = await self._resolve_input_peer(cid, warmed)
                except ValueError:
                    unresolved.append(str(cid))
                    continue
                requested.setdefault(_input_peer_key(peer), peer)
            if unresolved:
                raise FolderError(422, f"could not resolve chats: {', '.join(unresolved)}")

            await self._wait_for_rate_limit()
            result = await self.client(GetDialogFiltersRequest())
            raw_filters = list(getattr(result, "filters", result if isinstance(result, list) else []) or [])

            existing = None
            used_ids = set()
            for f in raw_filters:
                if hasattr(f, "id"):
                    used_ids.add(f.id)
                if isinstance(f, (DialogFilter, DialogFilterChatlist)) and _folder_title_text(f.title) == title:
                    existing = f
                    break
            if isinstance(existing, DialogFilterChatlist):
                raise FolderError(409, f"folder '{title}' is a shared chat list; not modified")

            if existing is None:
                if mode == "remove":
                    raise FolderError(422, f"folder '{title}' does not exist")
                free = [i for i in range(FOLDER_ID_MIN, FOLDER_ID_MAX + 1) if i not in used_ids]
                if not free:
                    raise FolderError(409, "no free folder id")
                folder_id = free[0]
                pinned: Dict[str, Any] = {}
                include: Dict[str, Any] = {}
            else:
                folder_id = existing.id
                pinned = {_input_peer_key(p): p for p in (existing.pinned_peers or [])}
                include = {_input_peer_key(p): p for p in (existing.include_peers or [])}

            before = set(pinned) | set(include)
            if mode == "replace":
                pinned = {k: v for k, v in pinned.items() if k in requested}
                include = {k: v for k, v in requested.items() if k not in pinned}
            elif mode == "add":
                for k, v in requested.items():
                    if k not in pinned and k not in include:
                        include[k] = v
            else:  # remove
                pinned = {k: v for k, v in pinned.items() if k not in requested}
                include = {k: v for k, v in include.items() if k not in requested}
            after = set(pinned) | set(include)

            if len(after) > FOLDER_MAX_PEERS:
                raise FolderError(422, f"folder would hold {len(after)} chats; limit is {FOLDER_MAX_PEERS}")
            has_categories = existing is not None and any(
                getattr(existing, flag, False) for flag in ("contacts", "non_contacts", "groups", "broadcasts", "bots")
            )
            if not after and not has_categories:
                raise FolderError(422, "folder would be empty; Telegram rejects empty folders (no DELETE here)")

            if existing is not None:
                # Copy every constructor field of the existing filter, then override ours.
                import inspect
                params = [p for p in inspect.signature(DialogFilter.__init__).parameters if p != "self"]
                kwargs = {p: getattr(existing, p, None) for p in params}
                kwargs["exclude_peers"] = list(existing.exclude_peers or [])
            else:
                kwargs = {"id": folder_id, "title": _make_folder_title(title), "exclude_peers": []}
            kwargs["pinned_peers"] = list(pinned.values())
            kwargs["include_peers"] = list(include.values())
            if set_color:
                kwargs["color"] = color
            if set_emoticon:
                kwargs["emoticon"] = emoticon or None
            new_filter = DialogFilter(**kwargs)

            changed = (
                existing is None
                or before != after
                or (set_color and getattr(existing, "color", None) != color)
                or (set_emoticon and getattr(existing, "emoticon", None) != (emoticon or None))
            )
            if changed:
                await self._wait_for_rate_limit()
                await self.client(UpdateDialogFilterRequest(id=folder_id, filter=new_filter))

            return {
                "action": "created" if existing is None else ("updated" if changed else "unchanged"),
                "id": folder_id,
                "title": title,
                "mode": mode,
                "color": new_filter.color if hasattr(new_filter, "color") else None,
                "emoticon": getattr(new_filter, "emoticon", None),
                "pinned_count": len(pinned),
                "include_count": len(include),
                "added": sorted(after - before),
                "removed": sorted(before - after),
                "include_peer_ids": list(include.keys()),
            }
        except (FolderError, *_PASS_THROUGH):
            raise
        except Exception as e:
            raise FolderError(502, log_and_format_error("upsert_folder", e, title=title, mode=mode))

    async def get_chat(self, chat_id: Union[int, str]) -> str:
        """Get detailed information about a specific chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(chat_id)
            info = format_entity(entity)

            if isinstance(entity, (Chat, Channel)):
                full_chat = await self.client(functions.channels.GetFullChannelRequest(entity))
                if hasattr(full_chat, "full_chat"):
                    info["about"] = getattr(full_chat.full_chat, "about", None)
                    info["participants_count"] = getattr(
                        full_chat.full_chat, "participants_count", None
                    )

            return json.dumps(info, indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("get_chat", e, chat_id=chat_id)

    async def get_read_status(self, chat_id: Union[int, str]) -> str:
        """Read receipt status for a single chat.

        Returns JSON with read_outbox_max_id (peer прочитал наши исходящие <= этому id),
        read_inbox_max_id (мы прочитали входящие <= этому id), top_message_id, unread_count.
        Используется чтобы понять прочитал ли собеседник конкретное сообщение:
        sent_message_id <= read_outbox_max_id ⇒ прочитано.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_input_entity(chat_id)
            peer_dialogs = await self.client(
                functions.messages.GetPeerDialogsRequest(peers=[entity])
            )
            if not peer_dialogs.dialogs:
                return json.dumps(
                    {"error": "dialog_not_found", "chat_id": chat_id},
                    default=json_serializer,
                )
            raw = peer_dialogs.dialogs[0]
            return json.dumps(
                {
                    "chat_id": chat_id,
                    "read_outbox_max_id": getattr(raw, "read_outbox_max_id", None),
                    "read_inbox_max_id": getattr(raw, "read_inbox_max_id", None),
                    "top_message_id": getattr(raw, "top_message", None),
                    "unread_count": getattr(raw, "unread_count", None),
                },
                default=json_serializer,
            )
        except TelethonFloodWaitError as e:
            return log_and_format_error("get_read_status", e, note=f"FloodWait: {e.seconds}s")
        except Exception as e:
            return log_and_format_error("get_read_status", e, chat_id=chat_id)

    # ==================== Message Operations ====================

    async def get_message(
        self, chat_id: Union[int, str], message_id: int
    ) -> str:
        """Get a single message by ID from a specific chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            try:
                entity = await self.client.get_entity(chat_id)
            except TelethonFloodWaitError as e:
                wait_time = min(float(getattr(e, 'seconds', 0)), 3600.0)
                if wait_time > 0:
                    await asyncio.sleep(wait_time + random.uniform(0, 1))
                    entity = await self.client.get_entity(chat_id)
                else:
                    raise
            
            try:
                message = await self.client.get_messages(entity, ids=message_id)
            except TelethonFloodWaitError as e:
                wait_time = min(float(getattr(e, 'seconds', 0)), 3600.0)
                if wait_time > 0:
                    await asyncio.sleep(wait_time + random.uniform(0, 1))
                    message = await self.client.get_messages(entity, ids=message_id)
                else:
                    raise
            
            if not message:
                return "Message not found"
            
            # Форматируем сообщение
            sender_name = get_sender_name(message)
            
            result = {
                "id": message.id,
                "sender": sender_name,
                # Additive: direction and author id straight from Telegram.
                "out": bool(getattr(message, "out", False)),
                "sender_id": getattr(message, "sender_id", None),
                "date": message.date.isoformat(),
                "text": message.message or "",
                "reply_to": message.reply_to.reply_to_msg_id if message.reply_to else None,
                "has_media": bool(message.media),
                "media_type": type(message.media).__name__ if message.media else None,
            }
            # Additive media metadata (2026-10-16): None when not applicable.
            media_desc = describe_media(message.media)
            result["media_kind"] = media_desc.kind if media_desc else None
            result["media_marker"] = media_marker(media_desc) or None
            result["file_name"] = media_desc.file_name if media_desc else None
            result["mime_type"] = media_desc.mime_type if media_desc else None
            result["size"] = media_desc.size if media_desc else None
            result["duration"] = media_desc.duration if media_desc else None
            if message.media and type(message.media).__name__ == "MessageMediaPoll":
                poll_payload = {}
                poll = getattr(message.media, "poll", None)
                results = getattr(message.media, "results", None)
                if poll is not None:
                    question = getattr(poll, "question", None)
                    q_text = getattr(question, "text", None) if question is not None else None
                    poll_payload["question"] = q_text or (question if isinstance(question, str) else "")
                    poll_payload["closed"] = bool(getattr(poll, "closed", False))
                    poll_payload["public_voters"] = bool(getattr(poll, "public_voters", False))
                    poll_payload["multiple_choice"] = bool(getattr(poll, "multiple_choice", False))
                    answers = []
                    for ans in getattr(poll, "answers", []) or []:
                        text_obj = getattr(ans, "text", None)
                        a_text = getattr(text_obj, "text", None) if text_obj is not None else None
                        answers.append({"text": a_text or (text_obj if isinstance(text_obj, str) else "")})
                    poll_payload["answers"] = answers
                if results is not None:
                    poll_payload["total_voters"] = getattr(results, "total_voters", None)
                    res_list = []
                    for r in getattr(results, "results", []) or []:
                        res_list.append({
                            "voters": getattr(r, "voters", 0),
                            "chosen": bool(getattr(r, "chosen", False)),
                        })
                    poll_payload["results"] = res_list
                if poll is not None and not poll_payload.get("results"):
                    try:
                        from telethon.tl.functions.messages import GetPollResultsRequest
                        upd = await self.client(GetPollResultsRequest(peer=entity, msg_id=message_id, poll_hash=getattr(poll, "id", 0)))
                        for u in getattr(upd, "updates", []) or []:
                            r2 = getattr(u, "results", None)
                            if r2 is None:
                                continue
                            r2_inner = getattr(r2, "results", None)
                            if not r2_inner:
                                continue
                            res_list = []
                            for r in r2_inner:
                                res_list.append({
                                    "voters": getattr(r, "voters", 0),
                                    "chosen": bool(getattr(r, "chosen", False)),
                                })
                            poll_payload["results"] = res_list
                            tv = getattr(r2, "total_voters", None)
                            if tv is not None:
                                poll_payload["total_voters"] = tv
                            break
                    except Exception as poll_err:
                        poll_payload["results_error"] = str(poll_err)
                if poll_payload:
                    result["poll"] = poll_payload
            # Extract entities with URLs (TextUrl type)
            if message.entities:
                entities_list = []
                text = message.message or ""
                for entity in message.entities:
                    entity_info = {
                        "type": type(entity).__name__,
                        "offset": entity.offset,
                        "length": entity.length,
                        "text": text[entity.offset:entity.offset + entity.length] if text else "",
                    }
                    if hasattr(entity, "url") and entity.url:
                        entity_info["url"] = entity.url
                    if hasattr(entity, "user_id") and entity.user_id:
                        entity_info["user_id"] = entity.user_id
                    entities_list.append(entity_info)
                if entities_list:
                    result["entities"] = entities_list
            # Возвращаем JSON строку, make_response обернёт в success/error
            return json.dumps(result, indent=2, default=json_serializer)
            
        except Exception as e:
            return log_and_format_error("get_message", e, chat_id=chat_id, message_id=message_id)

    async def get_messages(
        self, chat_id: Union[int, str], page: int = 1, page_size: int = 20
    ) -> str:
        """Get paginated messages from a specific chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            # Rate limiting protection for read operations
            await self._wait_for_rate_limit()
            try:
                entity = await self.client.get_entity(chat_id)
            except TelethonFloodWaitError as e:
                wait_time = min(float(getattr(e, 'seconds', 0)), 3600.0)
                if wait_time > 0:
                    await asyncio.sleep(wait_time + random.uniform(0, 1))
                    entity = await self.client.get_entity(chat_id)
                else:
                    raise
            
            await self._wait_for_rate_limit()
            offset = (page - 1) * page_size
            try:
                messages = await self.client.get_messages(entity, limit=page_size, add_offset=offset)
            except TelethonFloodWaitError as e:
                wait_time = min(float(getattr(e, 'seconds', 0)), 3600.0)
                if wait_time > 0:
                    await asyncio.sleep(wait_time + random.uniform(0, 1))
                    messages = await self.client.get_messages(entity, limit=page_size, add_offset=offset)
                else:
                    raise
            
            if not messages:
                return "No messages found for this page."
            lines = []
            for msg in messages:
                sender_name = get_sender_name(msg)
                reply_info = ""
                if msg.reply_to and msg.reply_to.reply_to_msg_id:
                    reply_info = f" | reply to {msg.reply_to.reply_to_msg_id}"
                engagement_info = get_engagement_info(msg)
                lines.append(
                    f"ID: {msg.id} | {sender_name} | Date: {msg.date}{reply_info}{engagement_info} | Message: {message_text_with_marker(msg.message, msg.media)}"
                )
            return "\n".join(lines)
        except Exception as e:
            return log_and_format_error("get_messages", e, chat_id=chat_id, page=page)

    async def get_history(
        self, chat_id: Union[int, str], before_id: Optional[int] = None, min_id: int = 0, limit: int = 20
    ) -> Dict[str, Any]:
        """One page of typed records with min_id < id < before_id, newest first.

        The cursor is a message id, so new and deleted messages never shift the pages. An empty page
        (next_before_id = None) means the end of the interval; a short page does not.

        Raises:
            HistoryError: chat_not_found, bad_chat_id, flood_wait or upstream_error – never an empty page.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise HistoryError(400, "bad_chat_id")
        try:
            peer = await self._resolve_history_peer(chat_id)
            await self._wait_for_rate_limit()
            messages = await self.client.get_messages(peer, limit=limit, offset_id=before_id or 0, min_id=min_id)
            records = [history_record(m) for m in messages]
            return {
                "schema_version": HISTORY_SCHEMA_VERSION,
                "chat_id": utils.get_peer_id(peer),
                "messages": records,
                "next_before_id": records[-1]["id"] if records else None,
            }
        except HistoryError:
            raise
        except TelethonFloodWaitError as e:
            raise HistoryError(429, "flood_wait", retry_after=int(e.seconds)) from e
        except (ChannelInvalidError, ChannelPrivateError, ChatIdInvalidError, PeerIdInvalidError) as e:
            raise HistoryError(404, "chat_not_found") from e
        except Exception as e:
            log_and_format_error("get_history", e, chat_id=chat_id)
            raise HistoryError(502, "upstream_error") from e

    async def _resolve_history_peer(self, chat_id: Union[int, str]) -> Any:
        """Peer of a chat; after a restart the session knows no chats, so a miss loads the dialogs once."""
        await self._wait_for_rate_limit()
        try:
            return await self.client.get_input_entity(chat_id)
        except ValueError as e:
            if (self._dialogs_warmed_at is not None
                    and time.monotonic() - self._dialogs_warmed_at < DIALOGS_WARMUP_INTERVAL_S):
                raise HistoryError(404, "chat_not_found") from e
        await self._warm_entity_cache()
        self._dialogs_warmed_at = time.monotonic()  # only after a complete load: a failed one must be repeated
        await self._wait_for_rate_limit()
        try:
            return await self.client.get_input_entity(chat_id)
        except ValueError as e:
            raise HistoryError(404, "chat_not_found") from e

    async def _ensure_may_write(self, entity: Any) -> None:
        """Never write first: a private chat needs at least one incoming message from the peer.

        Groups/channels and Saved Messages pass. Raises SendRefusedError otherwise.
        """
        if not isinstance(entity, User) or getattr(entity, "is_self", False):
            return
        # Page the history ourselves: Telethon filters `from_user` locally in private chats,
        # so a small limit can end the search on our own outgoing messages (false refusal).
        offset_id = 0
        for _ in range(FIRST_WRITE_MAX_PAGES):
            await self._wait_for_rate_limit()
            page = await self.client.get_messages(entity, limit=FIRST_WRITE_PAGE_SIZE, offset_id=offset_id)
            page = list(page or [])
            # A service message («X joined Telegram», a call) is not a message the person wrote.
            if any(getattr(m, "out", True) is False and getattr(m, "action", None) is None for m in page):
                await self._wait_for_rate_limit()  # space the guard read from the send itself
                return
            if len(page) < FIRST_WRITE_PAGE_SIZE:
                break
            offset_id = min(m.id for m in page)
        # End of history (or page cap) with no incoming message seen.
        logger.warning("send refused: contact %s never wrote first", getattr(entity, "id", "?"))
        raise SendRefusedError()

    async def _ensure_may_invite(self, entity: Any) -> None:
        """Never write first, invitations included: a person must have written to us before.

        Bots pass (adding a bot disturbs nobody). Raises SendRefusedError otherwise.
        """
        if getattr(entity, "bot", False):
            await self._wait_for_rate_limit()
            return
        try:
            await self._ensure_may_write(entity)
        except SendRefusedError:
            raise SendRefusedError(INVITE_REFUSAL.format(user=getattr(entity, "id", "?"))) from None

    async def _ensure_may_promote(self, channel: Any, user: Any) -> None:
        """Promoting somebody outside the chat adds them, so then the invitation rule applies."""
        if getattr(user, "bot", False):
            return
        await self._wait_for_rate_limit()
        try:
            result = await self.client(functions.channels.GetParticipantRequest(channel=channel, participant=user))
            member = result.participant
            # «Banned» also covers members with restrictions; only those with `left` are outside.
            outside = isinstance(member, ChannelParticipantLeft) or (
                isinstance(member, ChannelParticipantBanned) and bool(member.left))
            if not outside:
                return
        except UserNotParticipantError:
            pass
        await self._ensure_may_invite(user)

    @write_operation("nothing was sent")
    async def send_message(
        self,
        chat_id: Union[int, str],
        message: str,
        reply_to: Optional[int] = None,
        parse_mode: Optional[str] = None,
    ) -> str:
        """Send a message to a chat with rate limiting protection."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        # Проверка лимита сообщений для конкретного чата
        await self._check_message_rate_limit(chat_id)
        
        # Ожидание перед запросом для соблюдения общего rate limit
        await self._wait_for_rate_limit()

        try:
            entity = await self.client.get_entity(chat_id)
            await self._ensure_may_write(entity)
            result, failure = await self._send_once("send_message", self.client.send_message(
                entity, message, reply_to=reply_to, parse_mode=parse_mode
            ), chat_id=chat_id)
            return failure or f"Message sent successfully. Message ID: {result.id}"
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("send_message", e, chat_id=chat_id)

    @write_operation("nothing was sent")
    async def send_file(
        self,
        chat_id: Union[int, str],
        file_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[int] = None,
        parse_mode: Optional[str] = None,
    ) -> str:
        """Send a file/photo from the outbox folder to a chat with rate limiting protection.

        Raises PathRefusedError when file_path is outside OUTBOX_DIR.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        resolved = resolve_inside(OUTBOX_DIR, file_path, "outbox")
        if not resolved.is_file():
            raise InvalidInputError(f"file not found: {file_path} (put it into {OUTBOX_DIR} first)")
        file_path = str(resolved)

        await self._check_message_rate_limit(chat_id)
        await self._wait_for_rate_limit()

        try:
            entity = await self.client.get_entity(chat_id)
            await self._ensure_may_write(entity)
            result, failure = await self._send_once("send_file", self.client.send_file(
                entity,
                file_path,
                caption=caption,
                reply_to=reply_to,
                parse_mode=parse_mode,
            ), chat_id=chat_id)
            return failure or f"File sent successfully. Message ID: {result.id}"
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("send_file", e, chat_id=chat_id)

    @write_operation("nothing was changed")
    async def edit_message(
        self, chat_id: Union[int, str], message_id: int, new_text: str
    ) -> str:
        """Edit a message with rate limiting protection. The never-write-first rule applies (SendRefusedError)."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        # Проверка лимита редактирования
        await self._check_edit_rate_limit()
        
        # Ожидание перед запросом для соблюдения общего rate limit
        await self._wait_for_rate_limit()

        try:
            entity = await self.client.get_entity(chat_id)
            await self._ensure_may_write(entity)
            await self.client.edit_message(entity, message_id, new_text)
            return f"Message {message_id} edited successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("edit_message", e, chat_id=chat_id, message_id=message_id)

    async def _ensure_may_react(self, entity: Any, message_id: int) -> None:
        """Reaction guard: a private user dialog (no bots, not Saved Messages), incoming message.

        Raises ReactionRefusedError: 403 not a private user dialog or our own message, 404 no such message.
        """
        if not isinstance(entity, User) or getattr(entity, "is_self", False) or getattr(entity, "bot", False):
            logger.warning("reaction refused: chat %s is not a private user dialog", getattr(entity, "id", "?"))
            raise ReactionRefusedError(403, "reaction refused: only private user dialogs")
        await self._wait_for_rate_limit()
        message = await self.client.get_messages(entity, ids=message_id)
        if message is None:
            raise ReactionRefusedError(404, f"reaction refused: message {message_id} not found in this dialog")
        if getattr(message, "out", True) is not False:
            logger.warning("reaction refused: message %s in chat %s is not incoming", message_id, entity.id)
            raise ReactionRefusedError(403, "reaction refused: only incoming messages")
        if getattr(message, "action", None) is not None:  # «X joined Telegram», a call: the person wrote nothing
            raise ReactionRefusedError(403, "reaction refused: a service notice is not a message of the person")
        await self._wait_for_rate_limit()  # space the guard read from the reaction itself

    async def _react_once(self, chat_id: Union[int, str], message_id: int, emoji: str) -> str:
        """Resolve the dialog, run the guard, send one SendReactionRequest."""
        try:
            entity = await self.client.get_entity(chat_id)
        except ValueError:
            raise ReactionRefusedError(404, "reaction refused: no dialog with this chat")
        await self._ensure_may_react(entity, message_id)
        await self.client(
            functions.messages.SendReactionRequest(
                peer=utils.get_input_peer(entity),
                msg_id=message_id,
                reaction=[ReactionEmoji(emoticon=emoji)],
            )
        )
        return f"Reaction '{emoji}' sent to message {message_id} in chat {chat_id}."

    @write_operation("no reaction was sent")
    async def send_reaction(
        self, chat_id: Union[int, str], message_id: int, emoji: str = REACTION_DEFAULT_EMOJI
    ) -> str:
        """React to an incoming message in a private user dialog with rate limiting protection.

        Guard refusals raise ReactionRefusedError (4xx); Telegram failures return the usual error string.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise ReactionRefusedError(400, f"reaction refused: {error}")

        # A reaction is a chat action: same 1 msg/s per-chat limit as sending
        await self._check_message_rate_limit(chat_id)

        # Wait before the request to respect the global rate limit
        await self._wait_for_rate_limit()

        try:
            return await self._react_once(chat_id, message_id, emoji)
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("send_reaction", e, chat_id=chat_id, message_id=message_id)

    @write_operation("nothing was changed")
    async def delete_message(
        self, chat_id: Union[int, str], message_id: int, revoke: bool = True
    ) -> str:
        """Delete a message."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            await self.client.delete_messages(entity, message_id, revoke=revoke)
            return f"Message {message_id} deleted successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("delete_message", e, chat_id=chat_id, message_id=message_id)

    @write_operation("nothing was sent")
    async def forward_message(
        self, from_chat_id: Union[int, str], to_chat_id: Union[int, str], message_id: int
    ) -> str:
        """Forward a message from one chat to another with rate limiting protection."""
        from_chat_id, error = validate_ids("from_chat_id", from_chat_id)
        if error:
            raise InvalidInputError(error)
        to_chat_id, error = validate_ids("to_chat_id", to_chat_id)
        if error:
            raise InvalidInputError(error)

        # Проверка лимита сообщений для целевого чата
        await self._check_message_rate_limit(to_chat_id)
        
        # Ожидание перед запросом для соблюдения общего rate limit
        await self._wait_for_rate_limit()

        try:
            from_entity = await self.client.get_entity(from_chat_id)
            to_entity = await self.client.get_entity(to_chat_id)
            await self._ensure_may_write(to_entity)
            result, failure = await self._send_once(
                "forward_message", self.client.forward_messages(to_entity, message_id, from_entity),
                from_chat_id=from_chat_id, to_chat_id=to_chat_id)
            return failure or f"Message forwarded successfully. New message ID: {getattr(result, 'id', 'unknown')}"
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error(
                "forward_message", e, from_chat_id=from_chat_id, to_chat_id=to_chat_id
            )

    async def search_messages(
        self,
        chat_id: Union[int, str],
        query: str,
        limit: int = 20,
        from_user: Optional[Union[int, str]] = None,
    ) -> str:
        """Search for messages in a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        from_user, error = validate_ids("from_user", from_user)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(chat_id)
            from_entity = None
            if from_user:
                await self._wait_for_rate_limit()
                from_entity = await self.client.get_entity(from_user)

            await self._wait_for_rate_limit()
            messages = await self.client.get_messages(
                entity, limit=limit, search=query, from_user=from_entity
            )

            if not messages:
                return "No messages found matching the search."

            results = []
            for msg in messages:
                results.append(format_message(msg))

            return json.dumps(results, indent=2, default=json_serializer)
        except TelethonFloodWaitError as e:
            return f"Error: Telegram FloodWait {e.seconds}s, stop requests and retry later"
        except Exception as e:
            return log_and_format_error("search_messages", e, chat_id=chat_id, query=query)

    # ==================== Contact Operations ====================

    async def list_contacts(self) -> str:
        """Get all contacts."""
        try:
            await self._wait_for_rate_limit()
            result = await self.client(functions.contacts.GetContactsRequest(hash=0))
            contacts = []
            for user in result.users:
                contacts.append(format_entity(user))
            return json.dumps(contacts, indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("list_contacts", e)

    async def search_contacts(self, query: str, limit: int = 10) -> str:
        """Search contacts by name or username."""
        try:
            await self._wait_for_rate_limit()
            result = await self.client(functions.contacts.SearchRequest(q=query, limit=limit))
            contacts = []
            for user in result.users:
                contacts.append(format_entity(user))
            return json.dumps(contacts, indent=2, default=json_serializer)
        except TelethonFloodWaitError as e:
            return f"Error: Telegram FloodWait {e.seconds}s, stop requests and retry later"
        except Exception as e:
            return log_and_format_error("search_contacts", e, query=query)

    @write_operation("nothing was changed")
    async def delete_contact(self, user_id: Union[int, str]) -> str:
        """Delete a contact."""
        user_id, error = validate_ids("user_id", user_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(user_id)
            await self.client(functions.contacts.DeleteContactsRequest(id=[entity]))
            return f"Contact {user_id} deleted successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("delete_contact", e, user_id=user_id)

    # ==================== User & Profile Operations ====================

    async def get_me(self) -> str:
        """Get information about the current user."""
        try:
            await self._wait_for_rate_limit()
            me = await self.client.get_me()
            info = format_entity(me)
            return json.dumps(info, indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("get_me", e)

    async def get_user_status(self, user_id: Union[int, str]) -> str:
        """Get the online status of a user."""
        user_id, error = validate_ids("user_id", user_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(user_id)
            if not isinstance(entity, User):
                return "Entity is not a user."

            status = entity.status
            status_info = {
                "user_id": entity.id,
                "status_type": type(status).__name__ if status else "Unknown",
            }

            if hasattr(status, "was_online"):
                status_info["was_online"] = status.was_online.isoformat()

            return json.dumps(status_info, indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("get_user_status", e, user_id=user_id)

    # ==================== Group Operations ====================

    @write_operation("nothing was created")
    async def create_group(self, title: str, users: List[Union[int, str]]) -> str:
        """Create a new group chat, one attempt. Raises SendRefusedError if anybody in users never wrote to us."""
        users, error = validate_ids("users", users)
        if error:
            raise InvalidInputError(error)

        try:
            user_entities = []
            for user_id in users:
                entity = await self.client.get_entity(user_id)
                await self._ensure_may_invite(entity)
                user_entities.append(entity)

        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("create_group", e)
        result, failure = await self._create_once(
            "create_group", title, functions.messages.CreateChatRequest(title=title, users=user_entities))
        if failure:
            return failure

        # The chat exists from here on: never report a failure that would invite a retry
        # (retries created duplicates when result.chats was missing on InvitedUsers).
        chats = _chats_from_result(result)
        if not chats:
            logger.error("create_group: chat created but no chats in %s", type(result).__name__)
            return (
                f"Group '{title}' created, but the chat id could not be read from the response. "
                "Do NOT retry – look it up via /chats/list."
            )
        chat_id = chats[0].id
        message = f"Group '{title}' created successfully. Chat ID: {chat_id}"
        missing = _missing_invitees(result)
        if missing:
            message += f" Not invited (privacy settings): {missing}"
        return message

    async def _create_once(self, operation: str, title: str, request: Any) -> Tuple[Any, Optional[str]]:
        """Run a create RPC exactly once. Returns (result, None) or (None, text that says whether to retry).

        A FloodWait is raised: Telegram refused the request, nothing was created.
        """
        try:
            return await self._strict_call(request), None
        except _FLOOD_ERRORS:
            raise
        except Exception as e:
            if _is_definite_rejection(e):
                text = f"Error: Telegram rejected the create ({type(e).__name__}) – nothing was created"
            else:  # timeout, connection loss, Telegram internal error: the chat may exist
                text = (f"Error: outcome unknown ({type(e).__name__}) – do NOT retry; "
                        f"check /chats/list for the title '{title}'")
            return None, log_and_format_error(operation, e, user_message=text)

    @write_operation("nothing was created")
    async def create_supergroup(
        self,
        title: str,
        about: Optional[str] = None,
        users: Optional[List[Union[int, str]]] = None,
    ) -> str:
        """Create a megagroup, invite users one by one and make history visible to new members.

        The chip makes the create call once (no retry, FloodWait raised instead of slept on).
        If the connection drops before the answer, Telethon resends the request after it
        reconnects, so a duplicate chat is still possible. Everything after a successful create is
        best-effort and reported in the JSON result instead of failing the call.
        """
        users, error = validate_ids("users", list(users or []))
        if error:
            raise InvalidInputError(error)
        title = (title or "").strip()
        if not title:
            raise InvalidInputError("title must not be empty")

        result, failure = await self._create_once(
            "create_supergroup", title,
            functions.channels.CreateChannelRequest(title=title, about=about or "", megagroup=True),
        )
        if failure:
            return failure

        # The RPC returned: the supergroup exists. Nothing below may turn into a failure.
        try:
            return await self._finish_supergroup(result, title, users)
        except Exception as e:
            log_and_format_error("create_supergroup.finish", e, title=title)
            channel = next((c for c in _chats_from_result(result) if isinstance(c, Channel)), None)
            return json.dumps(
                {
                    "created": True,
                    "chat_id": utils.get_peer_id(channel) if channel is not None else None,
                    "title": title,
                    "warning": f"created, but post-create steps failed ({type(e).__name__}) – "
                               "do NOT retry; finish invites/history via their endpoints",
                },
                ensure_ascii=False,
            )

    async def _finish_supergroup(self, result: Any, title: str, users: List[Union[int, str]]) -> str:
        """Post-create steps of create_supergroup: invites + history visibility, as JSON."""
        channel = next((c for c in _chats_from_result(result) if isinstance(c, Channel)), None)
        if channel is None:
            logger.error("create_supergroup: created but no Channel in %s", type(result).__name__)
            return json.dumps(
                {
                    "created": True,
                    "chat_id": None,
                    "title": title,
                    "warning": "supergroup created but its id is missing in the response – "
                               "do NOT retry, find it via /chats/list",
                },
                ensure_ascii=False,
            )

        invites: List[Dict[str, Any]] = []
        flood_hit: Optional[int] = None
        for uid in users:
            if flood_hit is not None:
                invites.append({"user": uid, "status": "skipped", "error": f"FloodWait {flood_hit}s earlier"})
                continue
            invites.append(await self._invite_one(channel, uid))
            if invites[-1].get("flood_wait") is not None:
                flood_hit = invites[-1].pop("flood_wait")

        try:
            changed = await self._toggle_prehistory(channel, visible=True)
            history: Dict[str, Any] = {"history_visible": True, "changed": changed}
        except _FLOOD_ERRORS as e:
            history = {"history_visible": None, "error": f"FloodWait {e.seconds}s"}
        except Exception as e:
            log_and_format_error("create_supergroup.history", e, title=title)
            history = {"history_visible": None, "error": f"{type(e).__name__}: {e}"}

        return json.dumps(
            {
                "created": True,
                "chat_id": utils.get_peer_id(channel),
                "title": title,
                "invites": invites,
                "history": history,
            },
            ensure_ascii=False,
        )

    async def _invite_one(self, channel: Any, uid: Union[int, str]) -> Dict[str, Any]:
        """Invite one user to a channel; never raises. Result carries status and reason.

        Status «refused» = the person never wrote to us, no invitation was sent.
        """
        entry: Dict[str, Any] = {"user": uid}
        try:
            await self._wait_for_rate_limit()
            user_entity = await self.client.get_entity(uid)
            await self._ensure_may_invite(user_entity)
            res = await self._strict_call(
                functions.channels.InviteToChannelRequest(channel=channel, users=[user_entity])
            )
            missing = getattr(res, "missing_invitees", None) or []
            if missing:
                entry["status"] = "not_invited"
                entry["error"] = "privacy settings forbid inviting this user"
                entry["premium_would_allow_invite"] = bool(getattr(missing[0], "premium_would_allow_invite", False))
            else:
                entry["status"] = "invited"
        except SendRefusedError as e:
            entry["status"] = "refused"
            entry["error"] = e.message
        except _FLOOD_ERRORS as e:
            entry["status"] = "error"
            entry["error"] = f"FloodWait {e.seconds}s"
            entry["flood_wait"] = e.seconds
        except Exception as e:
            log_and_format_error("create_supergroup.invite", e, user=uid)
            entry["status"] = "error"
            entry["error"] = f"{type(e).__name__}: {e}"
        return entry

    async def _toggle_prehistory(self, channel: Any, visible: bool) -> bool:
        """Set 'history visible to new members'. Returns False if it already had that value."""
        try:
            await self._strict_call(
                functions.channels.TogglePreHistoryHiddenRequest(channel=channel, enabled=not visible)
            )
        except ChatNotModifiedError:
            return False
        return True

    @write_operation("nothing was changed")
    async def set_history_visible(self, chat_id: Union[int, str], visible: bool = True) -> str:
        """Toggle chat history visibility for new members (supergroups/channels only)."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(chat_id)
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("set_history_visible", e, chat_id=chat_id)

        if isinstance(entity, (Chat, ChatForbidden)):
            return (
                f"Error: chat {chat_id} is a basic group – history visibility for new members "
                "exists only in supergroups. Create the chat via POST /supergroups instead."
            )
        if not isinstance(entity, Channel):
            return f"Error: chat {chat_id} is not a supergroup or channel"

        try:
            changed = await self._toggle_prehistory(entity, visible)
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("set_history_visible", e, chat_id=chat_id)

        return json.dumps(
            {"chat_id": utils.get_peer_id(entity), "history_visible": visible, "changed": changed}
        )

    @write_operation("nobody was invited")
    async def invite_to_group(
        self, chat_id: Union[int, str], user_ids: List[Union[int, str]]
    ) -> str:
        """Invite users to a group or channel and say who was added and who was not.

        Raises SendRefusedError (nobody is invited) if anybody in user_ids never wrote to us.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        user_ids, error = validate_ids("user_ids", user_ids)
        if error:
            raise InvalidInputError(error)
        if not user_ids:
            raise InvalidInputError("user_ids must not be empty")

        try:
            entity = await self.client.get_entity(chat_id)
            people = []
            for user_id in user_ids:
                user_entity = await self.client.get_entity(user_id)
                await self._ensure_may_invite(user_entity)
                people.append((user_id, user_entity))

            if isinstance(entity, Channel):
                result = await self.client(functions.channels.InviteToChannelRequest(
                    channel=entity, users=[user for _, user in people]))
                blocked = _missing_invitees(result)
                failed = {ref: PRIVACY_REASON for ref, user in people if user.id in blocked}
            else:
                failed = await self._add_to_basic_group(entity, people)
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("invite_to_group", e, chat_id=chat_id)

        if not failed:
            return f"Users invited to chat {chat_id} successfully."
        not_added = "; ".join(f"{ref} – {reason}" for ref, reason in failed.items())
        added = [ref for ref, _ in people if ref not in failed]
        if not added:
            return f"Error: nobody was added to chat {chat_id}. NOT added: {not_added}"
        return f"Invited to chat {chat_id}: {', '.join(map(str, added))}. NOT added: {not_added}"

    async def _add_to_basic_group(self, chat: Any, people: List[Tuple[Union[int, str], Any]]) -> Dict[Any, str]:
        """Add people to a basic group one by one. Returns {user: reason} for those who were not added.

        A FloodWait is raised only while certainly nobody has been added; later it becomes the reason for the rest.
        """
        failed: Dict[Any, str] = {}
        maybe_added = False
        for index, (ref, user) in enumerate(people):
            try:
                await self._wait_for_rate_limit()
                result = await self.client(
                    functions.messages.AddChatUserRequest(chat_id=chat.id, user_id=user, fwd_limit=50))
            except _FLOOD_ERRORS as e:
                if len(failed) == index and not maybe_added:
                    raise
                failed.update({rest: f"FloodWait {e.seconds}s, repeat after the wait" for rest, _ in people[index:]})
                break
            except Exception as e:
                log_and_format_error("invite_to_group", e, chat_id=chat.id)
                failed[ref] = type(e).__name__
                if not _is_definite_rejection(e):
                    maybe_added = True
                    failed[ref] = f"outcome unknown ({failed[ref]}), check the participants before repeating"
                continue
            if user.id in _missing_invitees(result):
                failed[ref] = PRIVACY_REASON
        return failed

    @write_operation("nothing was changed")
    async def leave_chat(self, chat_id: Union[int, str]) -> str:
        """Leave a group or channel."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            if isinstance(entity, Channel):
                await self.client(functions.channels.LeaveChannelRequest(channel=entity))
            else:
                await self.client(functions.messages.DeleteChatUserRequest(
                    chat_id=entity.id, user_id="me"
                ))
            return f"Left chat {chat_id} successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("leave_chat", e, chat_id=chat_id)

    async def get_participants(
        self, chat_id: Union[int, str], limit: int = 100, offset: int = 0
    ) -> str:
        """Get participants of a group or channel."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(chat_id)
            await self._wait_for_rate_limit()
            # Telethon 1.43 has no offset kwarg: skip the first `offset` items manually
            participants = list(await self.client.get_participants(entity, limit=limit + offset))[offset:]

            results = []
            for user in participants:
                results.append(format_entity(user))

            return json.dumps(results, indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("get_participants", e, chat_id=chat_id)

    # ==================== Admin Operations ====================

    async def get_admins(self, chat_id: Union[int, str]) -> str:
        """Get administrators of a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(chat_id)
            await self._wait_for_rate_limit()
            if isinstance(entity, Channel):
                participants = await self.client.get_participants(
                    entity, filter=ChannelParticipantsAdmins
                )
            else:
                full_chat = await self.client(functions.messages.GetFullChatRequest(entity.id))
                admin_ids = [
                    p.user_id for p in full_chat.full_chat.participants.participants
                    if hasattr(p, "admin_rights") or getattr(p, "is_admin", False)
                ]
                participants = [
                    user for user in full_chat.users if user.id in admin_ids
                ]

            results = []
            for user in participants:
                results.append(format_entity(user))

            return json.dumps(results, indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("get_admins", e, chat_id=chat_id)

    @write_operation("nothing was changed")
    async def promote_admin(
        self,
        chat_id: Union[int, str],
        user_id: Union[int, str],
        title: Optional[str] = None,
    ) -> str:
        """Promote a user to admin.

        Raises SendRefusedError for somebody outside the chat who never wrote to us.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        user_id, error = validate_ids("user_id", user_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            user = await self.client.get_entity(user_id)
            await self._ensure_may_promote(entity, user)

            rights = ChatAdminRights(
                change_info=True,
                delete_messages=True,
                ban_users=True,
                invite_users=True,
                pin_messages=True,
                manage_call=True,
            )

            await self.client(
                functions.channels.EditAdminRequest(
                    channel=entity, user_id=user, admin_rights=rights, rank=title or ""
                )
            )

            return f"User {user_id} promoted to admin in chat {chat_id}."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("promote_admin", e, chat_id=chat_id, user_id=user_id)

    @write_operation("nothing was changed")
    async def ban_user(
        self, chat_id: Union[int, str], user_id: Union[int, str], until_date: Optional[int] = None
    ) -> str:
        """Ban a user from a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        user_id, error = validate_ids("user_id", user_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            user = await self.client.get_entity(user_id)

            rights = ChatBannedRights(
                until_date=until_date,
                view_messages=True,
                send_messages=True,
                send_media=True,
                send_stickers=True,
                send_gifs=True,
            )

            await self.client(
                functions.channels.EditBannedRequest(channel=entity, participant=user, banned_rights=rights)
            )

            return f"User {user_id} banned from chat {chat_id}."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("ban_user", e, chat_id=chat_id, user_id=user_id)

    @write_operation("nothing was changed")
    async def unban_user(self, chat_id: Union[int, str], user_id: Union[int, str]) -> str:
        """Unban a user from a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        user_id, error = validate_ids("user_id", user_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            user = await self.client.get_entity(user_id)

            rights = ChatBannedRights(until_date=None, view_messages=False)

            await self.client(
                functions.channels.EditBannedRequest(channel=entity, participant=user, banned_rights=rights)
            )

            return f"User {user_id} unbanned from chat {chat_id}."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("unban_user", e, chat_id=chat_id, user_id=user_id)

    # ==================== Channel Operations ====================

    @write_operation("nothing was changed")
    async def get_invite_link(self, chat_id: Union[int, str]) -> str:
        """Get the invite link for a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)

            if isinstance(entity, Channel):
                result = await self.client(
                    functions.messages.ExportChatInviteRequest(peer=entity)
                )
                return f"Invite link: {result.link}"
            else:
                result = await self.client(
                    functions.messages.ExportChatInviteRequest(peer=entity)
                )
                return f"Invite link: {result.link}"
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("get_invite_link", e, chat_id=chat_id)

    async def resolve_username(self, username: str) -> str:
        """Resolve a username to get entity information."""
        # Telethon looks up a name of digits only as a phone number.
        if not re.fullmatch(r"@?[a-zA-Z0-9_]{2,64}", username) or username.lstrip("@").isdecimal():
            raise InvalidInputError("Invalid username: latin letters, digits and «_» are allowed, not only digits.")
        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(username)
            return json.dumps(format_entity(entity), indent=2, default=json_serializer)
        except Exception as e:
            return log_and_format_error("resolve_username", e, username=username)

    # ==================== Notification Operations ====================

    @write_operation("nothing was changed")
    async def mute_chat(self, chat_id: Union[int, str], mute_until: Optional[int] = None) -> str:
        """Mute notifications for a chat until a Unix time; without it, forever."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        if mute_until and mute_until <= time.time():
            raise InvalidInputError("mute_until must be a Unix time in the future, in seconds")

        try:
            entity = await self.client.get_entity(chat_id)
            settings = InputPeerNotifySettings(
                mute_until=mute_until or 2147483647  # Max int = forever
            )
            await self.client(
                functions.account.UpdateNotifySettingsRequest(
                    peer=InputNotifyPeer(peer=utils.get_input_peer(entity)), settings=settings
                )
            )
            return f"Chat {chat_id} muted successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("mute_chat", e, chat_id=chat_id)

    @write_operation("nothing was changed")
    async def unmute_chat(self, chat_id: Union[int, str]) -> str:
        """Unmute notifications for a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            settings = InputPeerNotifySettings(mute_until=0)
            await self.client(
                functions.account.UpdateNotifySettingsRequest(
                    peer=InputNotifyPeer(peer=utils.get_input_peer(entity)), settings=settings
                )
            )
            return f"Chat {chat_id} unmuted successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("unmute_chat", e, chat_id=chat_id)

    # ==================== Archive Operations ====================

    @write_operation("nothing was changed")
    async def archive_chat(self, chat_id: Union[int, str]) -> str:
        """Archive a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            await self.client(
                functions.folders.EditPeerFoldersRequest(
                    folder_peers=[InputFolderPeer(peer=utils.get_input_peer(entity), folder_id=1)]
                )
            )
            return f"Chat {chat_id} archived successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("archive_chat", e, chat_id=chat_id)

    @write_operation("nothing was changed")
    async def unarchive_chat(self, chat_id: Union[int, str]) -> str:
        """Unarchive a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            entity = await self.client.get_entity(chat_id)
            await self.client(
                functions.folders.EditPeerFoldersRequest(
                    folder_peers=[InputFolderPeer(peer=utils.get_input_peer(entity), folder_id=0)]
                )
            )
            return f"Chat {chat_id} unarchived successfully."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("unarchive_chat", e, chat_id=chat_id)

    # ==================== Draft Operations ====================

    @write_operation("nothing was changed")
    async def save_draft(
        self, chat_id: Union[int, str], message: str, reply_to: Optional[int] = None
    ) -> str:
        """Save a draft message to a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            peer = await self.client.get_input_entity(chat_id)
            await self.client(
                functions.messages.SaveDraftRequest(
                    peer=peer, message=message,
                    reply_to=InputReplyToMessage(reply_to_msg_id=reply_to) if reply_to else None
                )
            )
            return f"Draft saved to chat {chat_id}."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("save_draft", e, chat_id=chat_id)

    @write_operation("nothing was changed")
    async def clear_draft(self, chat_id: Union[int, str]) -> str:
        """Clear a draft from a chat."""
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        try:
            peer = await self.client.get_input_entity(chat_id)
            await self.client(functions.messages.SaveDraftRequest(peer=peer, message=""))
            return f"Draft cleared from chat {chat_id}."
        except _PASS_THROUGH:
            raise
        except Exception as e:
            return log_and_format_error("clear_draft", e, chat_id=chat_id)

    # ==================== Media Operations ====================

    async def _read_with_floodwait(self, factory):
        """Run a read call under the global rate limit; on FloodWait sleep (<=1h) and retry once."""
        await self._wait_for_rate_limit()
        try:
            return await factory()
        except TelethonFloodWaitError as e:
            wait_time = min(float(getattr(e, "seconds", 0)), 3600.0)
            if wait_time <= 0:
                raise
            await asyncio.sleep(wait_time + random.uniform(0, 1))
            await self._wait_for_rate_limit()
            return await factory()

    @asynccontextmanager
    async def _key_lock(self, key: Any):
        """Refcounted per-key asyncio lock; entry is dropped when nobody uses it."""
        entry = self._media_locks.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._media_locks[key] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._media_locks.get(key) is entry:
                del self._media_locks[key]

    async def _download_with_slot(self, message: Any, file_arg: str) -> Any:
        """Telegram download under the download semaphore + global rate limit.

        On FloodWait the semaphore slot is RELEASED while sleeping (<=1h), then
        re-acquired for a single retry; a second FloodWait propagates.

        Known limit: Telethon auto-sleeps FloodWaits <= client.flood_sleep_threshold
        (default 60 s) INSIDE download_media, and download_media has no per-call
        override (only client(request, flood_sleep_threshold=...) does). We do not
        change the client-wide threshold (other callers rely on it), so a slot may
        be held up to ~60 s by that internal sleep. Other downloads simply queue on
        the semaphore (no timeout, no failure) until a slot frees up.
        """
        for attempt in range(2):
            flood_wait = 0.0
            async with self._media_semaphore:
                await self._wait_for_rate_limit()
                try:
                    return await asyncio.wait_for(
                        self.client.download_media(message, file=file_arg),
                        timeout=MEDIA_DOWNLOAD_TIMEOUT_S,
                    )
                except asyncio.TimeoutError:
                    raise MediaFetchError(504, "Download timeout (5 minutes exceeded)")
                except TelethonFloodWaitError as e:
                    flood_wait = min(float(getattr(e, "seconds", 0)), 3600.0)
                    if flood_wait <= 0 or attempt == 1:
                        raise
            # Slot released: other downloads proceed while this one backs off.
            await asyncio.sleep(flood_wait + random.uniform(0, 1))
        raise MediaFetchError(502, "Failed to download")  # unreachable

    def _media_cache_paths(self, chat_id: Union[int, str], message_id: int) -> Dict[str, Path]:
        chat_dir = MEDIA_CACHE_DIR / _safe_component(chat_id)
        base = _safe_component(message_id)
        return {
            "dir": chat_dir,
            "meta": chat_dir / f"{base}.meta.json",
            "transcript": chat_dir / f"{base}.transcript.txt",
            "base": chat_dir / base,
        }

    def _read_cached_media(self, paths: Dict[str, Path]) -> Optional[Dict[str, Any]]:
        if not paths["meta"].is_file():
            return None
        try:
            meta = json.loads(paths["meta"].read_text(encoding="utf-8"))
            cached_path = Path(meta.get("path", ""))
            if cached_path.is_file() and cached_path.stat().st_size == meta.get("size"):
                meta["cached"] = True
                return meta
        except (OSError, ValueError):
            pass  # corrupt sidecar -> re-download
        return None

    async def fetch_media(
        self,
        chat_id: Union[int, str],
        message_id: int,
        output_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Download message media (cached) and return metadata.

        Returns {success, path, file_name, mime_type, size, kind, duration, cached}.
        Raises MediaFetchError(status_code, message) on failure, InvalidInputError / PathRefusedError on bad input.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)

        target: Optional[Path] = None
        if output_path:
            into_dir = output_path.endswith("/")
            target = resolve_inside(EXPORT_DIR, output_path, "export", allow_folder_itself=into_dir)
            if into_dir:
                target.mkdir(parents=True, exist_ok=True, mode=0o700)

        paths = self._media_cache_paths(chat_id, message_id)

        # Cache hit outside the lock: no Telegram call at all.
        if not output_path:
            cached = self._read_cached_media(paths)
            if cached:
                return cached

        async with self._key_lock(("media", str(chat_id), message_id)):
            if not output_path:
                cached = self._read_cached_media(paths)  # another caller may have finished
                if cached:
                    return cached
            try:
                return await self._fetch_media_locked(chat_id, message_id, paths, target)
            except TelethonFloodWaitError as e:
                raise MediaFetchError(429, f"Telegram FloodWait {getattr(e, 'seconds', '?')}s, retry later")

    async def _download_part(self, message: Any, root: Path, folder: Path) -> Path:
        """Download into a temp file in folder whose name the chip chose, and check where it really landed.

        Telethon never gets a directory: it would take the file name from the sender.

        Raises:
            PathRefusedError: The file is outside root; it has been removed.
            MediaFetchError: Nothing was downloaded, or the file is too large.
        """
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        part = folder / f".{_secrets.token_hex(8)}.part"
        try:
            downloaded = await self._download_with_slot(message, str(part))
            if not downloaded:
                raise MediaFetchError(502, "Failed to download")
            real = Path(downloaded).resolve()
            if not real.is_relative_to(root.resolve()):
                Path(downloaded).unlink(missing_ok=True)
                raise PathRefusedError("path refused: the downloaded file was outside the allowed folder and was removed")
            os.chmod(real, 0o600)
            size = real.stat().st_size
            if size > MEDIA_MAX_BYTES:
                real.unlink(missing_ok=True)
                raise MediaFetchError(413, f"Media too large: {size} bytes > cap {MEDIA_MAX_BYTES} bytes")
            return real
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    async def _fetch_media_locked(
        self,
        chat_id: Union[int, str],
        message_id: int,
        paths: Dict[str, Path],
        target: Optional[Path],
    ) -> Dict[str, Any]:
        """Download into target (a file, or an existing folder inside EXPORT_DIR), or into the cache when None."""
        entity = await self._read_with_floodwait(lambda: self.client.get_entity(chat_id))
        message = await self._read_with_floodwait(
            lambda: self.client.get_messages(entity, ids=message_id)
        )
        if not message:
            raise MediaFetchError(404, "Message not found")
        if not message.media:
            raise MediaFetchError(404, "Message has no media")

        info = describe_media(message.media)
        if info is None or info.kind in ("poll", "geo", "webpage", "other"):
            kind = info.kind if info else "none"
            raise MediaFetchError(422, f"Media kind '{kind}' has no downloadable file")

        size_hint = info.size
        if size_hint is None:
            size_hint = getattr(getattr(message, "file", None), "size", None)
        if isinstance(size_hint, int) and size_hint > MEDIA_MAX_BYTES:
            raise MediaFetchError(
                413, f"Media too large: {size_hint} bytes > cap {MEDIA_MAX_BYTES} bytes"
            )

        ext = ""
        if info.kind == "contact":
            ext = ".vcf"
        elif info.file_name:
            ext = os.path.splitext(info.file_name)[1]
        if not ext:
            try:
                ext = utils.get_extension(message.media) or ""
            except Exception:
                ext = ""
        if info.kind == "voice" and ext.lower() in ("", ".oga"):
            ext = ".ogg"  # Telegram voice = Ogg/Opus; .ogg is what Whisper accepts
        ext = re.sub(r"[^A-Za-z0-9.]", "", ext)[:10]

        # Download to a temp name, then atomic rename into place.
        if target is None:
            part = await self._download_part(message, MEDIA_CACHE_DIR, paths["dir"])
            os.chmod(paths["dir"], 0o700)
            final_path = Path(f"{paths['base']}{ext or '.bin'}")
        elif target.is_dir():
            part = await self._download_part(message, EXPORT_DIR, target)
            final_path = _free_path(target, _safe_file_name(info.file_name, str(message_id), ext or ".bin"))
        else:
            part = await self._download_part(message, EXPORT_DIR, target.parent)
            final_path = target if target.suffix else target.with_name(target.name + ext)
        os.replace(part, final_path)
        real_size = final_path.stat().st_size

        file_obj = getattr(message, "file", None)
        result: Dict[str, Any] = {
            "success": True,
            "path": str(final_path),
            "file_name": info.file_name or final_path.name,
            "mime_type": info.mime_type or ("text/vcard" if info.kind == "contact" else getattr(file_obj, "mime_type", None)),
            "size": real_size,
            "kind": info.kind,
            "duration": info.duration,
            "cached": False,
        }
        if target is None:
            tmp = paths["meta"].with_suffix(f".json.tmp-{_secrets.token_hex(4)}")
            tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, paths["meta"])
        return result

    async def transcribe_media(
        self, chat_id: Union[int, str], message_id: int
    ) -> Dict[str, Any]:
        """Download (cached) and transcribe voice/video-note/audio/video via Groq Whisper.

        Returns the fetch_media payload plus {transcript, transcript_cached}.
        Raises MediaFetchError on any failure (key never appears in messages).
        """
        media = await self.fetch_media(chat_id, message_id)
        if media.get("kind") not in TRANSCRIBABLE_KINDS:
            raise MediaFetchError(
                422, f"Media kind '{media.get('kind')}' cannot be transcribed"
            )

        chat_id_v, _ = validate_ids("chat_id", chat_id)
        paths = self._media_cache_paths(chat_id_v, message_id)

        async with self._key_lock(("transcript", str(chat_id_v), message_id)):
            if paths["transcript"].is_file():
                media["transcript"] = paths["transcript"].read_text(encoding="utf-8")
                media["transcript_cached"] = True
                return media

            if media["size"] > GROQ_MAX_BYTES:
                raise MediaFetchError(
                    413, f"File too large for Whisper ({media['size']} > {GROQ_MAX_BYTES} bytes)"
                )

            key = load_groq_api_key()
            if not key:
                raise MediaFetchError(
                    503,
                    "Transcription unavailable: Groq API key not configured "
                    "(set GROQ_API_KEY or GROQ_API_KEY_FILE). Download still works.",
                )

            import httpx  # already a dependency of api.py

            src = Path(media["path"])
            upload_name = src.name
            if upload_name.lower().endswith(".oga"):
                upload_name = upload_name[:-4] + ".ogg"  # Groq rejects .oga by extension
            mime = media.get("mime_type") or "application/octet-stream"
            async with self._transcribe_semaphore:
                try:
                    # Stream the open file handle (multipart is chunked by httpx).
                    with src.open("rb") as fh:
                        async with httpx.AsyncClient(timeout=120.0) as http:
                            resp = await http.post(
                                GROQ_TRANSCRIBE_URL,
                                headers={"Authorization": f"Bearer {key}"},
                                data={
                                    "model": GROQ_MODEL,
                                    "language": GROQ_LANGUAGE,
                                    "response_format": "text",
                                },
                                files={"file": (upload_name, fh, mime)},
                            )
                except Exception as e:
                    raise MediaFetchError(
                        502, "Groq request failed: " + redact_secret(str(e), key)[:200]
                    )
            if resp.status_code != 200:
                body = redact_secret(resp.text or "", key)[:200]
                raise MediaFetchError(502, f"Groq HTTP {resp.status_code}: {body}")

            transcript = (resp.text or "").strip()
            tmp = paths["transcript"].with_suffix(f".txt.tmp-{_secrets.token_hex(4)}")
            tmp.write_text(transcript, encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, paths["transcript"])
            media["transcript"] = transcript
            media["transcript_cached"] = False
            return media

    async def download_media(
        self, chat_id: Union[int, str], message_id: int, output_path: Optional[str] = None
    ) -> str:
        """Legacy contract: JSON string {"success": true, "path", ...} or {"success": false, "error"}.

        Raises only for bad input (InvalidInputError, PathRefusedError); unexpected errors go through
        log_and_format_error like before.
        """
        try:
            result = await self.fetch_media(chat_id, message_id, output_path=output_path)
            return json.dumps(result, ensure_ascii=False)
        except RequestRefusedError:
            raise
        except MediaFetchError as e:
            return json.dumps({"success": False, "error": e.message}, ensure_ascii=False)
        except Exception as e:
            return log_and_format_error("download_media", e, chat_id=chat_id, message_id=message_id)


    async def export_messages(
        self,
        chat_id: Union[int, str],
        limit: int = 500,
        out_path: Optional[str] = None,
    ) -> str:
        """Export messages to a JSON file inside EXPORT_DIR using the active client.

        Raises PathRefusedError when out_path is outside EXPORT_DIR.
        """
        chat_id, error = validate_ids("chat_id", chat_id)
        if error:
            raise InvalidInputError(error)
        target = resolve_inside(EXPORT_DIR, out_path or f"{_safe_component(chat_id)}.json", "export")

        try:
            await self._wait_for_rate_limit()
            entity = await self.client.get_entity(chat_id)

            messages = []
            count = 0
            async for msg in self.client.iter_messages(entity):
                messages.append({
                    "id": msg.id,
                    "date": msg.date.isoformat() if msg.date else None,
                    "text": msg.message or "",
                    "sender_id": msg.sender_id,
                    "has_media": bool(msg.media),
                    "reply_to": msg.reply_to.reply_to_msg_id if msg.reply_to else None,
                })
                count += 1
                if count >= limit:
                    break

            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Unpredictable name + O_EXCL: a planted file or symlink is never written through.
            tmp_path = target.with_name(f"{target.name}.tmp-{_secrets.token_hex(4)}")
            try:
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(messages, f, ensure_ascii=False, indent=2, default=json_serializer)
                os.replace(tmp_path, target)
            finally:
                tmp_path.unlink(missing_ok=True)

            return json.dumps({"status": "ok", "count": len(messages), "path": str(target)}, indent=2)
        except Exception as e:
            return log_and_format_error("export_messages", e, chat_id=chat_id)



# Global singleton instance
telegram = TelegramCore()
