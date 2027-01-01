"""Offline tests: «never write first» also covers invitations (groups, supergroups, admin promotion).

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_invites -v
"""

import asyncio
import json
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    EditAdminRequest,
    GetParticipantRequest,
    InviteToChannelRequest,
    TogglePreHistoryHiddenRequest,
)
from telethon.tl.functions.messages import AddChatUserRequest, CreateChatRequest
from telethon.tl.types import (
    Channel,
    ChannelParticipant,
    ChannelParticipantBanned,
    ChannelParticipantLeft,
    Chat,
    ChatBannedRights,
    ChatPhotoEmpty,
    PeerUser,
    Updates,
    User,
)

import telegram_core as tc
from chip_testing import authorised_client

STRANGER, FRIEND, BOT, ANSWERED_BY_US = 1, 2, 3, 4
SUPERGROUP, GROUP = 50, 60


def _user(uid, bot=False):
    return User(id=uid, first_name=f"u{uid}", access_hash=1, bot=bot)


class FakeClient:
    flood_sleep_threshold = 60
    _request_retries = 5

    def __init__(self):
        channel = Channel(id=SUPERGROUP, title="g", photo=ChatPhotoEmpty(), date=None, megagroup=True, access_hash=1)
        group = Chat(id=GROUP, title="b", photo=ChatPhotoEmpty(), participants_count=1, date=None, version=1)
        self.entities = {STRANGER: _user(STRANGER), FRIEND: _user(FRIEND), BOT: _user(BOT, bot=True),
                         ANSWERED_BY_US: _user(ANSWERED_BY_US), SUPERGROUP: channel, GROUP: group}
        self.history = {FRIEND: [SimpleNamespace(id=5, out=False)],
                        ANSWERED_BY_US: [SimpleNamespace(id=6, out=True)]}
        self.members = {}  # user id -> participant object
        self.requests = []

    async def get_entity(self, cid):
        return self.entities[int(cid)]

    async def get_messages(self, entity, limit=1, offset_id=0):
        return self.history.get(entity.id, [])[:limit]

    async def __call__(self, request):
        if isinstance(request, GetParticipantRequest):
            member = self.members.get(request.participant.id)
            if member is None:
                raise UserNotParticipantError(request=None)
            return SimpleNamespace(participant=member)
        self.requests.append(request)
        chats = [self.entities[GROUP if isinstance(request, CreateChatRequest) else SUPERGROUP]]
        return Updates(updates=[], users=[], chats=chats, date=None, seq=0)

    def sent(self, *kinds):
        return [r for r in self.requests if isinstance(r, kinds)]


class InviteTests(unittest.TestCase):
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

    def refused(self, response, uid):
        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertFalse(body["success"])
        self.assertIn("never wrote first", body["error"])
        self.assertIn(str(uid), body["error"])
        self.assertEqual(self.client.requests, [], "nobody was invited, nothing was created")

    def test_invite_of_a_stranger_is_refused_for_everybody_in_the_call(self):
        for chat in (SUPERGROUP, GROUP):
            for uid in (STRANGER, ANSWERED_BY_US):
                with self.subTest(chat=chat, uid=uid):
                    body = {"chat_id": chat, "user_ids": [FRIEND, uid]}
                    self.refused(self.api.post("/groups/invite", json=body), uid)

    def test_group_with_a_stranger_is_not_created(self):
        self.refused(self.api.post("/groups", json={"title": "G", "users": [FRIEND, STRANGER]}), STRANGER)

    def test_supergroup_skips_the_stranger_and_says_so(self):
        response = self.api.post("/supergroups", json={"title": "G", "users": [STRANGER, FRIEND, BOT]})
        data = json.loads(response.json()["data"])
        self.assertEqual([i["status"] for i in data["invites"]], ["refused", "invited", "invited"])
        self.assertIn("never wrote first", data["invites"][0]["error"])
        invited = [r.users[0].id for r in self.client.sent(InviteToChannelRequest)]
        self.assertEqual(invited, [FRIEND, BOT])
        self.assertEqual(len(self.client.sent(CreateChannelRequest, TogglePreHistoryHiddenRequest)), 2)

    def test_people_who_wrote_and_bots_are_invited(self):
        for chat, kind, count in ((SUPERGROUP, InviteToChannelRequest, 1), (GROUP, AddChatUserRequest, 2)):
            response = self.api.post("/groups/invite", json={"chat_id": chat, "user_ids": [FRIEND, BOT]})
            self.assertTrue(response.json()["success"], response.text)
            self.assertEqual(len(self.client.sent(kind)), count)
        self.assertTrue(self.api.post("/groups", json={"title": "G", "users": [FRIEND]}).json()["success"])

    def test_promotion_does_not_add_a_stranger(self):
        """Promoting somebody who is not in the chat adds them, so it is an invitation."""
        body = {"chat_id": SUPERGROUP, "user_id": STRANGER}
        self.refused(self.api.post("/admin/promote", json=body), STRANGER)
        self.client.members[STRANGER] = ChannelParticipantLeft(peer=PeerUser(STRANGER))
        self.refused(self.api.post("/admin/promote", json=body), STRANGER)

    def test_restricted_member_is_still_a_member(self):
        for left, status in ((False, 200), (True, 403)):
            self.client.members[STRANGER] = ChannelParticipantBanned(
                peer=PeerUser(STRANGER), kicked_by=9, date=None, left=left,
                banned_rights=ChatBannedRights(until_date=None, send_media=True))
            response = self.api.post("/admin/promote", json={"chat_id": SUPERGROUP, "user_id": STRANGER})
            self.assertEqual(response.status_code, status, response.text)

    def test_basic_group_invites_are_spaced(self):
        pauses = []

        async def permit():
            pauses.append(len(self.client.requests))

        with mock.patch.object(tc.telegram, "_wait_for_rate_limit", permit):
            self.api.post("/groups/invite", json={"chat_id": GROUP, "user_ids": [BOT, FRIEND, BOT]})
        self.assertEqual(len(self.client.sent(AddChatUserRequest)), 3)
        self.assertLessEqual({0, 1, 2}, set(pauses), "a permit before every invitation")

    def test_members_friends_and_bots_can_be_promoted(self):
        self.client.members[STRANGER] = ChannelParticipant(user_id=STRANGER, date=None)
        for uid in (STRANGER, FRIEND, BOT):
            response = self.api.post("/admin/promote", json={"chat_id": SUPERGROUP, "user_id": uid})
            self.assertTrue(response.json()["success"], response.text)
        self.assertEqual(len(self.client.sent(EditAdminRequest)), 3)


class EntryPointTests(unittest.TestCase):
    def test_telegram_is_reached_only_through_the_guarded_core(self):
        """No second server with its own Telegram client (the old main.py had none of the guards)."""
        root = Path(tc.__file__).resolve().parent
        own_client = re.compile(r"^\s*(?:from telethon import|import telethon)", re.MULTILINE)
        users = {p.name for p in root.glob("*.py") if own_client.search(p.read_text(encoding="utf-8"))}
        self.assertEqual(users, {"telegram_core.py", "session_string_generator.py", "test_floodwait.py"})


if __name__ == "__main__":
    unittest.main()
