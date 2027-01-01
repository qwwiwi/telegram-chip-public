"""Offline tests: JSON history mode of GET /chats/{id}/messages and the fields of GET /chats/list.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_history_json -v
"""

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from telethon.errors import ChannelPrivateError, FloodWaitError
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Document,
    DocumentAttributeAudio,
    InputPeerChannel,
    InputPeerUser,
    MessageActionPhoneCall,
    MessageMediaDocument,
    MessageMediaWebPage,
    User,
    WebPage,
)

import telegram_core as tc
from chip_testing import authorised_client

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
VOICE = MessageMediaDocument(document=Document(
    id=1, access_hash=1, file_reference=b"", date=START, mime_type="audio/ogg", size=4, dc_id=2,
    attributes=[DocumentAttributeAudio(duration=3, voice=True)]))
PREVIEW = MessageMediaWebPage(webpage=WebPage(id=1, url="https://x", display_url="x", hash=0, document=VOICE.document))


def _message(mid, out=False, text="hi", media=None, action=None):
    return SimpleNamespace(id=mid, out=out, sender_id=99 if out else 1, date=START + timedelta(minutes=mid),
                           message=text, media=media, action=action)


class FakeClient:
    """A chat that can receive new messages between two page reads, as a live one does."""

    def __init__(self, messages):
        self.messages = list(messages)
        self.arriving = []  # one message appears after every read
        self.peers = {1: InputPeerUser(1, 1), -100777: InputPeerChannel(777, 1)}
        self.hidden = {}  # peers known only after the dialogs are loaded
        self.dialog_loads = 0
        self.reads = []
        self.error = None

    async def get_input_entity(self, cid):
        if cid not in self.peers:
            raise ValueError("Could not find the input entity")
        return self.peers[cid]

    async def get_dialogs(self, **_kwargs):
        self.dialog_loads += 1
        self.peers.update(self.hidden)
        return []

    async def get_messages(self, peer, limit, offset_id=0, min_id=0):
        self.reads.append((limit, offset_id, min_id))
        if self.error:
            raise self.error
        page = sorted((m for m in self.messages if m.id > min_id and (not offset_id or m.id < offset_id)),
                      key=lambda m: -m.id)[:limit]
        if self.arriving:
            self.messages.append(self.arriving.pop(0))
        return page


class Base(unittest.TestCase):
    def use(self, client):
        t = tc.telegram
        t.client = client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t._dialogs_warmed_at = None
        t.min_request_delay = 0.0
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        self.api = authorised_client()
        return client

    def get(self, chat=1, **params):
        return self.api.get(f"/chats/{chat}/messages", params={"format": "json", **params})


class HistoryTests(Base):
    def test_walk_has_no_gaps_and_no_duplicates_while_messages_arrive(self):
        ids = [i for i in range(1, 60) if i % 7]  # deleted messages leave holes
        client = self.use(FakeClient(_message(i, out=i % 2 == 0) for i in ids))
        client.arriving = [_message(i) for i in range(100, 110)]
        seen, before = [], None
        for _ in range(len(ids)):  # bounded: a broken cursor must fail, not hang
            params = {"limit": 9, **({"before_id": before} if before else {})}
            body = self.get(**params).json()
            self.assertEqual((body["schema_version"], body["chat_id"]), (1, 1))
            page = [m["id"] for m in body["messages"]]
            if not page:
                self.assertIsNone(body["next_before_id"])
                break
            self.assertEqual(body["next_before_id"], page[-1])
            seen += page
            before = body["next_before_id"]
        self.assertEqual(seen, sorted(ids, reverse=True))
        # The next pass picks up exactly what arrived meanwhile.
        arrived = sorted((m.id for m in client.messages if m.id >= 100), reverse=True)
        fresh = self.get(min_id=max(ids), limit=100).json()["messages"]
        self.assertGreater(len(arrived), 3)
        self.assertEqual([m["id"] for m in fresh], arrived)

    def test_bounds_are_exclusive(self):
        self.use(FakeClient(_message(i) for i in range(1, 11)))
        body = self.get(before_id=8, min_id=3).json()
        self.assertEqual([m["id"] for m in body["messages"]], [7, 6, 5, 4])

    def test_record_fields(self):
        self.use(FakeClient([
            _message(1), _message(2, out=True, text=None, media=VOICE),
            _message(3, text=None, action=MessageActionPhoneCall(call_id=1)), _message(4, media=PREVIEW),
        ]))
        preview, call, voice, text = self.get().json()["messages"]
        self.assertEqual(text, {"id": 1, "date": "2026-01-01T00:01:00+00:00", "kind": "message", "out": False,
                                "sender_id": 1, "text": "hi", "has_media": False, "media_kind": None})
        self.assertEqual((voice["out"], voice["sender_id"], voice["text"], voice["has_media"], voice["media_kind"]),
                         (True, 99, "", True, "voice"))
        self.assertEqual(call["kind"], "service")
        self.assertEqual(preview["media_kind"], "webpage", "a link preview is not a voice message of the person")

    def test_channel_id_is_marked(self):
        self.use(FakeClient([_message(1)]))
        self.assertEqual(self.get(chat=-100777).json()["chat_id"], tc.utils.get_peer_id(InputPeerChannel(777, 1)))

    def test_unknown_chat(self):
        client = self.use(FakeClient([]))
        for _ in range(3):
            response = self.get(chat=5)
            self.assertEqual((response.status_code, response.json()), (404, {"success": False, "error": "chat_not_found"}))
        self.assertEqual(client.dialog_loads, 1, "dialogs are loaded once, not on every miss")
        client.error = ChannelPrivateError(request=None)
        response = self.get(chat=-100777)
        self.assertEqual((response.status_code, response.json()["error"]), (404, "chat_not_found"))

    def test_dialog_without_messages_does_not_stop_the_search(self):
        """The last dialog of a full page may be empty; the chat can still be on the next page."""
        client = self.use(FakeClient([_message(1)]))
        full = [SimpleNamespace(message=_message(200 - i), input_entity=InputPeerUser(i, 1)) for i in range(99)]
        pages = [full + [SimpleNamespace(message=None, input_entity=InputPeerUser(99, 1))], []]

        async def get_dialogs(**_kwargs):
            page = pages.pop(0)
            if not page:
                client.peers[5] = InputPeerUser(5, 1)
            return page

        with mock.patch.object(client, "get_dialogs", get_dialogs):
            self.assertEqual(len(self.get(chat=5).json().get("messages", [])), 1)

    def test_chat_known_after_loading_dialogs(self):
        """After a restart the session knows no chats: that is not «no dialog»."""
        client = self.use(FakeClient([_message(1)]))
        client.hidden = {5: InputPeerUser(5, 1)}
        self.assertEqual(len(self.get(chat=5).json()["messages"]), 1)

    def test_failed_dialog_load_is_not_remembered(self):
        """FloodWait while loading the dialogs: the next request must load them again, not answer «no dialog»."""
        client = self.use(FakeClient([_message(1)]))
        client.hidden = {5: InputPeerUser(5, 1)}
        with mock.patch.object(client, "get_dialogs", side_effect=FloodWaitError(request=None, capture=90)):
            self.assertEqual(self.get(chat=5).status_code, 429)
        self.assertEqual(len(self.get(chat=5).json()["messages"]), 1)

    def test_flood_wait_is_429_with_retry_after(self):
        client = self.use(FakeClient([_message(1)]))
        client.error = FloodWaitError(request=None, capture=120)
        response = self.get()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json(), {"success": False, "error": "flood_wait", "retry_after": 120})
        self.assertEqual(response.headers["retry-after"], "120")
        self.assertEqual(len(client.reads), 1, "no retry on our side")

    def test_other_failures_are_not_an_empty_page(self):
        client = self.use(FakeClient([_message(1)]))
        client.error = ConnectionError("reset")
        response = self.get()
        self.assertEqual((response.status_code, response.json()), (502, {"success": False, "error": "upstream_error"}))
        self.assertEqual(self.get(chat="a b").status_code, 400)

    def test_parameters(self):
        client = self.use(FakeClient([_message(1)]))
        for params in ({"limit": 101}, {"limit": 0}, {"before_id": 0}, {"min_id": -1}, {"format": "xml"}):
            self.assertEqual(self.get(**params).status_code, 400, params)
        self.assertEqual(self.get(page=2).status_code, 400, "pages shift when messages arrive")
        self.assertEqual(client.reads, [])
        self.get(page_size=40)  # alias used by existing archivers
        self.get()
        self.assertEqual(client.reads, [(40, 0, 0), (20, 0, 0)])

    def test_text_mode_refuses_the_cursor_instead_of_ignoring_it(self):
        self.use(FakeClient([]))
        response = self.api.get("/chats/1/messages", params={"before_id": 5})
        self.assertEqual(response.status_code, 400)


class ChatListTests(Base):
    def test_fields_to_skip_bots_and_unchanged_chats(self):
        entities = [User(id=1, first_name="a", access_hash=1), User(id=2, first_name="b", bot=True, access_hash=1),
                    User(id=3, first_name="me", is_self=True, access_hash=1),
                    Channel(id=4, title="c", photo=ChatPhotoEmpty(), date=None, access_hash=1)]

        class Client:
            async def get_dialogs(self, limit, archived):
                return [SimpleNamespace(entity=e, unread_count=0, pinned=False, date=START,
                                        dialog=SimpleNamespace(top_message=40 + e.id)) for e in entities]

        self.use(Client())
        chats = json.loads(self.api.get("/chats/list").json()["data"])
        self.assertEqual([(c["is_bot"], c["is_self"], c["top_message_id"]) for c in chats],
                         [(False, False, 41), (True, False, 42), (False, True, 43), (False, False, 44)])
        self.assertEqual(chats[0]["last_message_date"], START.isoformat())


if __name__ == "__main__":
    unittest.main()
