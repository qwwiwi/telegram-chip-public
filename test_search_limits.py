"""Offline tests: search goes through the shared limiter, has a size limit and reports FloodWait.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_search_limits -v
"""

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.errors import FloodWaitError
from telethon.tl.types import User

import telegram_core as tc
from chip_testing import authorised_client

DELAY = 0.05


class FakeClient:
    def __init__(self):
        self.stamps = []
        self.error = None

    def _hit(self):
        self.stamps.append(asyncio.get_running_loop().time())
        if self.error:
            raise self.error

    async def get_entity(self, cid):
        self._hit()
        return User(id=int(cid), first_name="u", access_hash=1)

    async def get_messages(self, entity, limit, search, from_user):
        self._hit()
        return [SimpleNamespace(id=1, date=datetime(2026, 1, 1, tzinfo=timezone.utc), message="q", from_id=None,
                                media=None, entities=None)]

    async def __call__(self, request):
        self._hit()
        return SimpleNamespace(users=[User(id=1, first_name="u", access_hash=1)])


class SearchLimitTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        t = tc.telegram
        t.client = self.client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t.min_request_delay = DELAY
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        self.api = authorised_client()

    def search(self, **extra):
        return self.api.post("/messages/search", json={"chat_id": 1, "query": "q", **extra})

    def test_every_telegram_call_of_parallel_searches_is_spaced(self):
        async def run():
            await asyncio.gather(*[tc.telegram.search_messages(1, "q", from_user=2) for _ in range(3)],
                                 tc.telegram.search_contacts("q"))
        asyncio.run(run())
        stamps = self.client.stamps
        self.assertEqual(len(stamps), 10)
        self.assertGreaterEqual(min(b - a for a, b in zip(stamps, stamps[1:])), DELAY * 0.9)

    def test_limit_and_query_are_bounded(self):
        for extra in ({"limit": 101}, {"limit": 0}, {"limit": -5}, {"query": ""}):
            self.assertEqual(self.search(**extra).status_code, 400, extra)
        self.assertEqual(self.client.stamps, [])
        self.assertTrue(self.search(limit=100).json()["success"])

    def test_flood_wait_says_how_long_to_stop(self):
        self.client.error = FloodWaitError(request=None, capture=300)
        for response in (self.search(), self.api.get("/contacts/search", params={"query": "q"})):
            self.assertFalse(response.json()["success"])
            self.assertIn("FloodWait 300s", response.json()["error"])


if __name__ == "__main__":
    unittest.main()
