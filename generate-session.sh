#!/usr/bin/env bash
set -euo pipefail

# Robust launcher for Telegram session generation.
# Works from the chip folder, creates .venv there if needed.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"

cd "$SCRIPT_DIR"

if [ ! -x "${VENV_DIR}/bin/python" ]; then
  python3 -m venv "$VENV_DIR"
fi

"${VENV_DIR}/bin/pip" install -q -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
fi
# The session string gives full access to the account.
chmod 600 .env

echo "=== Генерация Telegram Session String ==="
echo ""
echo "Вам нужно будет ввести:"
echo "1) Номер телефона (+<код_страны><номер>)"
echo "2) Код подтверждения из Telegram"
echo "3) Пароль 2FA (если включен)"
echo ""

"${VENV_DIR}/bin/python" session_string_generator.py

# The API refuses to start without a token; an existing token is kept.
"${VENV_DIR}/bin/python" create_token.py

echo ""
echo "=== Готово ==="
# Never print the string here: an agent may be reading this output.
if grep -q '^TELEGRAM_SESSION_STRING=.' .env; then
  echo "Строка сессии есть в .env"
else
  echo "В .env нет строки сессии. Запустите скрипт ещё раз."
fi
