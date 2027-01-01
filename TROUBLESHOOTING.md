# Troubleshooting — telegram-chip

## Не удается получить TELEGRAM_API_ID / TELEGRAM_API_HASH

**Симптомы:** `my.telegram.org/apps` ведёт себя нестабильно, не логинит или не отдает ключи.

**Что делать:**
1. Открыть `my.telegram.org` **без VPN**: с телефона через мобильный интернет
   **или** в чистой private/incognito-сессии браузера.
2. Из России сайт часто не открывается без VPN: открывайте из-за границы либо через
   **статический резидентный прокси**. VPN/прокси с IP дата-центра почти наверняка не подойдут
   (`ERROR` при создании приложения или страница не грузится).
3. `ERROR` при создании: другой браузер/инкогнито, подождать и повторить, использовать не только что созданный аккаунт.
4. Ввести ключи вручную в `.env`.
5. Не хранить ключи в публичных заметках/чатах, `api_hash` никому не показывать.

Пошаговая инструкция – `README.md`, раздел «Как получить api_id и api_hash».

---

## Error: There is no current event loop in thread 'MainThread'

**Причина:** старый sync-путь Telethon на новых версиях Python.

**Решение:**
- использовать обновлённый `session_string_generator.py` (async версия),
- запускать только через `./generate-session.sh`.

---

## AuthKeyDuplicatedError

```
The authorization key (session file) was used under two different IP addresses simultaneously
```

**Причина:** Два процесса используют один `TELEGRAM_SESSION_STRING` одновременно. Telegram блокирует сессию навсегда.

**Решение:**
1. Остановить chip (`README.md`, раздел «Как остановить») и все другие программы, которые используют эту строку сессии
2. Создать новую сессию: `./generate-session.sh`
3. Запустить ТОЛЬКО chip — все остальные скрипты ходят через HTTP API

**Профилактика:** Один session string = один процесс chip. Все остальные скрипты используют HTTP API `http://127.0.0.1:8080`.

---

## Fail2ban блокирует SSH

```
Connection to <user>@<server_ip>:22 exited: Connect failed: Connection refused
```

**Причина:** fail2ban забанил IP после неудачных попыток входа.

**Проверка:**
```bash
sudo iptables -L f2b-sshd -n
```

**Разбан:**
```bash
sudo fail2ban-client set sshd unbanip <CLIENT_IP>
```

**Whitelist** (чтобы больше не банил): `/etc/fail2ban/jail.local`
```
[DEFAULT]
ignoreip = 127.0.0.1/8 ::1 <TRUSTED_IP>
```

---

## SSH host key mismatch

```
ssh-ed25519 host key mismatch for <server_ip>
```

**Причина:** Сервер переустановлен, ключ изменился.

**Решение:**
```bash
ssh-keygen -R <server_ip>
ssh <user>@<server_ip>
```

---

## Chip не запускается

**Проверка:**
```bash
tail -50 ~/Library/Logs/telegram-chip.log          # автозапуск macOS
journalctl --user -u telegram-chip -n 50           # автозапуск Linux
```

Если в журнале пусто, остановите автозапуск и запустите вручную: `.venv/bin/python api.py`.

**Частые причины:**
- Нет токена: в журнале «Chip не запущен. Не найден токен доступа к API» – выполните `.venv/bin/python create_token.py`
- «В файле .env не заполнены…» или «нет строки сессии»: впишите ключи в `.env` и выполните `./generate-session.sh`
- «Сессия Telegram не действует»: её завершили в настройках Telegram. Создайте новую – раздел ниже
- «Нет связи с Telegram»: проверьте интернет
- «Telegram просит подождать» или «Telegram не ответил как обычно»: запустите chip позже, новая сессия не нужна
- Порт 8080 занят: `lsof -nP -iTCP:8080 -sTCP:LISTEN` покажет, какой программой
- «Chip уже запущен (PID …)»: остановите первую копию (`README.md`, раздел «Как остановить»). Удалять файл блокировки не нужно: после сбоя он освобождается сам

---

## HTTP 401 «нужен токен» или HTTP 400 «недопустимый адрес»

- 401: запрос без заголовка `Authorization: Bearer <токен>` или со старым токеном. Возьмите токен из файла `~/.config/telegram-chip/api-token`. После `create_token.py --force` перезапустите chip.
- 400: обращайтесь по адресу `http://127.0.0.1:8080` или `http://localhost:8080`, другие имена не принимаются.

---

## Как создать новую сессию

Остановите chip, завершите старую сессию в Telegram (`README.md`, раздел «Как удалить сессию и chip», шаги 1–3) и выполните в папке chip:

```bash
./generate-session.sh
```

Затем запустите chip снова и проверьте `curl http://127.0.0.1:8080/health`: `telegram_connected` и `telegram_authorized` должны быть `true`. `"telegram_authorized":false` значит, что Telegram не принимает сессию.
