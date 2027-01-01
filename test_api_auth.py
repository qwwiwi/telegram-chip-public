"""Offline tests for the API token and the Host check (no Telegram, no network).

Run: .venv/bin/python -m unittest test_api_auth -v
"""

import asyncio
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

import api
from chip_testing import BASE_URL, TEST_TOKEN, authorised_client

ROOT = Path(__file__).resolve().parent


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.api = authorised_client()
        self.anonymous = TestClient(api.app, base_url=BASE_URL)
        patcher = mock.patch.object(api.telegram, "get_me", mock.AsyncMock(return_value='{"id": 1}'))
        self.get_me = patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_route_except_health_needs_the_token(self):
        checked = 0
        for path, methods in api.app.openapi()["paths"].items():
            for method in methods:
                if path == "/health":
                    continue
                with self.subTest(method=method, path=path):
                    response = self.anonymous.request(method, path.replace("{", "").replace("}", ""))
                    self.assertEqual(response.status_code, 401)
                checked += 1
        self.assertGreater(checked, 40)
        for path in ("/docs", "/openapi.json", "/health/", "/nope"):
            self.assertEqual(self.anonymous.get(path, follow_redirects=False).status_code, 401, path)

    def test_refusal_keeps_the_legacy_shape(self):
        response = self.anonymous.get("/me")
        self.assertEqual(response.headers["www-authenticate"], "Bearer")
        body = response.json()
        self.assertEqual((body["success"], body["data"]), (False, None))
        self.assertIn("create_token.py", body["error"])
        self.get_me.assert_not_called()

    def test_wrong_tokens(self):
        for value in ("", "Bearer", "Bearer ", TEST_TOKEN, f"Basic {TEST_TOKEN}", f"Bearer {TEST_TOKEN}x",
                      f"Bearer {TEST_TOKEN[:-1]}", "Bearer \u00e9".encode("latin-1")):
            with self.subTest(value=value):
                self.assertEqual(self.anonymous.get("/me", headers={"Authorization": value}).status_code, 401)
        self.get_me.assert_not_called()

    def test_right_token(self):
        self.assertEqual(self.api.get("/me").json()["data"], '{"id": 1}')

    def test_server_without_a_loaded_token_refuses_everything(self):
        with mock.patch.object(api.app.state, "api_token", None):
            for value in ("Bearer ", "Bearer None", f"Bearer {TEST_TOKEN}"):
                self.assertEqual(self.anonymous.get("/me", headers={"Authorization": value}).status_code, 401)

    def test_health_is_open(self):
        with mock.patch.object(api.telegram, "client", None):
            self.assertEqual(self.anonymous.get("/health").json(),
                             {"status": "ok", "telegram_connected": False, "telegram_authorized": None})

    def test_foreign_host_is_refused_even_with_the_token(self):
        for host in ("evil.example", "127.0.0.1.evil.example", "localhost.evil.example:8080", "", "127.0.0.1:8080@evil"):
            for path in ("/me", "/health"):
                with self.subTest(host=host, path=path):
                    self.assertEqual(self.api.get(path, headers={"Host": host}).status_code, 400)
        self.get_me.assert_not_called()

    def test_local_hosts_on_any_port(self):
        for host in ("127.0.0.1", "127.0.0.1:18080", "localhost:8080", "LOCALHOST", "[::1]:8080"):
            self.assertEqual(self.api.get("/me", headers={"Host": host}).status_code, 200, host)


class TokenFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "conf" / "api-token"
        # Empty keys and a private lock: even a server that wrongly starts never reaches Telegram.
        self.env = {**os.environ, "CHIP_API_TOKEN_FILE": str(self.file), "TELEGRAM_API_ID": "0",
                    "TELEGRAM_API_HASH": "", "TELEGRAM_SESSION_STRING": "",
                    "TELEGRAM_CORE_LOCK_PATH": str(Path(tmp.name) / "lock")}

    def run_script(self, name, *args):
        return subprocess.run([sys.executable, str(ROOT / name), *args], env=self.env, cwd=ROOT,
                              capture_output=True, text=True, timeout=60)

    def assert_refuses_to_start(self, hint):
        # Port and Telegram are never reached: the token is checked first.
        result = self.run_script("api.py")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(hint, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_server_refuses_to_start_without_a_token(self):
        result = self.assert_refuses_to_start("create_token.py")
        self.assertIn("не запущен", result.stderr)

    def test_server_refuses_a_token_file_others_can_read(self):
        self.run_script("create_token.py")
        self.file.chmod(0o644)
        self.assert_refuses_to_start("chmod 600")

    def test_server_refuses_a_short_token(self):
        self.file.parent.mkdir()
        self.file.write_text("123\n")
        self.file.chmod(0o600)
        self.assert_refuses_to_start("create_token.py --force")

    def test_lifespan_refuses_before_telegram_starts(self):
        async def start() -> None:
            async with api.lifespan(api.app):
                self.fail("must not start")

        with mock.patch.dict(os.environ, self.env), mock.patch.object(api.telegram, "start") as started:
            with self.assertRaises(api.TokenError):
                asyncio.run(start())
            started.assert_not_called()

    def test_server_is_local_stops_quickly_and_makes_the_folders(self):
        """The README promises: no access from outside, a stopped chip sends nothing, outbox/ exists."""
        self.run_script("create_token.py")
        folders = [self.file.parent / "outbox", self.file.parent / "exports"]

        async def start_and_stop() -> None:
            async with api.lifespan(api.app):
                pass

        with mock.patch.dict(os.environ, self.env), \
                mock.patch("uvicorn.Server", return_value=mock.Mock(serve=mock.AsyncMock(), started=True)) as server, \
                mock.patch.object(api.telegram, "start"), mock.patch.object(api.telegram, "stop"), \
                mock.patch.multiple("telegram_core", OUTBOX_DIR=folders[0], EXPORT_DIR=folders[1]):
            runpy.run_path(str(ROOT / "api.py"), run_name="__main__")
            asyncio.run(start_and_stop())
        config = server.call_args.args[0]
        self.assertEqual(config.host, "127.0.0.1")
        self.assertLessEqual(config.timeout_graceful_shutdown, 10)
        self.assertFalse(config.access_log, "request lines contain search queries")
        self.assertEqual([oct(f.stat().st_mode & 0o777) for f in folders if f.exists()], ["0o700"] * 2)

    def test_create_token(self):
        first = self.run_script("create_token.py")
        self.assertEqual(first.returncode, 0, first.stderr)
        token = self.file.read_text().strip()
        self.assertGreaterEqual(len(token), 32)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(token, first.stdout + first.stderr)
        self.run_script("create_token.py")
        self.assertEqual(self.file.read_text().strip(), token, "a second run keeps the token")
        self.run_script("create_token.py", "--force")
        self.assertNotEqual(self.file.read_text().strip(), token)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.file.parent.iterdir()], ["api-token"])


class ClientLibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "api-token"
        self.file.write_text(TEST_TOKEN + "\n")
        self.file.chmod(0o600)
        patcher = mock.patch.dict(os.environ, {"CHIP_API_TOKEN_FILE": str(self.file)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, status, body):
        from telegram_client import TelegramClient
        self.requests = []

        def answer(request):
            self.requests.append(request)
            return httpx.Response(status, json=body)

        client = TelegramClient(min_request_delay=0)
        client._client = httpx.Client(transport=httpx.MockTransport(answer), headers=client._client.headers)
        self.addCleanup(client.close)
        return client

    def test_token_is_sent(self):
        self.assertEqual(self.client(200, {"success": True, "data": '{"id": 1}'}).get_me(), {"id": 1})
        self.assertEqual(self.requests[0].headers["authorization"], f"Bearer {TEST_TOKEN}")

    def test_chat_id_reaches_the_request_body(self):
        client = self.client(200, {"success": True, "data": "ok"})
        client.send_message(1, "hi")
        client.search_messages(1, "q")
        client.forward_message(3, 1, 9)
        bodies = [json.loads(request.content) for request in self.requests]
        self.assertEqual(bodies[0], {"chat_id": 1, "message": "hi"})
        self.assertEqual(bodies[1]["chat_id"], 1)
        self.assertEqual(bodies[2], {"from_chat_id": 3, "to_chat_id": 1, "message_id": 9})

    def test_refusal_is_reported_once_and_not_retried(self):
        from telegram_client import TelegramClientError
        for status in (401, 403):
            client = self.client(status, {"success": False, "data": None, "error": "отказ"})
            with self.assertRaisesRegex(TelegramClientError, "отказ"):
                client.send_message(1, "hi")
            self.assertEqual(len(self.requests), 1)

    def test_a_message_is_not_sent_again_after_a_timeout(self):
        """The first attempt may have reached the person; reads are still repeated."""
        client = self.client(200, {})
        calls = []

        def timeout(request):
            calls.append(request.method)
            raise httpx.ReadTimeout("slow")

        client._client = httpx.Client(transport=httpx.MockTransport(timeout))
        with mock.patch("telegram_client.time.sleep"):
            for call in (lambda: client.send_message(1, "hi"), client.get_me):
                with self.assertRaises(httpx.ReadTimeout):
                    call()
        self.assertEqual(calls, ["POST"] + ["GET"] * 4)

    def test_missing_token_has_a_clear_message(self):
        from telegram_client import TelegramClient, TelegramClientError
        self.file.unlink()
        with self.assertRaisesRegex(TelegramClientError, "create_token.py"):
            TelegramClient()


if __name__ == "__main__":
    unittest.main()
