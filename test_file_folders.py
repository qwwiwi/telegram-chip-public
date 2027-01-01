"""Offline tests: files leave only from the outbox folder, exports and downloads land only in the export folder.

Fake Telethon client, no real Telegram calls. Run: .venv/bin/python -m unittest test_file_folders -v
"""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from telethon.tl.types import (
    Document,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    MessageMediaDocument,
    User,
)

import telegram_core as tc
from chip_testing import authorised_client


class FakeClient:
    flood_sleep_threshold = 60
    _request_retries = 5

    def __init__(self):
        self.calls = 0
        self.sent = []
        self.download_args = []
        self.writes_to = None  # a download that ignores the path it was given
        self.set_document(DocumentAttributeFilename("a.txt"))

    def set_document(self, *attributes):
        doc = Document(id=1, access_hash=1, file_reference=b"", date=datetime(2026, 1, 1), mime_type="text/plain",
                       size=4, dc_id=2, attributes=list(attributes))
        self.message = SimpleNamespace(id=7, out=False, date=datetime(2026, 1, 1, tzinfo=timezone.utc), message="hi",
                                       sender_id=1, reply_to=None, file=None, media=MessageMediaDocument(document=doc))

    async def get_entity(self, cid):
        self.calls += 1
        return User(id=1, first_name="u", access_hash=1)

    async def get_messages(self, entity, limit=None, offset_id=0, ids=None):
        return self.message if ids else [self.message]

    async def iter_messages(self, entity):
        yield self.message

    async def send_file(self, entity, path, caption=None, reply_to=None, parse_mode=None):
        self.sent.append(path)
        return SimpleNamespace(id=101)

    async def download_media(self, message, file):
        self.download_args.append(file)
        target = file
        if os.path.isdir(file) or file.endswith("/"):  # the worst case: the sender's name is joined as it is
            attribute = message.media.document.attributes[0]
            target = os.path.join(file, getattr(attribute, "file_name", None) or attribute.performer)
        target = str(self.writes_to or target)
        Path(target).write_bytes(b"data")
        return target


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.outbox = self.root / "outbox"
        self.exports = self.root / "exports"
        self.outbox.mkdir()
        self.exports.mkdir()
        self.secret = self.root / "secret.env"
        self.secret.write_text("TOKEN=x")
        for name, value in (("OUTBOX_DIR", self.outbox), ("EXPORT_DIR", self.exports)):
            patcher = mock.patch.object(tc, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = FakeClient()
        t = tc.telegram
        t.client = self.client
        t._started = True
        t._last_request_time = None
        t._rate_lock = asyncio.Lock()
        t._media_semaphore = asyncio.Semaphore(2)
        t._media_locks = {}
        t._last_message_time_per_chat = {}
        t.min_request_delay = 0.0
        self.addCleanup(setattr, t, "min_request_delay", 0.2)
        self.api = authorised_client()

    def refused(self, response):
        self.assertEqual(response.status_code, 403, response.text)
        self.assertFalse(response.json().get("success", False))
        self.assertEqual(self.client.calls, 0, "refused before any Telegram call")


class OutboxTests(Base):
    def send(self, path):
        return self.api.post("/messages/send-file", json={"chat_id": 1, "file_path": str(path)})

    def test_outside_paths_are_refused(self):
        (self.root / "outbox-old").mkdir()
        (self.root / "outbox-old" / "a.txt").write_text("x")
        for path in (self.secret, "../secret.env", self.outbox / ".." / "secret.env",
                     self.root / "outbox-old" / "a.txt", "sub/../a.txt", self.outbox, "", "bad\x00name"):
            with self.subTest(path=str(path)):
                self.refused(self.send(path))
        self.assertEqual(self.client.sent, [])

    def test_symlinks_out_of_the_outbox_are_refused(self):
        (self.outbox / "innocent.txt").symlink_to(self.secret)
        (self.outbox / "dir").symlink_to(self.root)
        (self.outbox / "loop").symlink_to(self.outbox / "loop")
        for path in ("innocent.txt", "dir/secret.env", "loop"):
            with self.subTest(path=path):
                response = self.send(path)
                self.assertFalse(response.json()["success"])
                self.assertEqual(self.client.sent, [])

    def test_file_inside_outbox_is_sent(self):
        (self.outbox / "sub").mkdir()
        target = self.outbox / "sub" / "a.txt"
        target.write_text("x")
        for path in ("sub/a.txt", target):
            tc.telegram._last_message_time_per_chat = {}
            self.assertTrue(self.send(path).json()["success"])
        self.assertEqual(self.client.sent, [str(target)] * 2)

    def test_missing_file_is_bad_input(self):
        response = self.send("nope.txt")
        self.assertEqual(response.status_code, 400)
        self.assertIs(response.json()["success"], False)
        self.assertIn("file not found", response.json()["error"])

    def test_outbox_that_contains_the_chip_is_refused(self):
        for folder in (tc.SKILL_DIR, tc.SKILL_DIR.parent):
            with mock.patch.object(tc, "OUTBOX_DIR", folder):
                self.refused(self.send(tc.SKILL_DIR / "README.md"))


class ExportTests(Base):
    def export(self, **params):
        return self.api.post("/tgdl/export", params={"chat_id": "1", **params})

    def test_outside_paths_are_refused(self):
        (self.exports / "link").symlink_to(self.root)
        for path in (self.root / "x.json", "../x.json", self.exports / ".." / "x.json", "link/x.json", self.exports):
            with self.subTest(path=str(path)):
                self.refused(self.export(out_path=str(path)))
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["exports", "outbox", "secret.env"])

    def test_planted_tmp_symlink_is_not_followed(self):
        (self.exports / "x.json.tmp").symlink_to(self.secret)
        self.assertTrue(self.export(out_path="x.json").json()["success"])
        self.assertEqual(self.secret.read_text(), "TOKEN=x")

    def test_export_inside_folder_is_private(self):
        for params, name in (({}, "1.json"), ({"out_path": "new/x.json"}, "new/x.json")):
            body = self.export(**params).json()
            self.assertTrue(body["success"], body)
            target = self.exports / name
            self.assertEqual(json.loads(body["data"])["path"], str(target))
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))[0]["id"], 7)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)


class DownloadPathTests(Base):
    """output_path of a media download: another person's file must not land outside the export folder."""

    def test_outside_paths_are_refused(self):
        for path in (str(self.root / "x.txt"), "../x.txt", str(self.root) + "/"):
            with self.subTest(path=path):
                self.refused(self.api.get("/chats/1/messages/7/media", params={"output_path": path, "v": 2}))
                self.refused(self.api.get("/chats/1/messages/7/media", params={"output_path": path}))
        self.assertEqual(self.client.calls, 0)

    def test_inside_paths_work(self):
        for path, name in (("x.txt", "x.txt"), ("new/", "new/a.txt"), (str(self.exports) + "/", "a.txt")):
            data = json.loads(self.api.get("/chats/1/messages/7/media", params={"output_path": path}).json()["data"])
            self.assertTrue(data["success"], data)
            self.assertEqual(data["path"], str(self.exports / name))

    def download(self, path, **params):
        return self.api.get("/chats/1/messages/7/media", params={"output_path": path, "v": 2, **params})

    def files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())

    def test_hostile_names_stay_inside_the_folder(self):
        """The sender chooses the file name; the chip builds its own from it."""
        (self.exports / "existing").mkdir()
        for name, saved in (
            ("../../evil.txt", "evil.txt"), ("/etc/evil.txt", "evil.txt"), ("..\\..\\evil.txt", "evil.txt"),
            (str(self.root / "evil.txt"), "evil.txt"), (".zshrc", "zshrc.txt"), ("..", "7.txt"), ("../", "7.txt"),
            ("", "7.txt"), ("a\x00b\n.txt", "a_b_.txt"), ("-rf.txt", "rf.txt"), ("txt.\u202eexe", "txt._exe"),
            ("$(id);`id`.txt", "__id___id_.txt"), ("Договор 1.txt", "Договор 1.txt"), ("я" * 300 + ".txt", None),
        ):
            for folder in ("in/", "existing", str(self.exports) + "/"):
                with self.subTest(name=name[:20], folder=folder):
                    self.client.set_document(DocumentAttributeFilename(name))
                    response = self.download(folder)
                    self.assertEqual(response.status_code, 200, response.text)
                    path = Path(json.loads(response.json()["data"])["path"])
                    self.assertEqual(path.parent, (self.exports / folder).resolve())
                    self.assertEqual(path.name, saved or path.name)
                    self.assertFalse(os.path.isdir(self.client.download_args[-1]), "Telethon never names the file")
                    self.assertEqual(self.files(), [str(path.relative_to(self.root)), "secret.env"])
                    path.unlink()

    def test_hostile_audio_tags(self):
        self.client.set_document(DocumentAttributeAudio(duration=1, performer="../../evil", title="x"))
        response = self.download("in/")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.files(), ["exports/in/7.txt", "secret.env"])

    def test_a_file_that_landed_outside_is_removed_and_refused(self):
        self.client.writes_to = self.root / "escaped.txt"
        for path in ("x.txt", "in/"):
            for version in (1, 2):
                with self.subTest(path=path, version=version):
                    response = self.download(path, v=version)
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertFalse(response.json()["success"])
                    self.assertEqual(self.files(), ["secret.env"])

    def test_the_default_cache_is_checked_too(self):
        self.client.writes_to = self.root / "escaped.txt"
        with mock.patch.object(tc, "MEDIA_CACHE_DIR", self.root / "cache"):
            self.assertEqual(self.api.get("/chats/1/messages/7/media").status_code, 403)
        self.assertEqual(self.files(), ["secret.env"])

    def test_the_sender_cannot_overwrite_an_earlier_export(self):
        (self.exports / "1.json").write_text("mine")
        self.client.set_document(DocumentAttributeFilename("1.json"))
        data = json.loads(self.download(str(self.exports) + "/").json()["data"])
        self.assertEqual(Path(data["path"]).name, "1-2.json")
        self.assertEqual((self.exports / "1.json").read_text(), "mine")

    def test_a_planted_symlink_is_not_written_through(self):
        (self.exports / "a.txt").symlink_to(self.secret)
        self.assertEqual(self.download(str(self.exports) + "/").status_code, 200)
        self.assertEqual(self.secret.read_text(), "TOKEN=x")


if __name__ == "__main__":
    unittest.main()
