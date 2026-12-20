# Деплой ветки `v2-app-first` (Collector v2) на Ubuntu VPS

Пошаговый runbook для переключения существующей серверной установки (`main`) на ветку `v2-app-first` (App-first комнаты, двухуровневый OCR с ФНС-QR, живой SSE, новая схема SQLite).

## Что важно перед началом

* **Новых pip-пакетов нет**: достаточно существующего `/opt/receipt-split-bot/venv` (с `requirements.txt` + `deploy/requirements-web.txt`, включая `aiohttp`).
* **Старая база не затрагивается**: `v2` создаёт новую базу `data/collector.sqlite3` и папку `data/photos` внутри `/var/lib/receipt-split-bot/data`. Файл `data/ledger.sqlite3` от `main` остаётся нетронутым — откат возможен в любой момент.
* **Токены**:
  * Токен Telegram-бота читается автоматически из существующего systemd `LoadCredential=bot_token:/etc/receipt-split-bot/bot_token` (`$CREDENTIALS_DIRECTORY/bot_token`).
  * Токен `proverkacheka.com` (бесплатно до 15 чеков/день по фискальному QR, 0 МБ RAM под ONNX) **опционален** — читается из `LoadCredential=proverkacheka_token:/etc/receipt-split-bot/proverkacheka_token` или переменной `PROVERKACHEKA_TOKEN`. Без него бот автоматически работает через улучшенный локальный OCR.
  * **Никогда не выводить токены в логи, историю shell и чат.**

---

## Шаг 1. Проверить текущую конфигурацию и сделать бэкап

Перед остановкой сохранить текущее значение `COLLECTOR_URL` из systemd-конфига:

```bash
systemctl cat receipt-split-bot
sudo systemctl stop receipt-split-bot
sudo systemctl start receipt-split-backup.service || true
```

Зафиксировать `COLLECTOR_URL` (например, `https://<публичный-IP-или-домен>`).

---

## Шаг 2. Обновить код до ветки `v2-app-first`

Если `/opt/receipt-split-bot/app` — git-репозиторий:

```bash
cd /opt/receipt-split-bot/app
git fetch origin
git checkout v2-app-first
git pull origin v2-app-first
```

Если код копировался без `.git` — заменить `/opt/receipt-split-bot/app/{receiptbot,miniapp,deploy}` содержимым ветки `v2-app-first` (права чтения для пользователя службы `receipt-split-bot`).

Проверить, что в окружении доступны зависимости и код импортируется:

```bash
PYTHONPATH=/opt/receipt-split-bot/app /opt/receipt-split-bot/venv/bin/python -c "import receiptbot.v2_bot, receiptbot.v2_api, receiptbot.store, receiptbot.fns; print('OK')"
```

---

## Шаг 3. (Опционально) Сохранить токен `proverkacheka.com`

Если владелец сервера хочет включить 1-й уровень (ФНС по фискальному QR), спросить у него, есть ли токен `proverkacheka.com`, и попросить записать его локально на сервере с правами `0600` (не передавая токен в аргументах команд):

```bash
(umask 077 && read -rs -p "Токен proverkacheka: " tok && printf '%s\n' "$tok" | sudo tee /etc/receipt-split-bot/proverkacheka_token >/dev/null) && echo
sudo chown root:root /etc/receipt-split-bot/proverkacheka_token
sudo chmod 0600 /etc/receipt-split-bot/proverkacheka_token
```

Если токена нет — пропустить этот шаг и не добавлять строку `LoadCredential=proverkacheka_token:...` на Шаге 5.

---

## Шаг 4. Обновить конфигурацию `nginx`

В `v2-app-first` Mini App использует REST/JSON-маршруты `/api/...` (`GET`, `POST`, `PATCH`, `DELETE`) и долгоживущий SSE-поток `/api/rooms/{id}/stream` (`proxy_read_timeout 3600s`).

```bash
sudo install -m 0644 /opt/receipt-split-bot/app/deploy/collector.nginx /etc/nginx/sites-enabled/collector
sudo nginx -t && sudo systemctl reload nginx
```

*(Если на сервере в `/etc/nginx/sites-enabled/collector` были кастомные правки вроде `server_name` или пути к сертификатам — перенести их, обновив блок `location ^~ /api/` из [deploy/collector.nginx](collector.nginx).)*

---

## Шаг 5. Обновить systemd override для `receipt-split-bot`

Создать или обновить drop-in файл `/etc/systemd/system/receipt-split-bot.service.d/override.conf` (подставив реальный `COLLECTOR_URL` из Шага 1; удалить строку `LoadCredential=proverkacheka_token:...`, если Шаг 3 пропущен):

```ini
[Service]
ExecStart=
ExecStart=/opt/receipt-split-bot/venv/bin/python -P -m receiptbot.v2_bot
Environment=COLLECTOR_URL=https://<публичный-IP-или-домен>
Environment=DB_PATH=data/collector.sqlite3
Environment=PHOTO_DIR=data/photos
Environment=PROVERKACHEKA_DAILY_LIMIT=15
Environment=SERVE_STATIC=0
LoadCredential=proverkacheka_token:/etc/receipt-split-bot/proverkacheka_token
```

Применить и запустить службу:

```bash
sudo systemctl daemon-reload
sudo systemctl start receipt-split-bot
```

---

## Шаг 6. Верификация после запуска

Выполнить все проверки:

```bash
# 1. Служба активна
sudo systemctl is-active receipt-split-bot

# 2. В логах есть строка запуска без ошибок (ожидается: Collector v2 started as @... | HTTP http://127.0.0.1:8891 | FNS=enabled/disabled)
sudo journalctl -u receipt-split-bot -n 30 --no-pager

# 3. Локальный HTTP-сервер отвечает
curl -fsS -o /dev/null -w "local_api: %{http_code}\n" -X POST http://127.0.0.1:8891/api/auth || true
# Ожидается HTTP 401 (JSON "Откройте приложение через Telegram.")

# 4. Публичный HTTPS через nginx отдаёт Mini App и проксирует /api/
PUBLIC_URL="https://<публичный-IP-или-домен>"
curl -fsS -o /dev/null -w "https_index: %{http_code}\n" "$PUBLIC_URL/"
curl -fsS -o /dev/null -w "https_appjs: %{http_code}\n" "$PUBLIC_URL/app.js"
curl -sS -o /dev/null -w "https_auth: %{http_code}\n" -X POST "$PUBLIC_URL/api/auth"
# Ожидается: 200, 200, 401

# 5. Проверить потребление памяти (без загрузки ONNX должно быть ~80-150 МБ)
systemctl show receipt-split-bot -p MemoryCurrent -p MemoryPeak -p NRestarts
```

### Проверка в Telegram
1. В [@BotFather](https://t.me/BotFather) (`/mybots` → Bot Settings → Configure Mini App) убедиться, что **Main Mini App URL** равен `COLLECTOR_URL` — тогда инвайт-ссылки `t.me/<bot>?startapp=join_...` и ссылки на чеки `startapp=bill_...` открываются сразу в приложении.
2. Отправить боту `/start` в личку → нажать **«Открыть Collector»** → создать комнату.
3. Отправить боту в личку фото любого фискального чека с QR и убедиться, что приходит карточка с кнопкой **«Открыть и разделить»**.

---

## Откат на `main` (если потребуется)

Старая база `data/ledger.sqlite3` не изменяется, откат полностью безопасен:

```bash
sudo systemctl stop receipt-split-bot
cd /opt/receipt-split-bot/app && git checkout main
sudo install -m 0644 /opt/receipt-split-bot/app/deploy/collector.nginx /etc/nginx/sites-enabled/collector
sudo nginx -t && sudo systemctl reload nginx
# Убрать строки ExecStart= / v2_bot / DB_PATH / PHOTO_DIR / proverkacheka_token из /etc/systemd/system/receipt-split-bot.service.d/override.conf
sudo systemctl daemon-reload
sudo systemctl start receipt-split-bot
```
