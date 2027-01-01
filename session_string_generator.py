#!/usr/bin/env python3
"""
Telegram Session String Generator (async-safe).

Generates TELEGRAM_SESSION_STRING for telegram-chip using Telethon.
Works on newer Python versions where telethon.sync may fail without
an implicit event loop.
"""

import asyncio
import getpass
import os
import secrets
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession


ENV_PATH = Path(__file__).resolve().parent / ".env"
SESSION_KEY = "TELEGRAM_SESSION_STRING="


def load_config() -> tuple[int, str]:
    load_dotenv(ENV_PATH)
    api_id_raw = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id_raw or not api_hash:
        print("Error: TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env")
        sys.exit(1)

    try:
        api_id = int(api_id_raw)
    except ValueError:
        print("Error: TELEGRAM_API_ID must be an integer")
        sys.exit(1)

    return api_id, api_hash


async def generate_session(api_id: int, api_hash: str, phone: str) -> str:
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()

    try:
        if not await client.is_user_authorized():
            await client.send_code_request(phone)
            code = input("Enter login code from Telegram: ").strip()

            try:
                await client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                password = getpass.getpass("Enter 2FA password: ")
                await client.sign_in(password=password)

        return client.session.save()
    finally:
        await client.disconnect()


def has_session(env_path: Path) -> bool:
    """True if the file already holds a non-empty session string."""
    if not env_path.exists():
        return False
    return any(line.startswith(SESSION_KEY) and line[len(SESSION_KEY):].strip()
               for line in env_path.read_text(encoding="utf-8").splitlines())


def upsert_env_session(session_string: str, env_path: Path) -> None:
    """Write the session string into the .env file; the file is private (0600) from the moment it appears."""
    env_path = env_path.resolve()
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    new_line = f"{SESSION_KEY}{session_string}"
    for i, line in enumerate(lines):
        if line.startswith(SESSION_KEY):
            lines[i] = new_line
            break
    else:
        lines.append(new_line)

    tmp = env_path.with_name(f"{env_path.name}.tmp-{secrets.token_hex(4)}")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
        os.replace(tmp, env_path)
    finally:
        tmp.unlink(missing_ok=True)


def main() -> None:
    api_id, api_hash = load_config()

    print("\n----- Telegram Session String Generator -----\n")
    if has_session(ENV_PATH):
        choice = input("В .env уже есть строка сессии. Заменить её новой? (y/N): ").strip().lower()
        if choice != "y":
            print("Оставлена прежняя строка сессии.")
            return
    print("Enter phone number in international format, e.g. +<country_code><number>")
    phone = input("Phone: ").strip()
    if not phone:
        print("Error: phone number is required")
        sys.exit(1)

    try:
        session_string = asyncio.run(generate_session(api_id, api_hash, phone))
    except Exception as e:
        print(f"\nError: {e}")
        print("Failed to generate session string. Please try again.")
        sys.exit(1)

    print("\nAuthentication successful!")
    upsert_env_session(session_string, ENV_PATH)
    # Never print the string: it is a password to the account, and an agent may be reading this output.
    print("Строка сессии записана в .env. На экран она не выводится: это пароль от вашего аккаунта.")


if __name__ == "__main__":
    main()
