---
name: telegram-chip
description: Unified Telegram core (HTTP API + chat export) with single-session Telethon architecture. Use when setting up Telegram automation, reading/sending Telegram messages via local API, exporting chat history, or troubleshooting Telethon auth/session conflicts.
---

# telegram-chip

> **Если диалога нет – не пишем. Первым пишет только человек.**
> Hard rule (ban risk): the owner's account NEVER writes first. `POST /messages/send`,
> `/messages/send-file` and `/messages/forward` to a private chat are refused with HTTP 403
> `{"success": false, "data": null, "error": "no dialog: contact never wrote first – sending is forbidden (ban risk)"}`
> unless that user has at least one incoming message in the chat. Groups/channels and Saved Messages are unaffected.
> `PUT /messages/edit` follows the same rule. Service notices («X joined Telegram», calls) are not messages of the person.
> A bot that never wrote is refused too: ask the owner to press Start in Telegram, after the bot answers you can write to it.
> The same rule covers invitations: `POST /groups`, `/groups/invite` and `/admin/promote` answer HTTP 403 and invite nobody
> if a person in the list never wrote first; `POST /supergroups` creates the chat and marks that person `refused`. Bots may be added.
> Do not work around it (other clients, drafts-as-send, invite links sent through somebody else).

Unified Telegram core with a single Telethon client.

## Correct authorization procedure (important)

Use this exact order:

1. Prepare `.env` with `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`.
2. Run `./generate-session.sh` and complete interactive login:
   - phone number (`+<country code><number>`),
   - Telegram login code,
   - 2FA password (if enabled).
3. Verify `TELEGRAM_SESSION_STRING` is present in `.env`.
4. Start only one active Telethon process for this session string.

## Credential acquisition recommendations

When obtaining `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` at `my.telegram.org`:
- Open the site WITHOUT a VPN. Mobile internet or a clean private/incognito browser session helps.
- From Russia the site often does not open without a VPN. Use a connection from abroad or a STATIC RESIDENTIAL proxy;
  a VPN/proxy with a datacenter IP will most likely fail (`ERROR` on create, or the page does not load).
- Form: App title and Short name – anything (Short name 5-32 latin letters/digits), URL `www.google.com`,
  Platform `Web` (or `Other`), description may stay empty. Never share `api_hash`.

Step by step (Russian): `README.md` → «Как получить api_id и api_hash».

## Calling the API

Base URL `http://127.0.0.1:8080`. Every call except `GET /health` needs the token from `~/.config/telegram-chip/api-token`:

```bash
auth() { printf 'Authorization: Bearer %s\n' "$(cat ~/.config/telegram-chip/api-token)"; }
auth | curl -H @- "http://127.0.0.1:8080/chats/list?limit=20"
auth | curl -H @- -H "Content-Type: application/json" -d '{"chat_id": 123, "message": "…"}' http://127.0.0.1:8080/messages/send
```

- The token goes to curl through stdin (`-H @-`). Never put it into the command itself: other users of the computer see arguments in `ps`. A new shell does not know `auth`: repeat its line.
- HTTP 400 `success: false` – bad input (`chat_id` is a number or a username of 5+ characters, not a link and not a phone). Nothing was done: fix the request.
- HTTP 401 – no or wrong token. No file yet: `.venv/bin/python create_token.py` in the chip folder, then restart the API.
- HTTP 400 «недопустимый адрес» – use `127.0.0.1` or `localhost` in the URL.
- From Python: `telegram_client.TelegramClient()` adds the token itself.

## Hard rules

- Never print the API token or put it into chats, logs, commits or memory. Use it only as in «Calling the API».
- Never share `TELEGRAM_SESSION_STRING` in chats/logs.
- If session leaks, revoke/regenerate immediately.
- One session string must not be used by multiple concurrent Telethon processes (prevents `AuthKeyDuplicatedError`).
- Use HTTP API (`api.py`) as the only integration point.
- Do not use direct Telethon imports outside this skill runtime (the `.venv` of this folder).

## Sending discipline

This skill drives the OWNER'S OWN account. Every message you send lands on a
real person as if the owner wrote it himself, so outbound cadence is part of the
contract, not a style preference.

- **Two short messages maximum, then stop and wait for a reply.** The counter
  resets only when the human answers.
- **Never split one thought across many sends.** If several instructions about
  the same person arrive while you work, accumulate them and send ONE message.
- Sending 5-10 messages in a row reads as bot spam and kills the personal
  contact these conversations exist to build.

Why: relaying each live instruction as its own send once produced six messages
to one person within twenty minutes. It read as spam, and it was.

### How to send

1. Find the chat in `/chats/list` and check the name. Several similar names – ask the owner, do not guess.
2. Read the last messages first (`GET /chats/{id}/messages?page_size=20`): the person may have already got an answer.
3. Show the text to the owner and wait for a «yes», unless the owner gave you standing permission for such messages.
4. `POST /messages/send` `{"chat_id": 123, "message": "…"}`; optional `reply_to` (message id) and `parse_mode` (`md` or `html`). Without `parse_mode` the text is sent exactly as written, `**` included.
5. Success = `success: true` and `Message ID` in `data`. HTTP 403 `no dialog` – stop, tell the owner; there is no workaround.
6. HTTP 429 «nothing was sent»: the message was NOT sent. Stop all requests for `retry_after` seconds, then repeat once.
7. Error «outcome unknown», a timeout or a broken connection: the message MAY have been sent. Read the chat before you repeat it.

Files go through the outbox (see «Files: outbox and exports»). To see whether the message was read – «Read receipts (read_outbox_max_id)».

## Reading discipline

Reading is limited too: Telegram counts every request of the account, and too many of them freeze it (FloodWait).

- A monitoring loop must READ ONLY (`GET /chats/...`) and run at most once in a few minutes. First call `/chats/list`, then read only chats whose `top_message_id` changed.
- Search (`POST /messages/search`, `limit` 1-100, default 20) is heavier than reading: one precise query, not a series of variants. For a whole chat use the JSON history, not search.
- `FloodWait Ns` in an error, or HTTP 429: stop ALL requests for N seconds. Do not repeat the call in a loop. Calls that change something never wait inside the request: they answer 429 with `retry_after` at once.
- `GET /poll/new-dms`: a chat with `read_failed: true` was not read. Ask again later with the same `since_ts`, otherwise its messages are lost.
- The chip spaces its calls to Telegram by 0.2 s itself, parallel requests only wait in line. Details: [RATE_LIMIT_PROTECTION.md](RATE_LIMIT_PROTECTION.md).

## Files: outbox and exports

- To send a file, copy it into `outbox/` of the chip folder first, then `POST /messages/send-file` with `{"chat_id": 123, "file_path": "offer.pdf", "caption": "…"}`. Any path outside the outbox is refused with HTTP 403.
- `POST /tgdl/export?chat_id=…&out_path=name.json` and `/media?output_path=…` write only inside `exports/`. Export: `limit` 1-5000 newest messages (default 500); for a whole chat use the JSON history.
- `file_name` of an attachment is chosen by its sender. Never use it as a path: take `path` from the answer, or your own name.
- Never copy `.env`, keys, tokens or session files into the outbox.

## Reactions

- `POST /messages/react` — body `{"chat_id": 123, "message_id": 10, "emoji": "🔥"}` (`emoji` optional, default 🔥). Reacts to an INCOMING message in an existing private user dialog.
  Guard (nothing is sent when refused, legacy shape `{"success": false, "data": null, "error": "reaction refused: …"}`): 400 bad `chat_id`; 404 no dialog with this chat / no such message; 403 group, channel, bot, Saved Messages, the message is our own (`out`) or a service notice.
  Validation: `message_id` > 0, `emoji` 1-16 chars (HTTP 400 otherwise). Telegram-side errors: HTTP 200, `success: false`. FloodWait: HTTP 429, no reaction was sent. Same 1 request/s per-chat limit as sending, shared global limiter.

## Chat folders (chat tags)

- `GET /folders?include_chats=true` — list folders: `id, title, type (filter|chatlist|default), color, emoticon, pinned_count, include_count, exclude_count, pinned_peer_ids, include_peer_ids` (+ `chats` when `include_chats=true`; use `include_chats=false` for a cheap call).
- `POST /folders/upsert` — body `{"title": "Горячие", "color": 0-6|null, "emoticon": "🔥", "include_chat_ids": [123, "-100..."], "mode": "replace"|"add"|"remove"}`.
  Finds the folder by EXACT title (creates it with the lowest free id 2..255 if absent) and sets its chats. Only that folder is touched – other folders are never modified; there is no delete endpoint.
  `color`/`emoticon` change only when sent (`color: null` clears). Response `data`: `{action: created|updated|unchanged, id, title, mode, color, emoticon, pinned_count, include_count, added, removed, include_peer_ids}`.
  Errors: 400 bad input / title >12 chars; 422 >200 chats (premium limit) / unresolvable chat ids (nothing written) / result would be empty; 409 title is a shared chat list or no free id; 429 FloodWait; 502 upstream.
  All Telegram calls go through the shared rate limiter. Unknown ids trigger one `get_dialogs` cache warm-up per request.

## Supergroups (create + invite + visible history)

- `POST /supergroups` — body `{"title": "Иван | Проект", "about": "…", "users": ["@bot1", 123]}`. Creates a megagroup (the chip makes one attempt; FloodWait → HTTP 429, nothing created), invites users one by one, makes history visible to new members. `data` = JSON `{created, chat_id (marked -100…), title, invites: [{user, status: invited|refused|not_invited|error|skipped, error?}], history: {history_visible, changed}}`. `success:true` = the chat exists – do NOT retry even if an invite failed; fix invites via `POST /groups/invite`. Error «outcome unknown» (timeout/connection/Telegram 5xx on create) = the chat MAY exist – do NOT retry, check `/chats/list` for the title. If the connection drops before Telegram answers, Telethon resends the create after it reconnects, so two groups with the same title may appear although the chip answered once. After a create that took long or ended with «outcome unknown», look for the title in `/chats/list` and delete the extra group.
- `POST /chats/{id}/history-visible` — body `{"visible": true}` (default true). Supergroups/channels only; basic groups get a clear error.
- Then `POST /admin/promote` `{chat_id: "-100…", user_id: "@bot"}` per bot, and `GET /chats/{id}/invite-link` (each call exports a NEW additional link).
- `POST /groups` still creates a basic group (no history toggle, no admin promote) – prefer `/supergroups`. Also one attempt, with the same «outcome unknown» and the same possible duplicate.
- `POST /groups/invite` names everybody who was not added: `Invited to chat …: 1, 2. NOT added: 3 – privacy settings …`. Tell the owner; nobody added = `success: false`.

## Copying a chat (JSON history)

`GET /chats/{id}/messages?format=json&limit=100[&before_id=…][&min_id=…]` returns typed records and `next_before_id`; repeat with it as `before_id` until the page is empty. On HTTP 429 stop for `retry_after` seconds. Details: [README-technical.md](README-technical.md#json-history).

## Media: empty text = check media

In `GET /chats/{id}/messages` a media message shows a marker instead of empty text: `[файл: a.pdf, 1.2 MB]`, `[голосовое 0:10]`, `[фото]`, `[кружок 0:12]`, `[видео 0:35]`, `[стикер]`, `[опрос: …]` + caption. Never treat a media message as «nothing was said».

- `GET /chats/{id}/messages/{msg}` — adds `media_kind`, `file_name`, `mime_type`, `size`, `duration`. Every single-message response also has `out` (true = sent by our account) and `sender_id` (author id from Telegram, may be null).
- `GET /chats/{id}/messages/{msg}/media?v=2` — download to the chip host cache, returns `{path, file_name, mime_type, size, kind, duration, cached}`. Without `v=2` the legacy contract applies (HTTP 200, errors as `{success:false,error}` in `data`; only bad input is 400/403).
- `GET /chats/{id}/messages/{msg}/media/file` — the bytes (use this when the chip runs on another host, e.g. behind an SSH tunnel: `path` is a path on the chip host). Save, then Read the file.
- `GET /chats/{id}/messages/{msg}/media?transcribe=1` — voice/кружок/audio transcript via Groq Whisper (`transcript` field). 503 = Groq key not configured on the chip host.

Errors (v=2 / transcribe / file): 404 no media, 413 over 50 MB (25 MB for transcription), 422 not downloadable, 429 FloodWait. Max 2 parallel downloads and 2 parallel transcriptions; global limit 5 req/s, permits serialized. A download slot can be held ≤60 s by Telethon's internal FloodWait sleep – extra requests queue, not fail. Details: [README-technical.md](README-technical.md#media-files-photos-voice-video-notes).

## Reading polls

Anonymous multi-choice polls hide per-option vote counts from non-participants. Ask the session-owner human to vote manually in Telegram first, then `GET /chats/{chat_id}/messages/{message_id}` returns `poll.results[].voters`. Details: [README-technical.md](README-technical.md#reading-polls-important-caveat).

## Read receipts (read_outbox_max_id)

To check if a peer has read a message you sent: `sent_message_id <= read_outbox_max_id` ⇒ read.

- `GET /chats/list` returns `read_outbox_max_id`, `read_inbox_max_id`, `top_message_id` per chat (alongside `unread_count`).
- `GET /chats/{chat_id}/read_status` — single-peer endpoint, lighter than `/chats/list` (uses `GetPeerDialogsRequest`).

`read_outbox_max_id == top_message_id` ⇒ peer прочитал всё.

Details: [README-technical.md](README-technical.md#read-receipts).

Setup, autostart, stop and removal (Russian): [README.md](README.md). Failures: [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
