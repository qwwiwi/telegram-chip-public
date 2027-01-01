# telegram-chip

> **Если диалога нет – не пишем. Первым пишет только человек.**
> Hard rule (ban risk): the owner's account NEVER writes first. `POST /messages/send`,
> `/messages/send-file` and `/messages/forward` to a private chat are refused with HTTP 403
> `{"success": false, "data": null, "error": "no dialog: contact never wrote first – sending is forbidden (ban risk)"}`
> unless that user has at least one incoming message in the chat. Groups/channels and Saved Messages are unaffected.
> `PUT /messages/edit` follows the same rule; service notices («X joined Telegram», calls) are not messages of the person.
> The same rule covers invitations: `POST /groups`, `/groups/invite` and `/admin/promote` answer HTTP 403 and invite nobody
> if a person in the list never wrote first; `POST /supergroups` creates the chat and marks that person `refused`. Bots may be added.
> Do not work around it (other clients, drafts-as-send, invite links sent through somebody else).

Single-client Telegram integration built on Telethon.

## What it provides

- HTTP API (FastAPI, default `:8080`)
- Chat export (`tgdl`-style JSON)

## Architecture

One Telethon client is the source of truth. All operations should go through that single process.

## Configuration

Use `.env` in this folder.

Required:

```env
TELEGRAM_API_ID=...
TELEGRAM_API_HASH=...
TELEGRAM_SESSION_STRING=...
```

Optional:

```env
TELEGRAM_SESSION_NAME=telegram_session
GROQ_API_KEY=...            # only for ?transcribe=1
CHIP_MEDIA_CACHE_DIR=...    # default: <skill>/media-cache
CHIP_API_TOKEN_FILE=...     # default: ~/.config/telegram-chip/api-token (set it for the clients too)
# Relative folders start from the chip folder, ~ is expanded.
CHIP_OUTBOX_DIR=...         # default: <skill>/outbox – the only folder files are sent from
CHIP_EXPORT_DIR=...         # default: <skill>/exports – the only folder exports and output_path may write to
TELEGRAM_CORE_LOCK_PATH=... # default: ~/.config/telegram-chip/telegram-core.lock
```

## Recommended authorization flow (important)

1. Obtain `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` at `https://my.telegram.org/apps`.
   - Open the site without a VPN (mobile internet or a fresh private/incognito session). From Russia use a connection from abroad or a static residential proxy: a datacenter VPN/proxy usually fails. Step by step: README.md.
2. Put API credentials into `.env`.
3. Run:

```bash
./generate-session.sh
```

4. Complete prompts:
   - phone number (`+...`),
   - login code from Telegram,
   - 2FA password (if enabled).
5. Verify session string:

```bash
grep -c '^TELEGRAM_SESSION_STRING=.' .env   # 1 = saved; does not print the secret
```

## Security rules

- Treat `TELEGRAM_SESSION_STRING` like a password.
- Never send it in chats/issues/logs.
- If leaked, revoke/regenerate immediately.
- Do not run multiple Telethon processes with the same session string.
- Keep Telethon isolated to the `.venv` of this folder and access Telegram from other code only via HTTP API.

- `chmod 600 .env` (`generate-session.sh` does it). Autostart, stop and session removal: [README.md](README.md#автозапуск).
- The server listens on `127.0.0.1` only. From another machine use `ssh -L` ([README.md](README.md#доступ-с-другого-компьютера)).

## API token

Every endpoint except `GET /health` needs `Authorization: Bearer <token>`; without it the answer is HTTP 401.

```bash
.venv/bin/python create_token.py           # creates ~/.config/telegram-chip/api-token (mode 600), never prints it
.venv/bin/python create_token.py --force   # replaces it; restart the API afterwards
```

`./generate-session.sh` creates the token too. The API refuses to start when the file is missing, shorter than 32 characters or readable by other users. `telegram_client.py` reads the same file; code on another machine needs its own copy of the file (mode 600).

The API also checks the `Host` header: only `127.0.0.1`, `localhost` and `[::1]` (any port) are accepted, otherwise HTTP 400. This blocks web pages that try to reach the local API from your browser.

## Run API

```bash
.venv/bin/python api.py
```

Health check (the only call without a token):

```bash
curl http://127.0.0.1:8080/health
# {"status": "ok", "telegram_connected": true, "telegram_authorized": true}
```

`telegram_connected` – the connection to Telegram is up now. `telegram_authorized` – Telegram accepts the session: `false` = it was revoked, create a new one; `null` = unknown (no connection or no answer). Telegram is asked at most once a minute.

Without a usable session the API exits with a message and never asks for a phone or a code. Errors go to `telegram_core.log` in the chip folder (mode 600), without search queries, titles, phone numbers and the texts of exceptions; HTTP requests are not logged.

All other calls in this file use the `auth` function below. It passes the token through stdin: in the arguments of `curl` other users of the computer would see it with `ps`.

```bash
auth() { printf 'Authorization: Bearer %s\n' "$(cat ~/.config/telegram-chip/api-token)"; }
auth | curl -H @- http://127.0.0.1:8080/me
```

## Errors

Shape: `{"success": false, "data": null, "error": "…"}`.

- HTTP 400 – bad input on any route (wrong `chat_id`, missing field, limit out of range). Telegram was not contacted.
- HTTP 403 – refused by a rule of the chip (never write first, file folders).
- HTTP 429 with `retry_after` (also the `Retry-After` header) – FloodWait on a call that changes something. It was not executed; the chip never waits inside such a request. See [RATE_LIMIT_PROTECTION.md](RATE_LIMIT_PROTECTION.md).
- HTTP 200 with `success: false` – Telegram refused or failed. The log has the error type and the place in the code. On a send: «nothing was sent» = refused; «outcome unknown» = it may have been delivered, read the chat before repeating.
- The chip makes every call that changes something once and does not repeat it after a Telegram internal error. One exception is outside the chip: if the connection drops before the answer, Telethon resends the request after it reconnects. Check the result (`/chats/list` after creating a group, the chat after a send) before repeating anything.
- Numbers: message ids and Unix times (seconds) must fit in 32 bits; `mute_until` of `POST /chats/{id}/mute` is a query parameter and must be in the future; `parse_mode` is `md`, `markdown`, `html` or `htm`.

## Main endpoints

- `GET /health`
- `GET /chats/list?limit=50&chat_type=user|group|channel&unread_only=false` — chat metadata. Most recently active first. Each item includes `is_bot`, `is_self` (Saved Messages), `last_message_date`, `unread_count`, `is_pinned`, `read_outbox_max_id`, `read_inbox_max_id`, `top_message_id`.
- `GET /chats/{chat_id}/read_status` — read receipts for one chat: `{read_outbox_max_id, read_inbox_max_id, top_message_id, unread_count}`. Lighter than `/chats/list` (single peer via `GetPeerDialogsRequest`).
- `GET /chats/{chat_id}/messages?page=1&page_size=20` — text lines `ID: n | sender | Date: … | Message: <text>`; media messages get a marker (see «Media»)
- `GET /chats/{chat_id}/messages?format=json&before_id=&min_id=&limit=` — typed records for archivers (see «JSON history»)
- `GET /chats/{chat_id}/messages/{message_id}` — single message; fields `out` (sent by our account) and `sender_id`; media fields `media_kind`, `media_marker`, `file_name`, `mime_type`, `size`, `duration` (null when not applicable); if `media_type=MessageMediaPoll`, response includes `poll{ question, answers, results, total_voters, multiple_choice, public_voters, closed }`
- `GET /chats/{chat_id}/messages/{message_id}/media` — download media (see «Media» below)
- `GET /chats/{chat_id}/messages/{message_id}/media?transcribe=1` — download + transcribe voice/video-note/audio/video
- `GET /chats/{chat_id}/messages/{message_id}/media/file` — raw bytes of the (cached) media file
- `GET /poll/new-dms?since_ts=<unix time>&limit_per_chat=10` — new private messages in the 200 most recent dialogs: `[{chat_id, name, username, messages: [{msg_id, sender_name, date, text, media_kind, out}]}]`; voice, photos and files come with a marker in `text` (see «Media»). A chat that could not be read comes with `messages: []`, `read_failed: true` and `error`: ask again with the same `since_ts`
- `POST /messages/react` `{chat_id, message_id, emoji?}` — reaction (default 🔥) on an INCOMING message in a private user dialog only; refused with 400/403/404 otherwise (`reaction refused: …`)
- `POST /messages/search` `{chat_id, query, limit?, from_user?}` — search in one chat, `limit` 1-100 (default 20)
- `POST /messages/send` — refused with 403 if the private contact never wrote first (see the rule at the top)
- `GET /folders`, `POST /folders/upsert` — chat folders (see «Chat folders»)
- `POST /supergroups` `{title, about?, users?}` — supergroup: megagroup + invites + history visible to new members; returns JSON with marked `chat_id` and per-user invite results (see SKILL.md «Supergroups»)
- `POST /chats/{chat_id}/history-visible` `{visible: true}` — history for new members (supergroups/channels only)
- `POST /groups` (basic group), `POST /groups/invite`, `POST /admin/promote`, `GET /chats/{chat_id}/invite-link`
- `PUT /messages/edit` `{chat_id, message_id, new_text}`
- `DELETE /messages/delete` `{chat_id, message_id, revoke?}` – `revoke: true` (default) deletes it for everybody
- `POST /messages/send-file` `{chat_id, file_path, caption?}` – sends a file from the outbox folder only (see «File folders»)
- `POST /tgdl/export?chat_id=<id>&limit=500&out_path=<name.json>` – the newest messages (`limit` 1-5000) as a JSON file inside the export folder only

## File folders

The API can read and write only two folders, so a wrong or malicious request cannot send `.env` away or overwrite your files:

- **outbox** (`outbox/`, `CHIP_OUTBOX_DIR`): `POST /messages/send-file` sends files only from here. Copy the file there first, then pass its name: `{"chat_id": 123456789, "file_path": "offer.pdf"}`.
- **exports** (`exports/`, `CHIP_EXPORT_DIR`): `out_path` of `/tgdl/export` and `output_path` of `/media` must point inside it. Relative paths start from this folder.

Symlinks are resolved before the check, `..` is refused. Refusal: HTTP 403, `path refused: …`. A folder that contains the chip itself is refused too.

## JSON history

For programs that copy a chat. `format=json` answers without the `success/data/error` wrapper:

```bash
auth | curl -H @- 'http://127.0.0.1:8080/chats/123456789/messages?format=json&limit=100&min_id=0'
# {"schema_version": 1, "chat_id": 123456789,
#  "messages": [{"id": 812, "date": "2026-01-01T10:00:00+00:00", "kind": "message", "out": false,
#                "sender_id": 123456789, "text": "…", "has_media": false, "media_kind": null}],
#  "next_before_id": 812}
```

- Records have `min_id < id < before_id`, newest first. `limit` is 1-100, default 20 (`page_size` works too; `page` does not).
- Next page: pass `next_before_id` as `before_id`. The end is an empty page with `next_before_id: null`; a short page is not the end. New and deleted messages do not shift the pages. To fetch only new messages later, pass the largest id you have as `min_id`.
- `out: true` – written by the owner of the account; otherwise `sender_id` is the author. `kind` is `message` or `service` (calls, pins, joins). `media_kind`: `photo`, `voice`, `video_note`, `video`, `gif`, `audio`, `sticker`, `document`, `poll`, `geo`, `contact`, `webpage` (only a link preview), `other`.
- Errors (all with `"success": false`): HTTP 404 `{"error": "chat_not_found"}` – no such dialog; HTTP 429 `{"error": "flood_wait", "retry_after": N}` (also the `Retry-After` header) – stop all requests for N seconds; HTTP 400 `bad_chat_id`; HTTP 502 `upstream_error`. An error is never shown as an empty page. If the chip restarted, the first unknown chat makes it load the dialog list, so that answer can take several seconds.
- To find chats worth reading: `/chats/list?chat_type=user&limit=500`, skip `is_bot` and `is_self`, skip chats whose `top_message_id` you have already seen. `limit` is applied before `chat_type`, so a small limit may return few people. Archived chats need a second call with `archived=true`.

## Chat folders (chat tags)

- `GET /folders?include_chats=true` — list folders: `id, title, type (filter|chatlist|default), color, emoticon, pinned_count, include_count, exclude_count, pinned_peer_ids, include_peer_ids` (+ `chats` when `include_chats=true`; use `include_chats=false` for a cheap call).
- `POST /folders/upsert` — body `{"title": "Горячие", "color": 0-6|null, "emoticon": "🔥", "include_chat_ids": [123, "-100..."], "mode": "replace"|"add"|"remove"}`.
  Finds the folder by EXACT title (creates it with the lowest free id 2..255 if absent) and sets its chats. Only that folder is touched – other folders are never modified; there is no delete endpoint.
  `color`/`emoticon` change only when sent (`color: null` clears). Response `data`: `{action: created|updated|unchanged, id, title, mode, color, emoticon, pinned_count, include_count, added, removed, include_peer_ids}`.
  Errors: 400 bad input / title >12 chars; 422 >200 chats (premium limit) / unresolvable chat ids (nothing written) / result would be empty; 409 title is a shared chat list or no free id; 429 FloodWait; 502 upstream.
  All Telegram calls go through the shared rate limiter. Unknown ids trigger one `get_dialogs` cache warm-up per request.

## Media (files, photos, voice, video notes)

**Empty `Message:` text does not mean an empty message — check for media.** Since 2026-10-16 the messages list prefixes media messages with a marker, followed by the caption if any:

```
ID: 812 | Ivan | Date: ... | Message: [файл: dogovor.pdf, 1.2 MB] посмотри до вечера
ID: 813 | Ivan | Date: ... | Message: [голосовое 0:10]
```

Markers: `[фото]`, `[файл: name, size]`, `[голосовое m:ss]`, `[кружок m:ss]`, `[видео m:ss]`, `[аудио: title, m:ss]`, `[GIF]`, `[стикер]`, `[опрос: question]`, `[геолокация]`, `[контакт: name]`, `[вложение: Type]`. Link previews get no marker.

Download:

```bash
auth | curl -H @- 'http://127.0.0.1:8080/chats/123456789/messages/813/media?v=2'
# data: {"success": true, "path": "/home/user/telegram-chip-public/media-cache/123456789/813.ogg",
#        "file_name": "813.ogg", "mime_type": "audio/ogg", "size": 40213,
#        "kind": "voice", "duration": 10, "cached": false}
```

- Files land in `media-cache/<chat>/<msg>.<ext>` inside the skill dir on the chip host (dir 700, files 600). Repeat calls are served from cache with no Telegram request (`cached: true`).
- If the chip runs on another host and you reach it through an SSH tunnel on `127.0.0.1:8080`, `path` is a path on that host — fetch the bytes with `/media/file`:
  `auth | curl -H @- -o doc.pdf http://127.0.0.1:8080/chats/123456789/messages/812/media/file`
- **Two error contracts.** Bad `chat_id` is HTTP 400 and a path outside the export folder is HTTP 403 in both. Default `v=1` (legacy): otherwise HTTP 200, failure = `data` `{"success": false, "error": "..."}` (e.g. `"Message has no media"`), unexpected Telegram errors = `success: false` in the envelope. Opt in with `?v=2` (implied by `transcribe=1` and by `/media/file`) to get HTTP codes: 404 no message/media, 413 over `CHIP_MEDIA_MAX_BYTES` (default 50 MB), 422 poll/geo/link-preview without file, 429 Telegram FloodWait, 502 upstream error, 504 timeout.
- Downloadable: photos, documents, voice, video, video notes, audio, stickers, GIFs, contacts (`.vcf`), and the document/photo inside a link preview.
- `output_path=` must stay inside the export folder (see «File folders»; parent dir created; a trailing `/` or an existing directory means «save inside it»). The sender's file name is treated as hostile: the chip keeps its last component, letters, digits, `. _ -` and spaces, adds `-2` instead of overwriting, and checks where the file landed. Not cached.
- Rate limits: every Telegram read goes through the global rate limit + FloodWait retry (`RATE_LIMIT_PROTECTION.md`); at most 2 concurrent downloads, and a FloodWait backoff releases its slot while sleeping. The global limiter serializes permits (concurrent callers are spaced 0.2 s apart). Telethon itself auto-sleeps FloodWaits ≤ 60 s (`flood_sleep_threshold`) inside a download, so one slot may be held up to ~60 s; other downloads just queue, they do not fail. Concurrent requests for the same attachment are serialized by a per-message lock (one Telegram download, the rest hit the cache); files are written to a temp name and atomically renamed.

Transcription (`?transcribe=1`): Groq Whisper (`whisper-large-v3-turbo`, language `ru`; override via `CHIP_TRANSCRIBE_MODEL` / `CHIP_TRANSCRIBE_LANGUAGE`). Adds `transcript` and `transcript_cached` to the payload; cached in `media-cache/<chat>/<msg>.transcript.txt`. Limit 25 MB (413). At most 2 concurrent Groq requests; the file is streamed, not loaded into memory. Key lookup at call time: env `GROQ_API_KEY` → file from env `GROQ_API_KEY_FILE` → `~/.config/telegram-chip/groq-api-key`. Under systemd with `ProtectHome=true` home dirs are invisible, so put the key into the skill's `.env` or point `GROQ_API_KEY_FILE` at a readable file. No key → HTTP 503 (download still works). Groq errors → 502 with the key redacted.

Tests (offline, fake client + fake Groq, no network): `.venv/bin/python -m unittest test_media_info test_media_fetch -v`

## Read receipts

To check whether a peer has read a message you sent:

```
sent_message_id <= read_outbox_max_id  ⇒  peer прочитал
```

`read_outbox_max_id` is the id of the latest **outgoing** message the peer has acknowledged as read. `read_inbox_max_id` is the symmetric value for **incoming** messages you've read. `top_message_id` is the id of the latest message in the chat — handy for "has peer read everything I sent" comparisons (`read_outbox_max_id == top_message_id` ⇒ all read).

Example:

```bash
auth | curl -H @- http://127.0.0.1:8080/chats/123456789/read_status
# {"chat_id": 123456789, "read_outbox_max_id": 65367, "read_inbox_max_id": 65279, "top_message_id": 65367, "unread_count": 0}
```

## Reading polls (important caveat)

For **anonymous multi-choice polls** (`public_voters: false` AND `multiple_choice: true`) Telegram returns per-option vote counts ONLY to accounts that have already voted in that poll. The session user account behind this skill must vote first — otherwise `results[]` is empty and only `total_voters` is visible.

There is no `vote` endpoint in this API by design (one session = one user account; programmatic votes pollute the data). Correct flow:

1. The session-owner human votes in the poll manually from Telegram (mobile/desktop client).
2. Then call `GET /chats/{chat_id}/messages/{message_id}` — `poll.results` will contain `voters` per option.

For single-choice or non-anonymous polls (`public_voters: true`) results are visible without voting.

## Troubleshooting quick hits

- `AuthKeyDuplicatedError` → stop all parallel clients, generate new session string.
- API not starting → check `.env`, port 8080 conflict, another running copy.
- Auth problems on my.telegram.org → retry via mobile internet or private/incognito session.

## Tests

Offline, no Telegram and no keys: `.venv/bin/python -m unittest`. `requirements.txt` pins the exact Telethon version the suite was run with; run the suite before changing it.

## License

Apache License 2.0, see `LICENSE-APACHE-2.0`. `session_string_generator.py` and `pyproject.toml` are derived from [chigwell/telegram-mcp](https://github.com/chigwell/telegram-mcp), details in `NOTICE`.
