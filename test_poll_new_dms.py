"""Offline test: GET /poll/new-dms returns voice messages and other media, and has no hidden start date.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_poll_new_dms -v
"""

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from telethon.errors import FloodWaitError
from telethon.tl.types import Document, DocumentAttributeAudio, MessageMediaDocument, User

import telegram_core as tc
from chip_testing import authorised_client

# Before the date that used to be hard-coded in poll_new_dms.
SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)
VOICE = MessageMediaDocument(document=Document(
    id=1, access_hash=1, file_reference=b"", date=SINCE, mime_type="audio/ogg", size=4, dc_id=2,
    attributes=[DocumentAttributeAudio(duration=10, voice=True)]))


def _message(mid, text=None, media=None):
    return SimpleNamespace(id=mid, date=SINCE + timedelta(minutes=mid), message=text, media=media, out=False,
                           sender=SimpleNamespace(first_name="Ivan", last_name=""))


class FakeClient:
    def __init__(self, messages):
        self.messages = messages

    async def get_dialogs(self, limit):
        return [SimpleNamespace(entity=User(id=1, first_name="Ivan", access_hash=1), date=self.messages[0].date)]

    async def get_messages(self, entity, limit):
        return self.messages[:limit]


class BrokenChatsClient:
    """Four private chats; reading some of them fails."""

    def __init__(self, errors):
        self.errors = errors  # user id -> exception
        self.reads = []

    async def get_dialogs(self, limit):
        return [SimpleNamespace(entity=User(id=i, first_name=f"u{i}", access_hash=1), date=_message(1).date)
                for i in (1, 2, 3, 4)]

    async def get_messages(self, entity, limit):
        self.reads.append(entity.id)
        if entity.id in self.errors:
            raise self.errors[entity.id]
        return [_message(1, "привет")]


class PollTests(unittest.TestCase):
    def poll(self, client):
        t = tc.telegram
        t.client = client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t.min_request_delay = 0.0
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        return authorised_client().get("/poll/new-dms", params={"since_ts": SINCE.timestamp()})

    def test_failed_chats_are_returned(self):
        """Otherwise a caller that moves since_ts forward never sees their messages."""
        chats = json.loads(self.poll(BrokenChatsClient({2: ConnectionError("reset")})).json()["data"])
        self.assertEqual([(c["chat_id"], len(c["messages"]), c.get("read_failed")) for c in chats],
                         [(1, 1, None), (2, 0, True), (3, 1, None), (4, 1, None)])
        self.assertIn("ConnectionError", chats[1]["error"])

    def test_flood_wait_stops_reading_and_names_the_rest(self):
        client = BrokenChatsClient({2: FloodWaitError(request=None, capture=300)})
        chats = json.loads(self.poll(client).json()["data"])
        self.assertEqual([c.get("read_failed") for c in chats], [None, True, True, True])
        self.assertIn("FloodWait 300s", chats[3]["error"])
        self.assertEqual(client.reads, [1, 2], "no more requests during a FloodWait")

    def test_flood_wait_on_the_dialog_list(self):
        client = BrokenChatsClient({})
        client.get_dialogs = mock.AsyncMock(side_effect=FloodWaitError(request=None, capture=300))
        response = self.poll(client)
        self.assertEqual((response.status_code, response.json()["retry_after"]), (429, 300))

    def test_voice_is_returned_with_a_marker(self):
        # Newest first: a service message, a captioned voice, a voice, a text, an old text.
        response = self.poll(FakeClient([_message(4), _message(3, "послушай", VOICE), _message(2, None, VOICE),
                                         _message(1, "привет"), _message(0, "старое")]))
        (chat,) = json.loads(response.json()["data"])
        self.assertEqual([(m["msg_id"], m["text"], m["media_kind"]) for m in chat["messages"]],
                         [(3, "[голосовое 0:10] послушай", "voice"), (2, "[голосовое 0:10]", "voice"),
                          (1, "привет", None)])


if __name__ == "__main__":
    unittest.main()
