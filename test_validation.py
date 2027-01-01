"""Offline tests: bad input is HTTP 400 + success:false on every route, and success never depends on user text.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_validation -v
"""

import asyncio
import json
import re
import unittest
from types import SimpleNamespace
from unittest import mock

from telethon.tl.types import Chat, ChatPhotoEmpty, Updates, User

import api
import telegram_core as tc
from chip_testing import authorised_client

BAD_IDS = ("a b", "me", " 70000000000", "1_0", "7_0000000000", "\u0661\u0662", "x.me/name", "name_\n", "+70000000000", str(2 ** 70))
LIST_FIELDS = {"user_ids", "users", "include_chat_ids"}
ID_FIELDS = LIST_FIELDS | {"chat_id", "user_id", "from_user", "from_chat_id", "to_chat_id", "username"}
# Valid values for everything a route needs besides the id under test.
FILLER = {"chat_id": 1, "user_id": 1, "user_ids": [1], "users": [1], "from_chat_id": 1, "to_chat_id": 1,
          "message_id": 1, "message": "hi", "file_path": "a.txt", "new_text": "hi", "query": "q", "title": "T"}
SPEC = api.app.openapi()


def body_schema(operation):
    """Schema of the JSON body of a route; {} when there is none."""
    schema = operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
    names = re.findall(r"#/components/schemas/(\w+)", json.dumps(schema))
    return SPEC["components"]["schemas"][names[0]] if names else {}


def id_cases():
    """Every (method, path, place, field) that takes a chat or user id, read from the API's own schema."""
    for path, methods in SPEC["paths"].items():
        for method, operation in methods.items():
            for parameter in operation.get("parameters", []):
                if parameter["name"] in ID_FIELDS:
                    yield method, path, parameter["in"], parameter["name"]
            for field in body_schema(operation).get("properties", {}):
                if field in ID_FIELDS:
                    yield method, path, "body", field


class Base(unittest.TestCase):
    def setUp(self):
        self.client = mock.AsyncMock()
        self.client.flood_sleep_threshold = 60
        self.client._request_retries = 5
        t = tc.telegram
        t.client = self.client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t._last_message_time_per_chat = {}
        t.min_request_delay = 0.0
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        self.api = authorised_client(raise_server_exceptions=False)

    def assert_bad_request(self, response):
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIs(response.json().get("success"), False, response.text)
        self.assertTrue(response.json()["error"])
        self.assertEqual(self.client.mock_calls, [], "refused before any Telegram call")

    def call(self, method, path, place, field, value):
        params, body = {}, None
        if place == "body":
            body = {f: FILLER[f] for f in body_schema(SPEC["paths"][path][method]).get("required", [])}
            body[field] = [1, value] if field in LIST_FIELDS else value
        elif place == "query":
            params[field] = value
        else:
            path = path.replace("{%s}" % field, value.replace("\n", "%0A"))
        return self.api.request(method, re.sub(r"\{\w+\}", "1", path), params=params, json=body)


class InvalidIdTests(Base):
    def test_every_route_refuses_an_invalid_id(self):
        cases = list(id_cases())
        self.assertGreater(len(cases), 35)
        for method, path, place, field in cases:
            for value in BAD_IDS:
                if field == "username" and value != "a b":
                    continue  # /resolve takes a bare name, not an id
                if place == "path" and "/" in value:
                    continue  # another path
                with self.subTest(route=f"{method} {path}", field=field, value=value):
                    self.assert_bad_request(self.call(method, path, place, field, value))

    def test_modes_of_the_message_routes(self):
        for path in ("messages/1/media", "messages/1/media?v=1", "messages/1/media?v=2", "messages/1/media?transcribe=1",
                     "messages/1/media/file", "messages?format=json", "messages?format=text"):
            with self.subTest(path=path):
                self.assert_bad_request(self.api.get(f"/chats/a b/{path}"))


class OtherValidationTests(Base):
    def test_there_is_no_contact_import(self):
        """Importing phone numbers of strangers gets accounts banned."""
        body = {"phone": "+10000000000", "first_name": "x"}
        self.assertEqual(self.api.post("/contacts", json=body).status_code, 405)
        self.assertFalse(hasattr(tc.telegram, "add_contact"))

    def test_wrong_types_and_limits_have_the_same_shape(self):
        for method, path, kwargs in (
            ("post", "/messages/send", {"json": {"chat_id": None, "message": "hi"}}),
            ("post", "/messages/send", {"json": {"chat_id": 1}}),
            ("post", "/messages/send", {"content": "not json"}),
            ("post", "/messages/search", {"json": {"chat_id": 1, "query": "q", "limit": 1000}}),
            ("post", "/supergroups", {"json": {"title": "  "}}),
            ("post", "/groups/invite", {"json": {"chat_id": 1, "user_ids": []}}),
            ("post", "/tgdl/export?chat_id=1&limit=0", {}),
            ("post", "/tgdl/export?chat_id=1&limit=-1", {}),
            ("post", "/tgdl/export?chat_id=1&limit=5001", {}),
            ("get", "/chats/1/participants?offset=10001", {}),
            ("get", "/chats/1/messages/abc", {}),
            ("get", "/chats/1/messages?before_id=5", {}),
            ("get", "/chats/1/messages?format=json&limit=500", {}),
            ("post", "/folders/upsert", {"json": {"title": "ThirteenChars", "include_chat_ids": [1]}}),
        ):
            with self.subTest(path=path, **kwargs):
                self.assert_bad_request(self.api.request(method, path, **kwargs))

    def test_numbers_and_texts_telegram_cannot_take(self):
        """Refused here: an int over 32 bits made Telethon log the whole request, others became 200, 500 or 502."""
        big = 2 ** 31
        send = {"chat_id": 1, "message": "hi"}
        for method, path, kwargs in (
            ("post", "/messages/send", {"json": {**send, "reply_to": big}}),
            ("post", "/messages/send", {"json": {**send, "reply_to": -1}}),
            ("post", "/messages/send", {"json": {**send, "parse_mode": "bbcode"}}),
            ("post", "/messages/send", {"json": {**send, "message": ""}}),
            ("post", "/messages/send-file", {"json": {"chat_id": 1, "file_path": "a.txt", "reply_to": big}}),
            ("post", "/messages/send-file", {"json": {"chat_id": 1, "file_path": "a.txt", "parse_mode": "bbcode"}}),
            ("post", "/messages/forward", {"json": {"from_chat_id": 1, "to_chat_id": 1, "message_id": big}}),
            ("put", "/messages/edit", {"json": {"chat_id": 1, "message_id": big, "new_text": "x"}}),
            ("put", "/messages/edit", {"json": {"chat_id": 1, "message_id": 1, "new_text": ""}}),
            ("delete", "/messages/delete", {"json": {"chat_id": 1, "message_id": big}}),
            ("post", "/messages/react", {"json": {"chat_id": 1, "message_id": big}}),
            ("post", "/drafts/save", {"json": {**send, "reply_to": big}}),
            ("post", "/admin/ban", {"json": {"chat_id": 1, "user_id": 1, "until_date": big}}),
            ("post", "/groups", {"json": {"title": "", "users": [1]}}),
            ("post", "/groups", {"json": {"title": "  ", "users": [1]}}),
            ("post", f"/chats/1/mute?mute_until={big}", {}),
            ("post", "/chats/1/mute?mute_until=1000000000", {}),
            ("post", "/chats/1/mute?mute_until=-5", {}),
            ("get", f"/chats?page={big}", {}),
            ("get", f"/chats/1/messages?page={big}", {}),
            ("get", f"/chats/1/messages/{big}", {}),
            ("get", "/chats/1/messages/0", {}),
            ("get", f"/chats/1/messages/{big}/media", {}),
            ("get", f"/chats/1/messages/{big}/media?v=2", {}),
            ("get", f"/chats/1/messages/{big}/media/file", {}),
            ("get", f"/chats/1/messages?format=json&before_id={big}", {}),
            ("get", f"/chats/1/messages?format=json&min_id={big}", {}),
            ("get", "/poll/new-dms?since_ts=1767225600000", {}),
            ("get", "/poll/new-dms?since_ts=nan", {}),
            ("get", "/poll/new-dms?since_ts=inf", {}),
            ("get", "/poll/new-dms?since_ts=-1", {}),
        ):
            with self.subTest(route=f"{method} {path}", **kwargs):
                self.assert_bad_request(self.api.request(method, path, **kwargs))

    def test_a_broken_unicode_character_is_bad_input(self):
        for body in (r'{"chat_id": "\ud800", "message": "hi"}', r'{"chat_id": 1, "message": "\ud800"}'):
            with self.subTest(body=body):
                self.assert_bad_request(self.api.post("/messages/send", content=body.encode(),
                                                      headers={"Content-Type": "application/json"}))

    def test_values_that_stay_valid(self):
        self.client.get_entity.return_value = User(id=1, first_name="u", access_hash=1)
        self.client.get_messages.return_value = [SimpleNamespace(id=1, out=False)]
        self.client.send_message.return_value = SimpleNamespace(id=9)
        for extra in ({"parse_mode": "HTML"}, {"parse_mode": "markdown"}, {"parse_mode": ""}, {"reply_to": 0},
                      {"reply_to": 2 ** 31 - 1}):
            with self.subTest(**extra):
                tc.telegram._last_message_time_per_chat = {}
                response = self.api.post("/messages/send", json={"chat_id": "1", "message": "hi", **extra})
                self.assertTrue(response.json()["success"], response.text)
        self.assertEqual(self.client.get_entity.call_args.args, (1,))

    def test_the_answer_does_not_repeat_the_message_text(self):
        response = self.api.post("/messages/send", json={"chat_id": None, "message": "secret text"})
        self.assertNotIn("secret text", response.text)


class SuccessIsNotGuessedFromTextTests(Base):
    def test_titles_with_the_word_error(self):
        group = Chat(id=5, title="t", photo=ChatPhotoEmpty(), participants_count=1, date=None, version=1)
        self.client.get_entity.return_value = User(id=1, first_name="u", access_hash=1)
        self.client.get_messages.return_value = [SimpleNamespace(id=1, out=False)]
        self.client.return_value = Updates(updates=[], users=[], chats=[group], date=None, seq=0)
        for title in ("Error tracker", "Error: budget", "An error occurred"):
            with self.subTest(title=title):
                body = self.api.post("/groups", json={"title": title, "users": [1]}).json()
                self.assertTrue(body["success"], body)
                self.assertIn(title, body["data"])

    def test_contact_named_error(self):
        self.client.get_me.return_value = User(id=1, first_name="Error", access_hash=1)
        self.assertTrue(self.api.get("/me").json()["success"])

    def test_telegram_failures_are_still_failures(self):
        self.client.get_entity.side_effect = ValueError("no such chat")
        for method, path, kwargs in (("get", "/chats/1", {}),
                                     ("post", "/messages/send", {"json": {"chat_id": 1, "message": "hi"}})):
            self.assertFalse(self.api.request(method, path, **kwargs).json()["success"])


if __name__ == "__main__":
    unittest.main()
