"""Offline tests: mute and archive build requests Telegram can read; invitations say who was not added.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_chat_settings -v
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from telethon.errors import FloodWaitError, RpcCallFailError, UserPrivacyRestrictedError
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.folders import EditPeerFoldersRequest
from telethon.tl.types import Channel, Chat, ChatPhotoEmpty, InputPeerUser, MissingInvitee, Updates, User
from telethon.tl.types.messages import InvitedUsers

import telegram_core as tc
from chip_testing import authorised_client

SUPERGROUP, GROUP = 50, 60


class FakeClient:
    flood_sleep_threshold = 60
    _request_retries = 5

    def __init__(self):
        self.entities = {uid: User(id=uid, first_name="u", access_hash=7) for uid in (1, 2, 3)}
        self.entities[SUPERGROUP] = Channel(id=SUPERGROUP, title="g", photo=ChatPhotoEmpty(), date=None,
                                            megagroup=True, access_hash=1)
        self.entities[GROUP] = Chat(id=GROUP, title="b", photo=ChatPhotoEmpty(), participants_count=1, date=None,
                                    version=1)
        self.requests = []
        self.blocked = set()  # people Telegram reports as missing_invitees
        self.errors = {}  # user id -> exception
        self.create_error = None

    async def get_entity(self, cid):
        return self.entities[int(cid)]

    async def get_messages(self, entity, limit=1, offset_id=0):
        return [SimpleNamespace(id=1, out=False)]

    async def __call__(self, request):
        self.requests.append((request, self._request_retries))
        if hasattr(request, "title"):
            raise self.create_error
        users = getattr(request, "users", None) or [getattr(request, "user_id", None)]
        users = [u for u in users if u is not None]
        for user in users:
            if user.id in self.errors:
                raise self.errors[user.id]
        empty = Updates(updates=[], users=[], chats=[], date=None, seq=0)
        return InvitedUsers(updates=empty,
                            missing_invitees=[MissingInvitee(user_id=u.id) for u in users if u.id in self.blocked])


class Base(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        t = tc.telegram
        t.client = self.client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t.min_request_delay = 0.0
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        self.api = authorised_client()


class MuteArchiveTests(Base):
    def request(self, path):
        response = self.api.post(path)
        self.assertTrue(response.json()["success"], response.text)
        request = self.client.requests[-1][0]
        self.assertTrue(bytes(request), "serialisable: Telethon can send it")
        return request

    def test_mute_and_unmute(self):
        for path, until in (("/chats/1/mute", 2147483647), ("/chats/1/mute?mute_until=1900000000", 1900000000),
                            ("/chats/1/unmute", 0)):
            with self.subTest(path=path):
                request = self.request(path)
                self.assertIsInstance(request, UpdateNotifySettingsRequest)
                self.assertEqual(request.peer.peer, InputPeerUser(1, 7))
                self.assertEqual(request.settings.mute_until, until)

    def test_archive_and_unarchive(self):
        for path, folder in (("/chats/1/archive", 1), ("/chats/1/unarchive", 0)):
            with self.subTest(path=path):
                request = self.request(path)
                self.assertIsInstance(request, EditPeerFoldersRequest)
                (peer,) = request.folder_peers
                self.assertEqual((peer.peer, peer.folder_id), (InputPeerUser(1, 7), folder))


class InviteReportTests(Base):
    def invite(self, chat, *people):
        return self.api.post("/groups/invite", json={"chat_id": chat, "user_ids": list(people)}).json()

    def test_people_with_closed_privacy_are_named(self):
        self.client.blocked = {2}
        for chat in (SUPERGROUP, GROUP):
            with self.subTest(chat=chat):
                body = self.invite(chat, 1, 2, 3)
                self.assertTrue(body["success"], body)
                added, _, not_added = body["data"].partition("NOT added:")
                self.assertIn("1, 3", added)
                self.assertRegex(not_added, r"^ 2 – privacy")

    def test_nobody_added_is_a_failure(self):
        self.client.blocked = {1, 2}
        for chat in (SUPERGROUP, GROUP):
            body = self.invite(chat, 1, 2)
            self.assertFalse(body["success"], body)
            self.assertIn("NOT added: 1", body["error"])

    def test_basic_group_goes_on_after_one_refusal(self):
        self.client.errors = {1: UserPrivacyRestrictedError(request=None), 2: RpcCallFailError(request=None)}
        body = self.invite(GROUP, 1, 2, 3)
        self.assertTrue(body["success"], body)
        self.assertIn(f"Invited to chat {GROUP}: 3.", body["data"])
        self.assertIn("1 – UserPrivacyRestrictedError", body["data"])
        self.assertIn("2 – outcome unknown", body["data"])

    def test_flood_wait_in_the_middle_does_not_hide_who_was_added(self):
        self.client.errors = {2: FloodWaitError(request=None, capture=30)}
        body = self.invite(GROUP, 1, 2, 3)
        self.assertTrue(body["success"], body)
        self.assertIn(f"Invited to chat {GROUP}: 1.", body["data"])
        self.assertIn("2 – FloodWait 30s", body["data"])
        self.assertIn("3 – FloodWait 30s", body["data"])


class CreateGroupTests(Base):
    def create(self, error):
        self.client.create_error = error
        response = self.api.post("/groups", json={"title": "G", "users": [1]})
        self.assertFalse(response.json()["success"], response.text)
        self.assertEqual([retries for _, retries in self.client.requests], [0], "Telethon may not resend the create")
        self.client.requests.clear()
        return response.json()["error"]

    def test_lost_answer_is_outcome_unknown(self):
        for error in (RpcCallFailError(request=None), ConnectionError("reset")):
            text = self.create(error)
            self.assertIn("outcome unknown", text)
            self.assertIn("do NOT retry", text)

    def test_refusal_says_nothing_was_created(self):
        self.assertIn("nothing was created", self.create(UserPrivacyRestrictedError(request=None)))


class DraftTests(unittest.TestCase):
    def test_draft_that_answers_a_message(self):
        """SaveDraftRequest takes an InputReplyTo object; a bare number failed while the request was packed."""
        sent = []

        class Client:
            flood_sleep_threshold, _request_retries = 60, 5

            async def get_input_entity(self, cid):
                return InputPeerUser(int(cid), 1)

            async def __call__(self, request):
                sent.append(bytes(request))

        with mock.patch.object(tc.telegram, "client", Client()):
            for reply_to in (7, None):
                result = asyncio.run(tc.telegram.save_draft(1, "text", reply_to=reply_to))
                self.assertIn("Draft saved", result)
        self.assertGreater(len(sent[0]), len(sent[1]))


if __name__ == "__main__":
    unittest.main()
