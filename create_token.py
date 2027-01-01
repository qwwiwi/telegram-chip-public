#!/usr/bin/env python3
"""Create the API token file (0600). The token itself is never printed.

Usage: .venv/bin/python create_token.py [--force]
"""

import argparse
import os
import secrets
import sys
from pathlib import Path

from dotenv import load_dotenv

from api_auth import token_file


def write_token(path: Path) -> None:
    """Write a new random token; the file is private from the moment it appears."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(4)}")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            file.write(secrets.token_urlsafe(32) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Создать токен доступа к API telegram-chip")
    parser.add_argument("--force", action="store_true", help="заменить существующий токен новым")
    args = parser.parse_args()
    load_dotenv()
    path = token_file()
    if path.exists() and not args.force:
        sys.stdout.write(f"Токен уже есть: {path}\nЗаменить новым: .venv/bin/python create_token.py --force\n")
        return
    write_token(path)
    sys.stdout.write(f"Токен создан: {path}\nЕсли chip уже запущен, перезапустите его.\n")


if __name__ == "__main__":
    main()
