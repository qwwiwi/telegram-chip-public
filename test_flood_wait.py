"""Offline tests: a write route never waits out a FloodWait inside the request.

A caller that gave up would see no message, repeat the request, and both would be delivered after the wait.
Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_flood_wait -v
"""

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from telethon.errors import (
    ChatWriteForbiddenError, FloodPremiumWaitError, FloodWaitError, ServerError, SlowModeWaitError,
    UserNotMutualContactError,
)
from telethon.sessions import StringSession
from telethon.tl.types import (
    Channel, Chat, ChatPhotoEmpty, InputPeerUser, UpdateShortSentMessage, User,
)

import telegram_core as tc
from chip_testing import TEST_TOKEN, authorised_client

DEFAULT_THRESHOLD = 60
PERSON, GROUP = 1, 3


class FakeClient:
    """Any Telegram call can be flooded; records the threshold Telethon would use at that moment."""

    def __init__(self):
        self.flood_sleep_threshold = DEFAULT_THRESHOLD
        self._request_retries = 5
        self.flood_on = {}  # method name -> error
        self.thresholds = []
        self.delivered = []
        self.entities = {
            PERSON: User(id=PERSON, first_name="u", access_hash=1),
            GROUP: Channel(id=GROUP, title="g", photo=ChatPhotoEmpty(), date=None, megagroup=True, access_hash=1),
        }

    async def _hit(self, name):
        self.thresholds.append(self.flood_sleep_threshold)
        await asyncio.sleep(0)
        if name in self.flood_on:
            raise self.flood_on[name]

    async def get_entity(self, cid):
        await self._hit("get_entity")
        return self.entities[int(cid)]

    async def get_input_entity(self, cid):
        await self._hit("get_entity")
        return InputPeerUser(int(cid), 1)

    async def get_messages(self, entity, limit=1, offset_id=0, ids=None):
        await self._hit("get_messages")
        message = SimpleNamespace(id=5, out=False, date=datetime(2026, 1, 1, tzinfo=timezone.utc))
        return message if ids else [message]

    async def send_message(self, entity, message, **_):
        await self._hit("write")
        self.delivered.append(message)
        return SimpleNamespace(id=100)

    async def send_file(self, entity, path, **_):
        await self._hit("write")
        self.delivered.append(path)
        return SimpleNamespace(id=101)

    async def forward_messages(self, entity, message_id, from_entity):
        await self._hit("write")
        self.delivered.append(message_id)
        return SimpleNamespace(id=102)  # one id in, one Message out, as Telethon does

    async def edit_message(self, entity, message_id, text):
        await self._hit("write")

    async def delete_messages(self, entity, message_id, revoke):
        await self._hit("write")

    async def __call__(self, request):
        await self._hit("write")
        return SimpleNamespace(chats=[], filters=[], participant=None, link="x")


SENDS = {
    "/messages/send": {"chat_id": PERSON, "message": "hello"},
    "/messages/send-file": {"chat_id": PERSON, "file_path": "a.txt"},
    "/messages/forward": {"from_chat_id": GROUP, "to_chat_id": PERSON, "message_id": 9},
}
OTHER_WRITES = [
    ("PUT", "/messages/edit", {"chat_id": PERSON, "message_id": 5, "new_text": "x"}),
    ("DELETE", "/messages/delete", {"chat_id": PERSON, "message_id": 5}),
    ("POST", "/messages/react", {"chat_id": PERSON, "message_id": 5}),
    ("POST", "/groups", {"title": "G", "users": [PERSON]}),
    ("POST", "/supergroups", {"title": "G"}),
    ("POST", "/groups/invite", {"chat_id": GROUP, "user_ids": [PERSON]}),
    ("POST", "/admin/promote", {"chat_id": GROUP, "user_id": PERSON}),
    ("POST", "/admin/ban", {"chat_id": GROUP, "user_id": PERSON}),
    ("POST", "/admin/unban", {"chat_id": GROUP, "user_id": PERSON}),
    ("POST", "/folders/upsert", {"title": "F", "include_chat_ids": [PERSON]}),
    ("POST", "/drafts/save", {"chat_id": PERSON, "message": "x"}),
    ("DELETE", f"/drafts/{PERSON}", None),
    ("DELETE", f"/contacts/{PERSON}", None),
    ("POST", f"/chats/{GROUP}/history-visible", {"visible": True}),
    ("POST", f"/chats/{GROUP}/leave", None),
    ("POST", f"/chats/{GROUP}/mute", None),
    ("POST", f"/chats/{GROUP}/unmute", None),
    ("POST", f"/chats/{GROUP}/archive", None),
    ("POST", f"/chats/{GROUP}/unarchive", None),
    ("GET", f"/chats/{GROUP}/invite-link", None),
]


class Base(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        t = tc.telegram
        t.client = self.client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t._folder_lock = asyncio.Lock()
        t._last_message_time_per_chat = {}
        t._last_edit_time = None
        t._edit_count_last_hour = 0
        t._edit_count_reset_time = None
        t.min_request_delay = 0.0
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        outbox = Path(tmp.name).resolve()
        (outbox / "a.txt").write_text("x")
        patcher = mock.patch.object(tc, "OUTBOX_DIR", outbox)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.slept = []
        real_sleep = asyncio.sleep

        async def sleep(delay, *args):
            self.slept.append(delay)
            await real_sleep(0)

        patcher = mock.patch.object(tc.asyncio, "sleep", sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = authorised_client()

    def assert_flood_answer(self, response, seconds):
        self.assertEqual(response.status_code, 429, response.text)
        body = response.json()
        self.assertIs(body["success"], False)
        self.assertEqual(body["retry_after"], seconds)
        self.assertEqual(response.headers["retry-after"], str(seconds))
        self.assertLess(max(self.slept, default=0), 2, "nothing waits out the FloodWait")
        self.assertEqual(self.client.flood_sleep_threshold, DEFAULT_THRESHOLD, "restored")
        return body["error"]


class SendTests(Base):
    def test_flood_wait_is_429_and_nothing_is_sent(self):
        for place in ("write", "get_entity", "get_messages"):  # the send itself, the lookup, the first-write guard
            for error in (FloodWaitError, FloodPremiumWaitError, SlowModeWaitError):
                for path, body in SENDS.items():
                    with self.subTest(path=path, place=place, error=error.__name__):
                        self.client.flood_on = {place: error(request=None, capture=30)}
                        answer = self.assert_flood_answer(self.api.post(path, json=body), 30)
                        self.assertIn("nothing was sent", answer)
        self.assertEqual(self.client.delivered, [])

    def test_telethon_does_not_sleep_by_itself(self):
        for path, body in SENDS.items():
            with self.subTest(path=path):
                self.client.thresholds.clear()
                self.assertTrue(self.api.post(path, json=body).json()["success"])
                self.assertEqual(set(self.client.thresholds), {0})
                self.assertEqual(self.client.flood_sleep_threshold, DEFAULT_THRESHOLD)
        self.client.thresholds.clear()
        self.api.get(f"/chats/{PERSON}/read_status")
        self.assertEqual(self.client.thresholds[0], DEFAULT_THRESHOLD, "reads keep Telethon's own short waits")

    def test_threshold_is_restored_after_overlapping_writes(self):
        async def run():
            await asyncio.gather(*[tc.telegram.send_message(PERSON, str(i)) for i in range(4)],
                                 tc.telegram.create_supergroup("G"), tc.telegram.forward_message(GROUP, PERSON, 9),
                                 return_exceptions=True)
        asyncio.run(run())
        self.assertEqual(len(self.client.delivered), 5)
        self.assertEqual(set(self.client.thresholds), {0})
        self.assertEqual(self.client.flood_sleep_threshold, DEFAULT_THRESHOLD)

    def test_a_repeat_after_the_refusal_delivers_once(self):
        """The scenario of the review: FloodWait, the caller repeats the request."""
        self.client.flood_on = {"write": FloodWaitError(request=None, capture=90)}
        self.api.post("/messages/send", json=SENDS["/messages/send"])
        self.client.flood_on = {}
        self.assertTrue(self.api.post("/messages/send", json=SENDS["/messages/send"]).json()["success"])
        self.assertEqual(self.client.delivered, ["hello"])


class ResendTests(Base):
    """Real Telethon client with a fake connection: what its own request loop does with a send."""

    def connect(self, *answers):
        client = tc.TelegramClient(StringSession(), 1, "h")
        client.flood_sleep_threshold = DEFAULT_THRESHOLD
        self.requests = []
        queue = list(answers)

        def send(request, ordered=False):
            self.requests.append(request)
            future = asyncio.get_running_loop().create_future()
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                future.set_exception(answer)
            else:
                future.set_result(answer)
            return future

        client._sender = SimpleNamespace(send=send)
        client.get_entity, client.get_messages = self.client.get_entity, self.client.get_messages
        tc.telegram.client = client
        return client

    def test_a_server_error_is_an_unknown_outcome_not_a_resend(self):
        """Before: resend after the 5xx, FloodWait on the resend, «nothing was sent» – and the first one was delivered."""
        client = self.connect(ServerError(None, "INTERNAL", 500), FloodWaitError(request=None, capture=90))
        retries = client._request_retries
        response = self.api.post("/messages/send", json=SENDS["/messages/send"])
        self.assertEqual(len(self.requests), 1)
        self.assertIs(response.json()["success"], False)
        self.assertNotIn("nothing was sent", response.text)
        self.assertIn("outcome unknown", response.json()["error"])
        self.assertEqual((client._request_retries, client.flood_sleep_threshold), (retries, DEFAULT_THRESHOLD))

    def test_an_ordinary_send_still_works(self):
        self.connect(UpdateShortSentMessage(id=7, pts=1, pts_count=1, date=datetime(2026, 1, 1, tzinfo=timezone.utc)))
        self.assertIn("Message ID: 7", self.api.post("/messages/send", json=SENDS["/messages/send"]).json()["data"])

    def test_every_send_route_tells_a_rejection_from_an_unknown_outcome(self):
        for path, body in SENDS.items():
            for error, text in ((ChatWriteForbiddenError(request=None), "nothing was sent"),
                                (ConnectionError("lost"), "outcome unknown"), (ServerError(None, "X", 500), "outcome unknown")):
                with self.subTest(path=path, error=type(error).__name__):
                    self.client.flood_on = {"write": error}
                    answer = self.api.post(path, json=body).json()
                    self.assertIs(answer["success"], False)
                    self.assertIn(text, answer["error"])

    def test_a_failed_lookup_is_not_an_unknown_outcome(self):
        self.client.flood_on = {"get_entity": ConnectionError("lost")}
        answer = self.api.post("/messages/send", json=SENDS["/messages/send"]).json()
        self.assertIs(answer["success"], False)
        self.assertNotIn("outcome unknown", answer["error"])


class BasicGroupInviteTests(Base):
    def invite(self, first_error):
        self.client.entities[GROUP] = Chat(id=GROUP, title="g", photo=ChatPhotoEmpty(), participants_count=1, date=None,
                                           version=1)
        self.client.entities[2] = User(id=2, first_name="v", access_hash=1)
        errors = [first_error, FloodWaitError(request=None, capture=30)]

        async def hit(name):
            if name == "write":
                raise errors.pop(0)

        self.client._hit = hit
        return self.api.post("/groups/invite", json={"chat_id": GROUP, "user_ids": [PERSON, 2]})

    def test_flood_after_an_unknown_outcome_does_not_promise_that_nobody_was_invited(self):
        response = self.invite(ConnectionError("lost"))
        self.assertNotIn("nobody was invited", response.text)
        self.assertIn("outcome unknown", response.json()["error"])
        self.assertIn("FloodWait 30s", response.json()["error"])

    def test_flood_after_a_definite_refusal_is_429(self):
        response = self.invite(UserNotMutualContactError(request=None))
        self.assertEqual(response.status_code, 429)
        self.assertIn("nobody was invited", response.json()["error"])


class OtherWriteTests(Base):
    def test_every_other_write_route_answers_429(self):
        for method, path, body in OTHER_WRITES:
            with self.subTest(route=f"{method} {path}"):
                self.client.flood_on = {"write": FloodWaitError(request=None, capture=45)}
                self.client.thresholds.clear()
                self.assert_flood_answer(self.api.request(method, path, json=body), 45)
                self.assertEqual(self.client.thresholds[-1], 0)

    def test_hourly_edit_limit_answers_at_once(self):
        tc.telegram._edit_count_last_hour = 120
        tc.telegram._edit_count_reset_time = tc.time.time() + 1800
        response = self.api.put("/messages/edit", json={"chat_id": PERSON, "message_id": 5, "new_text": "x"})
        self.assertAlmostEqual(response.json().get("retry_after", 0), 1800, delta=5)
        self.assertEqual(response.status_code, 429)
        self.assertLess(max(self.slept, default=0), 2)


class ClientLibraryTests(unittest.TestCase):
    def call(self, retry_after):
        from telegram_client import TelegramClient
        requests, slept = [], []

        def answer(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(429, json={"success": False, "error": "x", "retry_after": retry_after})
            return httpx.Response(200, json={"success": True, "data": json.dumps({"id": 1})})

        client = TelegramClient(min_request_delay=0, token=TEST_TOKEN)
        client._client = httpx.Client(transport=httpx.MockTransport(answer))
        self.addCleanup(client.close)
        with mock.patch("telegram_client.time.sleep", slept.append):
            try:
                client.send_message(1, "hi")
            except Exception as error:
                return requests, slept, error
        return requests, slept, None

    def test_long_wait_is_handed_to_the_caller(self):
        from telegram_client import RateLimitError
        requests, slept, error = self.call(300)
        self.assertIsInstance(error, RateLimitError)
        self.assertEqual((error.retry_after, len(requests), slept), (300, 1, []), "no repeat before Telegram allows it")

    def test_mute_until_reaches_the_route(self):
        """The route reads mute_until from the query; in the body it was lost and the chat was muted forever."""
        from telegram_client import TelegramClient
        requests = []

        def answer(request):
            requests.append(request)
            return httpx.Response(200, json={"success": True, "data": "ok"})

        client = TelegramClient(min_request_delay=0, token=TEST_TOKEN)
        client._client = httpx.Client(transport=httpx.MockTransport(answer), base_url="http://127.0.0.1")
        self.addCleanup(client.close)
        client.mute_chat(1, 2000000000)
        self.assertEqual(requests[0].url.params.get("mute_until"), "2000000000")

    def test_short_wait_is_waited_out_in_full(self):
        requests, slept, error = self.call(20)
        self.assertIsNone(error)
        self.assertEqual(len(requests), 2)
        self.assertGreaterEqual(slept[0], 20)


if __name__ == "__main__":
    unittest.main()
