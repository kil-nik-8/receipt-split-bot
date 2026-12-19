# Перенос подключённого бота на Ubuntu

Служба рассчитана на Ubuntu 24.04, systemd с cgroup v2 и Python 3.12. Она сохраняет привязку владельца, разрешённые группы и учёт расходов. Используется исходящее соединение с Telegram. Открывать порты, устанавливать Docker или менять настройки VPN для бота не требуется.

## Подготовка

Перед перезагрузкой общей машины проверьте автозапуск VPN, сохраните его конфигурацию в защищённом месте и убедитесь, что есть доступ через консоль провайдера. После перезагрузки проверьте состояние VPN и подключение клиента.

Создайте отдельного системного пользователя и группу `receipt-split-bot` без входа в систему. Подготовьте каталоги по таблице.

| Путь | Содержимое и доступ |
| --- | --- |
| `/opt/receipt-split-bot/app` | Каталоги `receiptbot`, `macos`, `deploy` и файл `requirements.txt` из репозитория. Службе достаточно чтения и обхода каталогов. |
| `/opt/receipt-split-bot/venv` | Окружение Python, созданное на Linux, с зависимостями из `requirements.txt`. |
| `/opt/receipt-split-bot/models` | Обе модели ONNX с проверенными SHA-256. У файлов должны быть права чтения для службы. |
| `/etc/receipt-split-bot/bot_token` | Токен Telegram. Файл принадлежит root, режим 0600, каталог 0700. systemd передаёт токен через LoadCredential. |
| `/var/lib/receipt-split-bot` | Рабочий каталог root с группой службы, режим 0750. Скопируйте сюда доступный службе для чтения `config.json` с именем бота. |
| `/var/lib/receipt-split-bot/data` | Владелец и группа службы, режим 0700. Здесь живут база и привязки чатов. |
| `/var/lib/receipt-split-bot/backups` | Владелец и группа службы, режим 0700. Здесь хранятся локальные копии. |

В каталоге приложения подготовьте зависимости и проверьте веса. Выполняйте установку с правами владельца каталога. После подготовки файлы под `/opt` должны быть защищены от записи ботом.

```bash
cd /opt/receipt-split-bot/app
python3.12 -m venv ../venv
../venv/bin/python -m pip install --only-binary=:all: -r requirements.txt
../venv/bin/python -m pip check
MODEL_DIR=/opt/receipt-split-bot/models ../venv/bin/python -m receiptbot.models
chmod 0644 ../models/det.onnx ../models/rec.onnx
```

Служба использует один поток OCR, до 60% одного ядра CPU и до 1200 МиБ памяти. Проверьте нагрузку на контрольном чеке до переключения. Для общей машины учитывайте запас памяти для системы и VPN.

## Переключение

1. Завершите активные голосования. Черновики и голоса до подтверждения хранятся только в памяти. Остановите локальную службу и отключите её автозапуск, оставив исходные данные для отката.
2. По защищённому соединению перенесите токен, `config.json`, `data/owner.json`, `data/groups-<id бота>.json` и согласованную копию `data/ledger.sqlite3`, созданную через SQLite Backup API. Сверьте целостность базы, число записей и подключённые группы. Не переносите файл одноразовой привязки и старый статус. Не передавайте токен в аргументах команд.
3. Из каталога приложения установите службы от root.

```bash
install -m 0644 deploy/receipt-split-bot.service deploy/receipt-split-backup.{service,timer} /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/receipt-split-{bot.service,backup.service,backup.timer}
systemctl daemon-reload
systemctl start receipt-split-backup.service
systemctl enable --now receipt-split-backup.timer receipt-split-bot.service
systemctl is-active receipt-split-bot.service receipt-split-backup.timer
systemctl show receipt-split-bot.service -p MemoryCurrent -p MemoryPeak -p NRestarts
```

Через 15–30 секунд проверьте, что `data/status.json` в рабочем каталоге обновляется, `state` равен `polling`, а `paired` равен `true`. Код выхода 78 останавливает повторные попытки запуска. Проверьте привязку владельца, имя бота, токен, webhook и отсутствие второй копии с тем же токеном.

## Резервные копии и возврат на Mac

Таймер запускается ежедневно с 02:15 до 02:20 UTC. Архив содержит SQLite, привязку владельца и файл групп, если он есть. Хранится до семи архивов, по одному на каждый день недели. Токен и конфигурацию храните отдельно. Потеря диска уничтожит и локальные архивы.

Для восстановления остановите бота и таймер, дождитесь завершения текущего резервного копирования. Сохраните текущий каталог данных. Распакуйте проверенную копию в отдельный пустой каталог, проверьте `PRAGMA integrity_check` и `PRAGMA foreign_key_check`, права доступа и привязки. Замените каталог данных целиком, чтобы исключить старые файлы WAL. Запустите службу и таймер, проверьте статус.

Для возврата на Mac отключите автозапуск бота на сервере и остановите его. Если на сервере уже появились изменения, сначала перенесите актуальные данные обратно. Только после этого включите локальную службу. Одновременно получать обновления Telegram может один экземпляр.

## Collector в Telegram

Дополнительный интерфейс обслуживает одну подключённую группу. Права проверяются по [подписи Telegram](https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app) и через [getChatMember](https://core.telegram.org/bots/api#getchatmember) при каждом запросе. Боту нужны права администратора в этой группе. Через час с момента запуска приложение нужно открыть заново. Источник идентификатора группы — конфигурация службы. Команда `/disconnect` закрывает доступ. Статические файлы публичны и не содержат данных группы.

1. Добавьте в каталог приложения `miniapp/` из той же версии, что и `receiptbot/`. Установите `deploy/requirements-web.txt` в окружение службы. Для изолированной установки через `pip install --target` добавьте каталог пакетов в начало `PYTHONPATH` службы, сохранив путь к приложению.
2. Проверьте, что TCP 443 свободен для nginx. Для отдельного IP-сертификата с проверкой HTTP-01 нужен также свободный публичный TCP 80 во время выпуска и продления. С согласия владельца установите [актуальный Certbot с поддержкой IP](https://letsencrypt.org/2026/03/11/shorter-certs-certbot/) в `/opt/collector-certbot`. Пример для переменной `PUBLIC_IP` с адресом сервера применим к отдельному узлу без другого веб-сервера.

```bash
/opt/collector-certbot/bin/certbot certonly --standalone --ip-address "$PUBLIC_IP" --preferred-profile shortlived --cert-name collector
install -m 0644 deploy/collector.nginx /etc/nginx/sites-enabled/collector
nginx -t && systemctl reload nginx
install -m 0644 deploy/collector-renew.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now collector-renew.timer
/opt/collector-certbot/bin/certbot renew --cert-name collector --dry-run
```

3. В `systemctl edit receipt-split-bot` задайте в секции `[Service]` две строки `Environment=COLLECTOR_URL=https://<публичный-IP>` и `Environment=COLLECTOR_CHAT=<отрицательный-ID-группы>`. Адрес совпадает с origin браузера. Приложение слушает только `127.0.0.1:8891` в процессе бота. Второй процесс с тем же токеном запускать нельзя.
4. После резервной копии и закрытия черновиков перезапустите службу бота. Проверьте состояние `polling`, HTTPS и ответ 403 на POST к `/api`, `/photo` и `/scan` без авторизации. Не включайте запись заголовков, тел запросов и URL Telegram в журналы.
5. Добавьте `app` к существующему списку команд для нужного чата через [setMyCommands](https://core.telegram.org/bots/api#setmycommands). Для прямого перехода из группы укажите этот же HTTPS-адрес как Main Mini App в [BotFather](https://t.me/BotFather). Следующая команда `/app` проверяет эту настройку. Пока она выключена, кнопка ведёт через личный чат и `/start collector`. В обоих случаях работают проверки доступа.
6. Проверьте сценарий в группе с помощью `/app`, откройте баланс и черновик, отмените его до записи. Снимки из приложения ограничены 10 МБ и 28 Мп, общий объём снимков из приложения в активных черновиках — 30 МБ. Для возврата к обычному боту уберите настройки Collector и перезапустите службу после закрытия черновиков. Таблица названий расходов совместима с прежней версией.

Проверки на искусственных данных выполняются командами `python -m pytest -q` после установки `requirements-dev.txt` и `node --test miniapp/*.test.cjs`. HTTP-тесты слушают случайный порт на локальной машине.
