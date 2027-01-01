"""Offline test: every link and every «file → section» reference in the documentation opens.

Run: .venv/bin/python -m unittest test_docs -v
"""

import importlib.metadata
import os
import plistlib
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOCS = sorted(ROOT.glob("*.md"))
LINK = re.compile(r"\]\((?!https?://)([^)\s#]*)(?:#([^)\s]+))?\)")
SECTION = re.compile(r"`([\w.-]+\.md)`(?: →|, раздел) [«\"]([^»\"]+)[»\"]")
OWN_SECTION = re.compile(r"(?:see|as in) «([^»]+)»")


def headings(path: Path) -> list[str]:
    text = re.sub(r"^```.*?^```", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE | re.DOTALL)
    return re.findall(r"^#+ (.+)$", text, re.MULTILINE)


def anchor(heading: str) -> str:
    """Anchor GitHub gives to a heading."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


class DocsTests(unittest.TestCase):
    def test_links_open(self):
        for doc in DOCS:
            for target, fragment in LINK.findall(doc.read_text(encoding="utf-8")):
                with self.subTest(doc=doc.name, link=f"{target}#{fragment}"):
                    path = ROOT / target if target else doc
                    self.assertTrue(path.exists())
                    if fragment:
                        self.assertIn(fragment, [anchor(h) for h in headings(path)])

    def test_mentioned_sections_exist(self):
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            mentions = SECTION.findall(text) + [(doc.name, name) for name in OWN_SECTION.findall(text)]
            for target, section in mentions:
                with self.subTest(doc=doc.name, target=target, section=section):
                    self.assertTrue(any(h.startswith(section) for h in headings(ROOT / target)))

    def test_telethon_is_pinned_and_tested(self):
        """One exact version in both files, and the suite runs on it."""
        pins = [re.findall(r"telethon([^\"\n,]*)", (ROOT / name).read_text(encoding="utf-8"))
                for name in ("requirements.txt", "pyproject.toml")]
        expected = [f"=={importlib.metadata.version('telethon')}"]
        self.assertEqual(pins, [expected, expected])

    def test_the_token_never_gets_into_process_arguments(self):
        """Runs every documented curl call with a fake curl: `ps` shows arguments to other users."""
        calls = 0
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            blocks = re.findall(r"^```bash\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
            setup = next((b for b in blocks if "api-token" in b and "127.0.0.1" in b), "").split("\n")[0]
            snippets = [b for b in blocks if "curl" in b] + re.findall(r"`([^`\n]*curl [^`\n]+)`", text)
            with self.subTest(doc=doc.name), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                token_file = home / ".config/telegram-chip/api-token"
                token_file.parent.mkdir(parents=True)
                token_file.write_text("SECRET-TOKEN\n")
                fake = home / "curl"
                fake.write_text('#!/bin/sh\necho "ARGS $*"\ncase "$*" in *"-H @-"*) sed "s/^/STDIN /";; esac\n')
                fake.chmod(0o700)
                for snippet in snippets:
                    output = subprocess.run(
                        ["bash", "-euc", f"{setup}\n{snippet}"], cwd=tmp, check=True, capture_output=True, text=True,
                        timeout=30, env={"HOME": tmp, "PATH": f"{tmp}:/usr/bin:/bin"}).stdout
                    arguments = [line for line in output.splitlines() if line.startswith("ARGS")]
                    self.assertTrue(arguments, snippet)
                    self.assertNotIn("SECRET-TOKEN", "\n".join(arguments), snippet)
                    if "auth |" in snippet:
                        self.assertIn("STDIN Authorization: Bearer SECRET-TOKEN", output, snippet)
                        calls += 1
        self.assertGreaterEqual(calls, 5)

    def test_examples_do_not_build_the_header_in_a_command(self):
        for path in [*DOCS, *ROOT.glob("*.sh"), *ROOT.glob("examples/*")]:
            if path.is_file():
                found = re.search(r"(?:-H|--header)[ =]?[\"']?(?:\$AUTH|Authorization)", path.read_text(encoding="utf-8"))
                self.assertIsNone(found, path.name)

    def test_autostart_commands_write_valid_files(self):
        """Runs the README blocks with a temporary HOME, without the commands that start the service."""
        blocks = re.findall(r"^```bash\n(.*?)^```", (ROOT / "README.md").read_text(encoding="utf-8"),
                            re.MULTILINE | re.DOTALL)
        blocks = [b for b in blocks if "<<EOF" in b]
        self.assertEqual(len(blocks), 2)
        script = re.sub(r"^(?:launchctl|systemctl|loginctl) .*$", "", "\n".join(blocks), flags=re.MULTILINE)
        with tempfile.TemporaryDirectory() as home:
            subprocess.run(["bash", "-euc", script], cwd=ROOT, env={**os.environ, "HOME": home}, check=True, timeout=30)
            plist = plistlib.loads((Path(home) / "Library/LaunchAgents/telegram-chip.plist").read_bytes())
            unit = (Path(home) / ".config/systemd/user/telegram-chip.service").read_text(encoding="utf-8")
        command = [str(ROOT / ".venv/bin/python"), str(ROOT / "api.py")]
        self.assertEqual(plist["ProgramArguments"], command)
        self.assertEqual(plist["WorkingDirectory"], str(ROOT))
        self.assertIn(f"ExecStart={' '.join(command)}\n", unit)


if __name__ == "__main__":
    unittest.main()
