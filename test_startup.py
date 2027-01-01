"""Offline tests: start without a usable session, lock and log files, work folders, /health, session generator.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_startup -v
"""

import asyncio
import contextlib
import io
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from telethon.crypto import AuthKey
from telethon.errors import AuthKeyNotFound, AuthKeyUnregisteredError, FloodWaitError, ServerError, SessionRevokedError
from telethon.sessions import StringSession

import session_string_generator as generator
import telegram_core as tc
from chip_testing import authorised_client

ROOT = Path(__file__).resolve().parent


def session_string() -> str:
    """A well-formed session string of nobody: the key is zeros."""
    session = StringSession()
    session.set_dc(2, "127.0.0.1", 443)
    session.auth_key = AuthKey(bytes(256))
    return session.save()


class TempFolder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()


class ServerStartTests(TempFolder):
    """Runs api.py itself. Every case ends before the network is touched."""

    def start(self, **env):
        token = self.root / "api-token"
        token.write_text("x" * 40)
        token.chmod(0o600)
        defaults = {"CHIP_API_TOKEN_FILE": str(token), "TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h",
                    "TELEGRAM_SESSION_STRING": "", "TELEGRAM_SESSION_NAME": str(self.root / "none"),
                    "TELEGRAM_CORE_LOCK_PATH": str(self.root / "lock"), "CHIP_OUTBOX_DIR": str(self.root / "outbox"),
                    "CHIP_EXPORT_DIR": str(self.root / "exports")}
        result = subprocess.run([sys.executable, str(ROOT / "api.py")], env={**os.environ, **defaults, **env}, cwd=ROOT,
                                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("phone", (result.stdout + result.stderr).lower(), "no interactive login")
        self.assertIn("Chip не запущен", result.stderr)
        self.assertEqual(list(self.root.glob("*.session")), [])
        return result.stderr

    def test_no_session_string(self):
        self.assertIn("./generate-session.sh", self.start())

    def test_broken_session_string(self):
        self.assertIn("./generate-session.sh", self.start(TELEGRAM_SESSION_STRING="1garbage"))

    def test_empty_keys_of_a_fresh_env_file(self):
        self.assertIn("TELEGRAM_API_ID", self.start(TELEGRAM_API_ID="", TELEGRAM_API_HASH=""))


class TelegramStartTests(TempFolder):
    def setUp(self):
        super().setUp()
        self.patch(tc, "LOCK_PATH", self.root / "lock")
        self.patch(tc, "SESSION_STRING", session_string())
        self.patch(tc, "TELEGRAM_API_ID", 1)
        self.patch(tc, "TELEGRAM_API_HASH", "h")
        self.client = mock.AsyncMock()
        self.client.is_connected = mock.Mock(return_value=True)
        self.patch(tc, "TelegramClient", mock.Mock(return_value=self.client))
        self.core = tc.TelegramCore()

    def test_revoked_session_is_an_error_not_a_login(self):
        self.client.side_effect = SessionRevokedError(request=None)
        with self.assertRaisesRegex(tc.StartError, "generate-session.sh"):
            asyncio.run(self.core.start())
        self.client.start.assert_not_called()
        self.client.disconnect.assert_awaited()
        self.client.side_effect = None
        asyncio.run(self.core.start())  # the lock was released
        self.assertTrue(self.core._started)
        asyncio.run(self.core.stop())

    def test_key_refused_while_connecting(self):
        for error in (AuthKeyUnregisteredError(request=None), AuthKeyNotFound()):
            self.client.connect.side_effect = error
            with self.subTest(error=type(error).__name__), self.assertRaisesRegex(tc.StartError, "generate-session.sh"):
                asyncio.run(self.core.start())

    def test_trouble_on_telegrams_side_is_not_a_dead_session(self):
        for error in (FloodWaitError(request=None, capture=600), ServerError(None, "INTERNAL", 500),
                      ValueError("Request was unsuccessful 6 time(s)")):
            self.client.side_effect = error
            with self.subTest(error=type(error).__name__), self.assertRaises(tc.StartError) as caught:
                asyncio.run(self.core.start())
            self.assertNotIn("generate-session.sh", str(caught.exception))
            self.assertIn("позже", str(caught.exception))

    def test_no_internet(self):
        self.client.connect.side_effect = ConnectionError("no route")
        with self.assertRaisesRegex(tc.StartError, "интернет"):
            asyncio.run(self.core.start())

    def test_second_copy_is_refused(self):
        asyncio.run(self.core.start())
        with self.assertRaisesRegex(tc.StartError, f"PID {os.getpid()}"):
            asyncio.run(tc.TelegramCore().start())
        asyncio.run(self.core.stop())


class LockAndLogTests(TempFolder):
    def test_lock_is_private_and_not_in_tmp(self):
        self.assertTrue(tc.DEFAULT_LOCK_PATH.is_relative_to(Path.home()))
        lock = self.patch(tc, "LOCK_PATH", self.root / "conf" / "lock")
        lock.parent.mkdir()
        lock.write_text("1")  # left by a crash; PID 1 is always alive
        lock.chmod(0o644)
        tc._acquire_lock()
        self.addCleanup(tc._release_lock)
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
        self.assertEqual(lock.read_text(), str(os.getpid()))

    def test_planted_symlink_is_not_followed(self):
        victim = self.root / "victim"
        victim.write_text("important")
        lock = self.patch(tc, "LOCK_PATH", self.root / "lock")
        lock.symlink_to(victim)
        with self.assertRaises(tc.StartError):
            tc._acquire_lock()
        self.assertEqual(victim.read_text(), "important")

    def test_log_is_private(self):
        log = self.root / "chip.log"
        log.write_text("old\n")
        log.chmod(0o644)
        handler = tc._private_log_handler(log)
        handler.close()
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(log.read_text(), "old\n")
        fresh = self.root / "new.log"
        tc._private_log_handler(fresh).close()
        self.assertEqual(fresh.stat().st_mode & 0o777, 0o600)

    def test_no_queries_titles_or_phones_in_the_log(self):
        private = ValueError('Cannot find any entity corresponding to "private words 70000000000"')
        client = mock.AsyncMock(side_effect=private)
        client.flood_sleep_threshold, client._request_retries = 60, 5
        client.get_entity.side_effect = client.iter_messages.side_effect = private
        t = tc.telegram
        for name, value in (("client", client), ("min_request_delay", 0.0), ("_last_request_time", None),
                            ("_rate_lock", asyncio.Lock())):
            self.patch(t, name, value)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        tc.logger.addHandler(handler)
        self.addCleanup(tc.logger.removeHandler, handler)
        api = authorised_client()
        api.post("/messages/search", json={"chat_id": 1, "query": "private words"})
        api.get("/contacts/search", params={"query": "private words"})
        api.post("/supergroups", json={"title": "private words"})
        api.get("/chats/%2B70000000000")
        api.get("/resolve/70000000000")
        text = stream.getvalue()
        self.assertIn("search_messages", text)
        self.assertIn("chat_id=1", text)
        self.assertIn("ValueError", text)
        self.assertIn("telegram_core.py", text, "the place of the error is kept")
        self.assertNotIn("private words", text)
        self.assertNotIn("70000000000", text)

    def test_telethon_does_not_log_requests(self):
        """It logs the whole request, message text included, when a value cannot be packed."""
        self.assertFalse(logging.getLogger("telethon.client.users").isEnabledFor(logging.ERROR))
        self.assertFalse(logging.getLogger("telethon.network.mtprotosender").isEnabledFor(logging.ERROR))


class FolderSettingsTests(TempFolder):
    def test_folders_do_not_depend_on_the_current_directory(self):
        code = "import telegram_core as tc; print(tc.OUTBOX_DIR, tc.EXPORT_DIR, tc.MEDIA_CACHE_DIR, sep='\\n')"
        env = {**os.environ, "PYTHONPATH": str(ROOT), "HOME": str(self.root), "CHIP_OUTBOX_DIR": "my-outbox",
               "CHIP_EXPORT_DIR": "~/my-exports", "CHIP_MEDIA_CACHE_DIR": ""}
        result = subprocess.run([sys.executable, "-c", code], env=env, cwd=self.root, capture_output=True, text=True,
                                timeout=60, check=True)
        self.assertEqual(result.stdout.split("\n")[:3],
                         [str(ROOT / "my-outbox"), str(self.root / "my-exports"), str(ROOT / "media-cache")])


class HealthTests(TempFolder):
    def setUp(self):
        super().setUp()
        self.client = mock.AsyncMock()
        self.client.is_connected = mock.Mock(return_value=True)
        t = tc.telegram
        for name, value in (("client", self.client), ("_started", True), ("_last_request_time", None),
                            ("_rate_lock", asyncio.Lock()), ("_authorized", None), ("_authorized_checked_at", None)):
            self.patch(t, name, value)
        self.api = authorised_client()

    def health(self):
        body = self.api.get("/health").json()
        self.assertEqual(body["status"], "ok")
        return body["telegram_connected"], body["telegram_authorized"]

    def test_working_connection(self):
        self.assertEqual([self.health() for _ in range(3)], [(True, True)] * 3)
        self.assertEqual(self.client.await_count, 1, "Telegram is asked at most once a minute")

    def test_revoked_session(self):
        for error in (AuthKeyUnregisteredError(request=None), AuthKeyNotFound()):
            self.client.side_effect = error
            tc.telegram._authorized_checked_at = None
            self.assertEqual(self.health(), (True, False))

    def test_lost_connection(self):
        self.client.is_connected.return_value = False
        self.assertEqual(self.health(), (False, None))
        self.assertEqual(self.client.await_count, 0)

    def test_no_answer_is_unknown(self):
        for error in (ConnectionError("x"), FloodWaitError(request=None, capture=5)):
            self.client.side_effect = error
            tc.telegram._authorized_checked_at = None
            self.assertEqual(self.health(), (True, None))


class SessionGeneratorTests(TempFolder):
    def run_generator(self, answers):
        env_file = self.root / ".env"
        self.patch(generator, "ENV_PATH", env_file)
        self.patch(generator, "generate_session", mock.AsyncMock(return_value="SESSION-SECRET"))
        output = io.StringIO()
        keys = {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h"}
        with mock.patch.dict(os.environ, keys), mock.patch("builtins.input", side_effect=answers) as asked, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            generator.main()
        self.assertNotIn("SESSION-SECRET", output.getvalue() + str(asked.call_args_list))
        return env_file

    def test_string_is_saved_and_never_printed(self):
        env_file = self.root / ".env"
        env_file.write_text("TELEGRAM_API_ID=1\nTELEGRAM_SESSION_STRING=\nGROQ_API_KEY=k\n")
        env_file.chmod(0o644)
        self.run_generator(["+10000000000"])
        self.assertEqual(env_file.read_text(),
                         "TELEGRAM_API_ID=1\nTELEGRAM_SESSION_STRING=SESSION-SECRET\nGROQ_API_KEY=k\n")
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.root.iterdir()], [".env"])

    def test_existing_session_is_replaced_only_on_request(self):
        env_file = self.root / ".env"
        for answers, saved in ((["n"], "old"), (["y", "+10000000000"], "SESSION-SECRET")):
            env_file.write_text("TELEGRAM_SESSION_STRING=old\n")
            self.run_generator(answers)
            self.assertEqual(env_file.read_text(), f"TELEGRAM_SESSION_STRING={saved}\n")

    def test_scripts_have_no_print_of_the_string(self):
        for name in ("session_string_generator.py", "generate-session.sh"):
            self.assertIsNone(re.search(r"(?:print|echo)[^\n]*(?:\{session_string\}|\$TELEGRAM_SESSION)",
                                        (ROOT / name).read_text(encoding="utf-8")), name)


if __name__ == "__main__":
    unittest.main()
