"""
Telegram HTTP API - REST endpoints for Telegram functionality.

Listens on 127.0.0.1 only; every request except /health needs the API token (api_auth.py).
"""

import asyncio
import sys
from contextlib import asynccontextmanager
from typing import Annotated, Any, Optional, List, Union

import json
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from api_auth import AccessMiddleware, TokenError, load_token
from telegram_core import (
    telegram,
    MediaFetchError,
    FloodRefusedError,
    FolderError,
    HistoryError,
    RequestRefusedError,
    StartError,
    create_work_folders,
    REACTION_DEFAULT_EMOJI,
    log_and_format_error,
)

# ==================== Request/Response Models ====================

# Telegram stores message ids and dates in 32 bits. A bigger number is refused here, before Telethon packs it.
INT32_MAX = 2 ** 31 - 1
PAGE_MAX = 1_000_000
MessageId = Annotated[int, Field(ge=1, le=INT32_MAX)]
ReplyTo = Annotated[int, Field(ge=0, le=INT32_MAX)]  # 0 = not a reply
UnixTime = Annotated[int, Field(ge=0, le=INT32_MAX)]
ParseMode = Annotated[str, Field(pattern="^(?i:md|markdown|html|htm)?$")]  # empty = plain text

class SendMessageRequest(BaseModel):
    chat_id: Union[int, str]
    message: str = Field(..., min_length=1)
    reply_to: Optional[ReplyTo] = None
    parse_mode: Optional[ParseMode] = None


class SendFileRequest(BaseModel):
    chat_id: Union[int, str]
    file_path: str
    caption: Optional[str] = None
    reply_to: Optional[ReplyTo] = None
    parse_mode: Optional[ParseMode] = None


class EditMessageRequest(BaseModel):
    chat_id: Union[int, str]
    message_id: MessageId
    new_text: str = Field(..., min_length=1)


class DeleteMessageRequest(BaseModel):
    chat_id: Union[int, str]
    message_id: MessageId
    revoke: bool = True


class ReactMessageRequest(BaseModel):
    chat_id: Union[int, str]
    message_id: MessageId
    emoji: str = Field(REACTION_DEFAULT_EMOJI, min_length=1, max_length=16)


class ForwardMessageRequest(BaseModel):
    from_chat_id: Union[int, str]
    to_chat_id: Union[int, str]
    message_id: MessageId


class SearchMessagesRequest(BaseModel):
    chat_id: Union[int, str]
    query: str = Field(..., min_length=1)
    limit: int = Field(20, ge=1, le=100)
    from_user: Optional[Union[int, str]] = None


class CreateGroupRequest(BaseModel):
    title: str = Field(..., min_length=1, pattern=r"\S")
    users: List[Union[int, str]]


class CreateSupergroupRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=128)
    about: Optional[str] = Field(None, max_length=255)
    users: List[Union[int, str]] = Field(default_factory=list)


class HistoryVisibleRequest(BaseModel):
    visible: bool = True


class InviteToGroupRequest(BaseModel):
    chat_id: Union[int, str]
    user_ids: List[Union[int, str]]


class AdminRequest(BaseModel):
    chat_id: Union[int, str]
    user_id: Union[int, str]
    title: Optional[str] = None


class BanUserRequest(BaseModel):
    chat_id: Union[int, str]
    user_id: Union[int, str]
    until_date: Optional[UnixTime] = None


class SaveDraftRequest(BaseModel):
    chat_id: Union[int, str]
    message: str
    reply_to: Optional[ReplyTo] = None


class FolderUpsertRequest(BaseModel):
    title: str
    color: Optional[int] = Field(None, ge=0, le=6)
    emoticon: Optional[str] = None
    include_chat_ids: List[Union[int, str]] = Field(default_factory=list)
    mode: str = Field("replace", pattern="^(replace|add|remove)$")


class ApiResponse(BaseModel):
    success: bool
    data: Optional[str] = None
    error: Optional[str] = None


# ==================== FastAPI App ====================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events. No token – no start: Telegram is not even contacted."""
    app.state.api_token = load_token()
    create_work_folders()
    print("Starting Telegram client...")
    await telegram.start()
    print("Telegram client started. API ready.")
    yield
    print("Shutting down Telegram client...")
    await telegram.stop()


app = FastAPI(
    title="Telegram API",
    description="HTTP API for Telegram functionality",
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(AccessMiddleware)


# How failure texts of telegram_core begin. Success texts never begin with somebody's title or message.
FAILURE_PREFIXES = ("An error occurred (code: ", "Error: ")


def make_response(result: str) -> ApiResponse:
    """Create a standardized API response. Bad input never gets here: it is a RequestRefusedError."""
    if result.startswith(FAILURE_PREFIXES):
        return ApiResponse(success=False, error=result)
    return ApiResponse(success=True, data=result)


def _failure(status_code: int, error: str, **extra: Any) -> JSONResponse:
    """Failure in the ApiResponse shape with an HTTP status."""
    error = error.encode("utf-8", "replace").decode("utf-8")  # half of a surrogate pair from the request breaks JSON
    return JSONResponse(status_code=status_code, content={"success": False, "data": None, "error": error, **extra})


@app.exception_handler(RequestRefusedError)
async def refused_handler(_request: Request, exc: RequestRefusedError) -> JSONResponse:
    """Bad input (400), never-write-first and file folder refusals (403), reaction guard (400/403/404)."""
    return _failure(exc.status_code, exc.message)


@app.exception_handler(FloodRefusedError)
async def flood_handler(_request: Request, exc: FloodRefusedError) -> JSONResponse:
    """FloodWait on a write: HTTP 429, nothing was executed, repeat after retry_after seconds."""
    response = _failure(exc.status_code, exc.message, retry_after=exc.retry_after)
    response.headers["Retry-After"] = str(exc.retry_after)
    return response


@app.exception_handler(RequestValidationError)
async def invalid_request_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Wrong type, missing field or limit out of range: HTTP 400. The values are not repeated in the answer."""
    problems = [f"{'.'.join(str(part) for part in e['loc'])}: {e['msg']}" for e in exc.errors()]
    return _failure(400, "Invalid request: " + "; ".join(problems))


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """HTTP errors of the routes; `detail` is kept for callers that read the FastAPI shape."""
    return _failure(exc.status_code, str(exc.detail), detail=exc.detail)


# ==================== Health Check ====================

@app.get("/health")
async def health_check():
    """The API answers; telegram_connected and telegram_authorized tell the real state (null = unknown)."""
    return {"status": "ok", **await telegram.connection_status()}


# ==================== Chat Endpoints ====================

@app.get("/chats", response_model=ApiResponse)
async def get_chats(page: int = Query(1, ge=1, le=PAGE_MAX), page_size: int = Query(20, ge=1, le=100)):
    """Get a paginated list of chats."""
    result = await telegram.get_chats(page=page, page_size=page_size)
    return make_response(result)


@app.get("/chats/list", response_model=ApiResponse)
async def list_chats(
    limit: int = Query(50, ge=1, le=500),
    chat_type: Optional[str] = Query(None, pattern="^(user|group|channel)$"),
    archived: bool = False,
    unread_only: bool = False,
):
    """Filtered list of chats with metadata, most recently active first.

    `limit` counts chats BEFORE chat_type/unread_only are applied. is_bot and top_message_id let a
    reader skip bots and chats without new messages.
    """
    result = await telegram.list_chats(
        limit=limit, chat_type=chat_type, archived=archived, unread_only=unread_only
    )
    return make_response(result)


@app.get("/folders", response_model=ApiResponse)
async def list_folders(include_chats: bool = Query(True)):
    """List Telegram folders (dialog filters) with optional chats inside each."""
    result = await telegram.list_folders(include_chats=include_chats)
    return make_response(result)


@app.post("/folders/upsert", response_model=ApiResponse)
async def upsert_folder(request: FolderUpsertRequest):
    """Create/update ONE folder by exact title and set its chats (mode replace|add|remove).

    Other folders are never touched; there is no delete. color/emoticon change only when sent
    (color null clears it). Errors: 400 bad input, 422 >200 chats / unresolved ids / empty result,
    409 shared chatlist or no free id, 429 FloodWait, 502 upstream.
    """
    sent = request.model_fields_set if hasattr(request, "model_fields_set") else request.__fields_set__
    try:
        result = await telegram.upsert_folder(
            title=request.title,
            include_chat_ids=request.include_chat_ids,
            mode=request.mode,
            color=request.color,
            set_color="color" in sent,
            emoticon=request.emoticon,
            set_emoticon="emoticon" in sent,
        )
    except FolderError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return ApiResponse(success=True, data=json.dumps(result, ensure_ascii=False))


@app.get("/chats/{chat_id}", response_model=ApiResponse)
async def get_chat(chat_id: str):
    """Get detailed information about a specific chat."""
    result = await telegram.get_chat(chat_id)
    return make_response(result)


@app.get("/chats/{chat_id}/read_status", response_model=ApiResponse)
async def get_read_status(chat_id: str):
    """Read-receipt status for a chat.

    Returns read_outbox_max_id (peer прочитал наши исходящие <= этому id),
    read_inbox_max_id, top_message_id, unread_count.
    """
    result = await telegram.get_read_status(chat_id)
    return make_response(result)


# ==================== Message Endpoints ====================

@app.get("/chats/{chat_id}/messages", response_model=ApiResponse)
async def get_messages(
    chat_id: str,
    page: int = Query(1, ge=1, le=PAGE_MAX),
    page_size: int = Query(20, ge=1, le=100),
    format: str = Query("text", pattern="^(text|json)$"),
    before_id: Optional[int] = Query(None, ge=1, le=INT32_MAX, description="format=json: only messages with a smaller id"),
    min_id: int = Query(0, ge=0, le=INT32_MAX, description="format=json: only messages with a larger id"),
    limit: Optional[int] = Query(None, ge=1, description="format=json: records per page, up to 100"),
):
    """Messages of a chat, newest first: text lines by page number, or format=json for archivers.

    format=json answers without the ApiResponse wrapper:
      {schema_version, chat_id, messages: [{id, date, kind, out, sender_id, text, has_media, media_kind}], next_before_id}.
    Pass next_before_id as before_id to go on; an empty page is the end. Errors: {"error": "chat_not_found"} (404),
    {"error": "flood_wait", "retry_after": seconds} (429 + Retry-After), bad_chat_id (400), upstream_error (502).
    """
    if format == "json":
        if page != 1:
            raise HTTPException(status_code=400, detail="format=json has no pages: use before_id")
        if limit is not None and limit > 100:
            raise HTTPException(status_code=400, detail="limit must be 1..100")
        try:
            return JSONResponse(await telegram.get_history(
                chat_id, before_id=before_id, min_id=min_id, limit=page_size if limit is None else limit))
        except HistoryError as e:
            body = {"success": False, "error": e.code}
            if e.retry_after is None:
                return JSONResponse(body, status_code=e.status_code)
            return JSONResponse({**body, "retry_after": e.retry_after}, status_code=e.status_code,
                                headers={"Retry-After": str(e.retry_after)})
    if before_id is not None or min_id:
        raise HTTPException(status_code=400, detail="before_id and min_id work only with format=json")
    result = await telegram.get_messages(chat_id, page=page, page_size=page_size)
    return make_response(result)


@app.get("/chats/{chat_id}/messages/{message_id}", response_model=ApiResponse)
async def get_message(
    chat_id: str,
    message_id: MessageId,
):
    """Get a single message by ID from a chat."""
    result = await telegram.get_message(chat_id, message_id)
    return make_response(result)


@app.post("/messages/send", response_model=ApiResponse)
async def send_message(request: SendMessageRequest):
    """Send a message to a chat.

    HTTP 403: a person who never wrote first. HTTP 429 + retry_after: FloodWait, nothing was sent.
    """
    result = await telegram.send_message(
        chat_id=request.chat_id,
        message=request.message,
        reply_to=request.reply_to,
        parse_mode=request.parse_mode,
    )
    return make_response(result)


@app.post("/messages/send-file", response_model=ApiResponse)
async def send_file(request: SendFileRequest):
    """Send a file/photo from the outbox folder (path relative to it, or absolute inside it)."""
    result = await telegram.send_file(
        chat_id=request.chat_id,
        file_path=request.file_path,
        caption=request.caption,
        reply_to=request.reply_to,
        parse_mode=request.parse_mode,
    )
    return make_response(result)


@app.put("/messages/edit", response_model=ApiResponse)
async def edit_message(request: EditMessageRequest):
    """Edit an existing message. 403 for a private chat where the person never wrote first."""
    result = await telegram.edit_message(
        chat_id=request.chat_id,
        message_id=request.message_id,
        new_text=request.new_text,
    )
    return make_response(result)


@app.delete("/messages/delete", response_model=ApiResponse)
async def delete_message(request: DeleteMessageRequest):
    """Delete a message."""
    result = await telegram.delete_message(
        chat_id=request.chat_id,
        message_id=request.message_id,
        revoke=request.revoke,
    )
    return make_response(result)


@app.post("/messages/react", response_model=ApiResponse)
async def react_message(request: ReactMessageRequest):
    """React to an INCOMING message in an existing private user dialog (default 🔥).

    Refusals (legacy shape): 400 bad chat_id, 404 no dialog / no such message,
    403 not a private user dialog or our own message. Telegram errors: HTTP 200 success=false.
    """
    result = await telegram.send_reaction(
        chat_id=request.chat_id,
        message_id=request.message_id,
        emoji=request.emoji,
    )
    return make_response(result)


@app.post("/messages/forward", response_model=ApiResponse)
async def forward_message(request: ForwardMessageRequest):
    """Forward a message from one chat to another."""
    result = await telegram.forward_message(
        from_chat_id=request.from_chat_id,
        to_chat_id=request.to_chat_id,
        message_id=request.message_id,
    )
    return make_response(result)


@app.post("/messages/search", response_model=ApiResponse)
async def search_messages(request: SearchMessagesRequest):
    """Search for messages in a chat."""
    result = await telegram.search_messages(
        chat_id=request.chat_id,
        query=request.query,
        limit=request.limit,
        from_user=request.from_user,
    )
    return make_response(result)


@app.get("/chats/{chat_id}/messages/{message_id}/media", response_model=ApiResponse)
async def download_media(
    chat_id: str,
    message_id: MessageId,
    output_path: Optional[str] = Query(None, description="Explicit save path inside the export folder (trailing '/' = save inside dir). Default: media-cache/<chat>/<msg>.<ext> inside the skill dir (chmod 600)"),
    transcribe: bool = Query(False, description="Also transcribe voice/video-note/audio/video via Groq Whisper (cached). Implies v=2"),
    v: int = Query(1, ge=1, le=2, description="1 = legacy contract (HTTP 200, errors as {success:false,error} in data; bad input is still 400/403); 2 = HTTP status codes"),
):
    """Download media from a message.

    Bad chat_id is HTTP 400 and output_path outside the export folder is HTTP 403 in every version.
    v=1 (default, legacy): otherwise HTTP 200; data = JSON string
      {success: true, path, file_name, mime_type, size, kind, duration, cached} or {success: false, error}.
    v=2 / transcribe=1: same success payload (+ transcript, transcript_cached), errors as HTTP codes:
      404 no message/media, 413 over size cap, 422 not downloadable/transcribable,
      429 Telegram FloodWait, 503 transcription key missing, 502 upstream failure, 504 timeout.
    """
    if not transcribe and v == 1:
        return make_response(await telegram.download_media(chat_id, message_id, output_path=output_path))
    if transcribe and output_path:
        raise HTTPException(status_code=400, detail="output_path is not supported with transcribe=1")
    try:
        if transcribe:
            result = await telegram.transcribe_media(chat_id, message_id)
        else:
            result = await telegram.fetch_media(chat_id, message_id, output_path=output_path)
    except RequestRefusedError:
        raise
    except MediaFetchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except Exception as e:
        raise HTTPException(status_code=502, detail=log_and_format_error("download_media", e, chat_id=chat_id, message_id=message_id))
    return ApiResponse(success=True, data=json.dumps(result, ensure_ascii=False))


@app.get("/chats/{chat_id}/messages/{message_id}/media/file")
async def download_media_file(chat_id: str, message_id: MessageId):
    """Stream the (cached) media file bytes – for agents not on the chip host. HTTP codes as v=2."""
    try:
        result = await telegram.fetch_media(chat_id, message_id)
    except RequestRefusedError:
        raise
    except MediaFetchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except Exception as e:
        raise HTTPException(status_code=502, detail=log_and_format_error("download_media_file", e, chat_id=chat_id, message_id=message_id))
    return FileResponse(
        result["path"],
        media_type=result.get("mime_type") or "application/octet-stream",
        filename=result.get("file_name") or None,
    )


# ==================== Contact Endpoints ====================

@app.get("/contacts", response_model=ApiResponse)
async def list_contacts():
    """Get all contacts."""
    result = await telegram.list_contacts()
    return make_response(result)


@app.get("/contacts/search", response_model=ApiResponse)
async def search_contacts(query: str, limit: int = Query(10, ge=1, le=100)):
    """Search contacts by name or username."""
    result = await telegram.search_contacts(query=query, limit=limit)
    return make_response(result)


@app.delete("/contacts/{user_id}", response_model=ApiResponse)
async def delete_contact(user_id: str):
    """Delete a contact."""
    result = await telegram.delete_contact(user_id)
    return make_response(result)


# ==================== User Endpoints ====================

@app.get("/me", response_model=ApiResponse)
async def get_me():
    """Get information about the current user."""
    result = await telegram.get_me()
    return make_response(result)


@app.get("/users/{user_id}/status", response_model=ApiResponse)
async def get_user_status(user_id: str):
    """Get the online status of a user."""
    result = await telegram.get_user_status(user_id)
    return make_response(result)


@app.get("/resolve/{username}", response_model=ApiResponse)
async def resolve_username(username: str):
    """Resolve a username to get entity information."""
    result = await telegram.resolve_username(username)
    return make_response(result)


# ==================== Group Endpoints ====================

@app.post("/groups", response_model=ApiResponse)
async def create_group(request: CreateGroupRequest):
    """Create a new group chat. 403 (not created) if a person never wrote to us first."""
    result = await telegram.create_group(title=request.title, users=request.users)
    return make_response(result)


@app.post("/supergroups", response_model=ApiResponse)
async def create_supergroup(request: CreateSupergroupRequest):
    """Create a supergroup (megagroup), invite users, make history visible to new members.

    data = JSON: created, chat_id (marked -100…), title, invites[{user, status, error?}], history.
    One create attempt only: do NOT retry when success=true, even if some invites failed.
    """
    result = await telegram.create_supergroup(
        title=request.title, about=request.about, users=request.users
    )
    return make_response(result)


@app.post("/chats/{chat_id}/history-visible", response_model=ApiResponse)
async def set_history_visible(chat_id: str, request: Optional[HistoryVisibleRequest] = None):
    """Show (visible=true, default) or hide chat history for new members. Supergroups/channels only."""
    visible = request.visible if request is not None else True
    result = await telegram.set_history_visible(chat_id, visible=visible)
    return make_response(result)


@app.post("/groups/invite", response_model=ApiResponse)
async def invite_to_group(request: InviteToGroupRequest):
    """Invite users to a group or channel. 403 (nobody invited) if a person never wrote to us first."""
    result = await telegram.invite_to_group(chat_id=request.chat_id, user_ids=request.user_ids)
    return make_response(result)


@app.post("/chats/{chat_id}/leave", response_model=ApiResponse)
async def leave_chat(chat_id: str):
    """Leave a group or channel."""
    result = await telegram.leave_chat(chat_id)
    return make_response(result)


@app.get("/chats/{chat_id}/participants", response_model=ApiResponse)
async def get_participants(
    chat_id: str,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=10000),
):
    """Get participants of a group or channel."""
    result = await telegram.get_participants(chat_id, limit=limit, offset=offset)
    return make_response(result)


# ==================== Admin Endpoints ====================

@app.get("/chats/{chat_id}/admins", response_model=ApiResponse)
async def get_admins(chat_id: str):
    """Get administrators of a chat."""
    result = await telegram.get_admins(chat_id)
    return make_response(result)


@app.post("/admin/promote", response_model=ApiResponse)
async def promote_admin(request: AdminRequest):
    """Promote a user to admin. 403 for a person outside the chat who never wrote to us first."""
    result = await telegram.promote_admin(
        chat_id=request.chat_id,
        user_id=request.user_id,
        title=request.title,
    )
    return make_response(result)


@app.post("/admin/ban", response_model=ApiResponse)
async def ban_user(request: BanUserRequest):
    """Ban a user from a chat."""
    result = await telegram.ban_user(
        chat_id=request.chat_id,
        user_id=request.user_id,
        until_date=request.until_date,
    )
    return make_response(result)


@app.post("/admin/unban", response_model=ApiResponse)
async def unban_user(request: AdminRequest):
    """Unban a user from a chat."""
    result = await telegram.unban_user(chat_id=request.chat_id, user_id=request.user_id)
    return make_response(result)


# ==================== Channel Endpoints ====================

@app.get("/chats/{chat_id}/invite-link", response_model=ApiResponse)
async def get_invite_link(chat_id: str):
    """Get the invite link for a chat."""
    result = await telegram.get_invite_link(chat_id)
    return make_response(result)


# ==================== Notification Endpoints ====================

@app.post("/chats/{chat_id}/mute", response_model=ApiResponse)
async def mute_chat(chat_id: str, mute_until: Optional[UnixTime] = None):
    """Mute notifications for a chat until a Unix time in the future; without it, forever."""
    result = await telegram.mute_chat(chat_id, mute_until=mute_until)
    return make_response(result)


@app.post("/chats/{chat_id}/unmute", response_model=ApiResponse)
async def unmute_chat(chat_id: str):
    """Unmute notifications for a chat."""
    result = await telegram.unmute_chat(chat_id)
    return make_response(result)


# ==================== Archive Endpoints ====================

@app.post("/chats/{chat_id}/archive", response_model=ApiResponse)
async def archive_chat(chat_id: str):
    """Archive a chat."""
    result = await telegram.archive_chat(chat_id)
    return make_response(result)


@app.post("/chats/{chat_id}/unarchive", response_model=ApiResponse)
async def unarchive_chat(chat_id: str):
    """Unarchive a chat."""
    result = await telegram.unarchive_chat(chat_id)
    return make_response(result)


# ==================== Draft Endpoints ====================

@app.post("/drafts/save", response_model=ApiResponse)
async def save_draft(request: SaveDraftRequest):
    """Save a draft message to a chat."""
    result = await telegram.save_draft(
        chat_id=request.chat_id,
        message=request.message,
        reply_to=request.reply_to,
    )
    return make_response(result)


@app.delete("/drafts/{chat_id}", response_model=ApiResponse)
async def clear_draft(chat_id: str):
    """Clear a draft from a chat."""
    result = await telegram.clear_draft(chat_id)
    return make_response(result)


# ==================== Poll Endpoints ====================

@app.get("/poll/new-dms", response_model=ApiResponse)
async def poll_new_dms(
    since_ts: float = Query(..., ge=0, le=INT32_MAX, description="Unix timestamp in seconds — return messages newer than this"),
    limit_per_chat: int = Query(10, ge=1, le=50),
):
    """Return new private DMs since since_ts. Uses chip session — no new Telethon instance.

    A chat with read_failed=true was not read: ask again with the same since_ts.
    """
    result = await telegram.poll_new_dms(since_ts=since_ts, limit_per_chat=limit_per_chat)
    return make_response(result)


# ==================== TGDL Export ====================

@app.post("/tgdl/export", response_model=ApiResponse)
async def tgdl_export(chat_id: str, limit: int = Query(500, ge=1, le=5000), out_path: Optional[str] = None):
    """Export the newest messages of a chat to a JSON file inside the export folder. Whole chat: format=json."""
    result = await telegram.export_messages(chat_id, limit=limit, out_path=out_path)
    return make_response(result)

# ==================== Main ====================

async def serve() -> bool:
    """Connect to Telegram, then serve until stopped. Returns False if the port could not be opened."""
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=8080,
        # Cuts requests that are still running: a stopped chip sends nothing.
        timeout_graceful_shutdown=5,
        access_log=False,  # request lines contain search queries and names
    ))
    try:
        await telegram.start()  # before the server, so that a StartError is not buried in a traceback
        await server.serve()
    finally:
        await telegram.stop()
    return bool(server.started)


if __name__ == "__main__":
    try:
        load_token()
        if not asyncio.run(serve()):
            sys.exit(3)
    except (TokenError, StartError) as e:
        sys.exit(f"Chip не запущен.\n{e}")
    except KeyboardInterrupt:
        pass
