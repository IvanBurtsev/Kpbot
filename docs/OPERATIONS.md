# Эксплуатация kpbot

Установка, запуск, systemd, HTTPS, бэкапы, восстановление, тесты и приёмка —
всё, что нужно, чтобы поднять сервис и держать его живым.

Короткая версия для сервера `45.152.202.114`:

```bash
cd /opt/kpbot
git pull --ff-only
KPBOT_DIR=/opt/kpbot bash scripts/deploy.sh   # бэкап, зависимости, перезапуск, health
.venv/bin/python scripts/doctor.py            # 0 ошибок / 0 предупреждений
.venv/bin/python scripts/smoke.py --url http://127.0.0.1:8100
```

Ниже — полное руководство (перенесено из `DEPLOY.md`, `TESTING.md` и
`ACCEPTANCE.md` без потери текста).

---

*Источник: `docs/DEPLOY.md` (полный текст — в теге `snapshot-2026-12-01`).*

## Деплой kpbot на сервер

Документ описывает то, что можно сделать без доступа к серверу. Когда будут доступы —
останется выполнить шаги и сверить чек-лист.

### 0. Обновление одной командой (когда код уже развёрнут)

```bash
cd /opt/kpbot
sudo bash scripts/deploy.sh
```

Скрипт делает бэкап базы, `git pull` ветки `main`, обновляет `.venv` и зависимости,
выставляет `KPBOT_VAT_RATE=0.22` и `KPBOT_ALLOW_SHARED_LOGIN=false`, перезапускает
systemd-сервис и проверяет `healthz`. Если сервис не поднялся — возвращает предыдущий
коммит и перезапускает его обратно. Имя юнита и порт скрипт определяет сам
(`systemctl list-units`, `--port` в `ExecStart`); переопределить можно через
`KPBOT_SERVICE`, `KPBOT_HEALTH_URL`, `KPBOT_DIR`, `KPBOT_BRANCH`.

Ниже — ручной путь для первой установки.

### 1. Что нужно от тебя (без этого деплой не начать)

| Что | Зачем |
|---|---|
| ОС и версия сервера | Ubuntu 22.04/24.04 — инструкция ниже готова; Windows Server — другой путь (см. п. 6) |
| Домен или поддомен | например `kp.example.ru`, на него ставится HTTPS |
| Доступ: SSH-ключ или логин+пароль | **пароль в чат не присылай**, лучше ключ; либо запусти команды сам, я дам текстом |
| Решение по базе | на старте SQLite (один клиент), при 3+ клиентах — Postgres |
| Реквизиты продавца для КП | название, ИНН, КПП, адрес, телефон, подписант |

### 2. Требования к серверу

- 1 vCPU, 2 ГБ RAM, 10 ГБ диска — достаточно для одного клиента;
- Python 3.11+ (на 3.12/3.13 тоже работает);
- исходящий доступ к `imap.gmail.com:993` и `oauth2.googleapis.com:443`;
- входящий только 80/443 (приложение слушает 127.0.0.1, наружу — через reverse proxy).

### 3. Установка (Ubuntu, systemd + Caddy)

```bash
# 1. пользователь и каталог
sudo useradd --system --create-home --shell /usr/sbin/nologin kpbot
sudo mkdir -p /opt/kpbot && sudo chown kpbot:kpbot /opt/kpbot

# 2. код (rsync/scp/git — как удобнее)
sudo -u kpbot rsync -a --exclude data --exclude vendor --exclude .tmp ./ kpbot@server:/opt/kpbot/
#    локально:
#    rsync -a --exclude data --exclude vendor --exclude .tmp ./ root@SERVER:/opt/kpbot/

# 3. окружение
cd /opt/kpbot
sudo -u kpbot python3 -m venv .venv
sudo -u kpbot .venv/bin/pip install -U pip
sudo -u kpbot .venv/bin/pip install -r requirements.txt

# 4. конфигурация
sudo -u kpbot cp .env.example .env
sudo -u kpbot nano .env          # см. п. 4

# 5. первый прогон и проверка
sudo -u kpbot .venv/bin/python -m kpbot.cli demo --fresh
sudo -u kpbot .venv/bin/python -m kpbot.cli mail-status

# 6. сервис
sudo cp deploy/kpbot.service /etc/systemd/system/kpbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now kpbot
sudo systemctl status kpbot --no-pager

# 7. HTTPS
sudo apt install -y caddy
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
kp.example.ru {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8000
}
EOF
sudo systemctl reload caddy
```

Caddy сам получит сертификат. Если домен ещё не направлен на сервер — сначала DNS, потом Caddy.

### 4. Обязательные изменения в `.env` для прода

```ini
KPBOT_ENV=prod
KPBOT_API_KEY=<длинный случайный>
KPBOT_UI_PASSWORD=<сильный пароль>
KPBOT_SESSION_SECRET=<длинная случайная строка>
KPBOT_COMPANY_*=<реальные реквизиты>
KPBOT_OAUTH_CLIENT_ID=...
KPBOT_OAUTH_CLIENT_SECRET=...
KPBOT_IMAP_USER=...
KPBOT_PDF_ENABLED=true
# Caddy/nginx ходит с 127.0.0.1 — иначе лимит входа считается по IP прокси
KPBOT_TRUSTED_PROXIES=127.0.0.1

# LLM (необязательно, но с ней recall 100% против 83%)
KPBOT_LLM_ENABLED=true
KPBOT_LLM_BASE_URL=https://api.aitunnel.ru/v1
KPBOT_LLM_MODEL=deepseek-v4.1-flash-1017
KPBOT_LLM_API_KEY=<ключ провайдера>
```

С `KPBOT_ENV=prod` сервис **не стартует**, если остались дефолтные секреты, ключ короче
24 символов, секрет сессии короче 32 или почта не подключена. Это защита от «забыл поменять
пароль» — ошибка будет видна сразу в `journalctl -u kpbot`, а не через месяц.

`KPBOT_PUBLIC_BASE_URL` должен точно совпадать со схемой и доменом, по которому открывают
интерфейс: вход сверяет `Origin` и отклонит POST с «чужого» адреса (это защита от login CSRF).

Проверка живости для прокси и монитора: `GET /healthz` → `{"status":"ok"}` (без авторизации,
ничего не раскрывает).

Сгенерировать секреты:

```bash
python scripts/rotate_secrets.py --dry-run   # посмотреть, что будет записано
python scripts/rotate_secrets.py             # записать API-ключ и секрет сессии
```

Ключи почты, LLM и мессенджеров скрипт не трогает — их перевыпускают у провайдера
(@BotFather, кабинет MAX, кабинет LLM). Скрипт печатает, где именно.

#### Гигиена секретов и папки

- `.env` один на окружение: стенд и прод — разные файлы, значения не переиспользуются.
- `.env` и приватные ключи не попадают в архив/git: перед передачей проекта проверь
  `git status --ignored` и **не** отправляй `.tmp`, `data`, `vendor`.
- SSH-ключ деплоя живёт в `~/.ssh`, а не в папке продукта: `ssh -i ~/.ssh/kpbot_deploy ...`.
- Перед показом клиенту и после переезда: `python scripts/doctor.py` — проверяет длину
  секретов, дефолтные пароли, укомплектованность каналов, целостность базы и мусор
  от тестов. Выход 1 — есть ошибки, которые надо починить до демо.

#### Проверка перед стартом

```bash
python scripts/doctor.py
```

OAuth-токен получается **на сервере** (`python -m kpbot.cli oauth-login`). Для этого
браузер нужен только один раз — можно получить токен локально и скопировать
`data/oauth_token.json` на сервер, тогда redirect сработает на твоей машине.

### 5. Эксплуатация

#### HTTPS без домена

Если домена нет, работает бесплатный quick-туннель Cloudflare: сертификат настоящий,
покупать ничего не нужно. Минус — адрес меняется при перезапуске туннеля.

```bash
cat > /etc/systemd/system/kpbot-tunnel.service <<'UNIT'
[Unit]
Description=kpbot HTTPS tunnel
After=network-online.target kpbot.service
Wants=kpbot.service

[Service]
Type=simple
ExecStart=/usr/local/bin/cloudflared tunnel --url http://127.0.0.1:8100 --no-autoupdate
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl enable --now kpbot-tunnel
```

Адрес берётся из журнала и записывается в `.env` скриптом `scripts/sync_tunnel_url.sh`
(проверяет, что адрес отвечает 200, и только потом обновляет `KPBOT_PUBLIC_BASE_URL`
и перезапускает сервис). Он же оформлен как `kpbot-tunnel-url.service`.
Приложение при этом слушает только `127.0.0.1` — наружу торчит лишь туннель.

#### PDF на сервере без браузера

`WeasyPrint` как запасной движок: `pip install weasyprint` + системные библиотеки
`libpango-1.0-0 libpangoft2-1.0-0 libcairo2 libgdk-pixbuf-2.0-0 fonts-dejavu-core`.
Сначала пробуется браузер, если его нет — WeasyPrint.

#### Удаление клиента

На `/ui/ops` у каждого клиента, кроме «Основной», есть кнопка «Удалить»
(с подтверждением). Перед удалением сервис делает консистентную копию базы
(SQLite backup API) в `data/backups/deleted-<код>-<дата>.sqlite3`, затем убирает
запись реестра, ключ API, файл базы и папку документов. Если копию сделать не
удалось, клиент не удаляется. Основную базу удалить нельзя. Удаление также
отказывается работать, если база вне каталога клиентов, является символической
ссылкой, каталогом или её делит ещё один клиент, — такие случаи разбирают
вручную, чтобы не задеть чужой файл. Восстановление: вернуть файл базы и строку
реестра из копии.

#### Почта: отдельная папка

Опрос лучше нацелить на папку с заявками, а не на весь ящик:

```ini
KPBOT_IMAP_FOLDER=kpbot
```

Папка создаётся один раз (IMAP `CREATE`), письма в неё кладёт правило почтового сервиса.

#### Cron и сторож

```bash
cat > /etc/cron.d/kpbot <<'CRON'
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
*/10 * * * * kpbot cd /opt/kpbot && .venv/bin/python -m kpbot.cli poll --all-tenants --limit 20 >> /opt/kpbot/data/poll.log 2>&1
*/15 * * * * kpbot cd /opt/kpbot && .venv/bin/python -m kpbot.cli 1c-stock --limit 2000 >> /opt/kpbot/data/1c-stock.log 2>&1
*/30 * * * * kpbot cd /opt/kpbot && .venv/bin/python -m kpbot.cli retry-outbox --all --limit 20 >> /opt/kpbot/data/outbox.log 2>&1
0 3 * * * kpbot cd /opt/kpbot && .venv/bin/python -m kpbot.cli backup --all --keep 14 >> /opt/kpbot/data/backup.log 2>&1
CRON
```

На сервере `45.152.202.114` cron не установлен — вместо него работают
systemd-таймеры с теми же задачами (так же можно и на новой машине):

| Юнит | Что делает | Расписание |
|---|---|---|
| `kpbot-poll.timer` | `poll --limit 10` | каждые 5 минут |
| `kpbot-outbox.timer` | `retry-outbox --limit 20 --all` | каждые 10 минут |
| `kpbot-backup.timer` | `backup --keep 14 --all` | ежедневно в 03:00 |
| `kpbot-watchdog.timer` | healthz + журнал ошибок | каждые 5 минут |

Пример юнита (остальные — копии с другой `ExecStart`):

```ini
# /etc/systemd/system/kpbot-poll.service
[Service]
Type=oneshot
User=kpbot
Group=kpbot
WorkingDirectory=/opt/kpbot
EnvironmentFile=/opt/kpbot/.env
ExecStart=/opt/kpbot/.venv/bin/python -m kpbot.cli poll --limit 10
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/kpbot/data

# /etc/systemd/system/kpbot-poll.timer
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=30s
Persistent=true
```

`systemctl enable --now kpbot-poll.timer kpbot-outbox.timer kpbot-backup.timer`.

`kpbot-watchdog.timer` каждые 5 минут проверяет `/healthz` и перезапускает сервис,
если он не отвечает. **Порт в `ExecStart` и `WATCHDOG_HEALTHZ` должны совпадать** —
иначе сторож будет перезапускать живой сервис по кругу. Второй проверкой он смотрит
журнал: серия ошибок (по умолчанию 20 за 10 минут) → одно сообщение в Telegram/MAX
не чаще раза в час. Пороги меняются в `/etc/default/kpbot-watchdog`:

```bash
WATCHDOG_ERROR_LIMIT=20
WATCHDOG_WINDOW_MIN=10
WATCHDOG_ALERT_WINDOW=3600
```

#### Основное

```bash
# бэкап базы (по cron, каждый день в 3:00)
crontab -u kpbot -e
0 3 * * * cd /opt/kpbot && .venv/bin/python -m kpbot.cli backup --keep 14 >> data/backups.log 2>&1

# восстановление: остановить сервис, проверить копию, заменить базу
sudo systemctl stop kpbot
sudo -u kpbot .venv/bin/python -m kpbot.cli restore --file data/backups/kpbot-....sqlite3
sudo -u kpbot .venv/bin/python -m kpbot.cli restore --file data/backups/kpbot-....sqlite3 --yes
sudo systemctl start kpbot

# срок хранения ПДн: сначала предпросмотр, потом удаление
sudo -u kpbot .venv/bin/python -m kpbot.cli purge --days 90
sudo -u kpbot .venv/bin/python -m kpbot.cli purge --days 90 --yes

# забрать почту вручную
cd /opt/kpbot && sudo -u kpbot .venv/bin/python -m kpbot.cli poll --limit 5

# логи
journalctl -u kpbot -n 100 --no-pager
```

Опрос почты раз в N минут: пока нет планировщика внутри приложения, ставится cron:

```bash
*/10 * * * * cd /opt/kpbot && .venv/bin/python -m kpbot.cli poll --all-tenants --limit 20 >> data/poll.log 2>&1
```

### 6. Windows Server (если сервер не Linux)

- Python 3.12 с python.org, venv, `pip install -r requirements.txt`;
- запуск как служба: [NSSM](https://nssm.cc/) или `sc.exe create` с обёрткой;
- HTTPS: Caddy для Windows или IIS ARR как reverse proxy;
- бэкап: Планировщик задач Windows → `python -m kpbot.cli backup --keep 14`.

### 7. Чек-лист перед показом клиенту

- [ ] `KPBOT_UI_PASSWORD`, `KPBOT_API_KEY`, `KPBOT_SESSION_SECRET` — не дефолтные;
- [ ] HTTPS работает, `http://` редиректит на `https://`;
- [ ] `mail-check` отвечает `подключение ок (XOAUTH2)`;
- [ ] cron на `poll` и `backup` создан, лог не пустой;
- [ ] `python scripts/smoke.py --url http://127.0.0.1:8100` проходит без ошибок;
- [ ] `.env` не в git (`.gitignore`), права `600`;
- [ ] проверено восстановление из бэкапа (скопировать файл и открыть `mail-status`);
- [ ] клиент подписал согласие на обработку ПДн, в КП верные реквизиты.

### 8. Чего в этой версии нет (осознанно)

- Postgres и очередь в Redis — при 3+ клиентах (сейчас один процесс и SQLite);
- биллинг и самостоятельная регистрация;
- мониторинг Prometheus и алерты (есть health, журнал, doctor и сторож);
- PDF на сервере включится сам, если есть Chromium/Chrome (на Windows-песочнице он недоступен),
  иначе остаются HTML и DOCX.

### 9. Если прод не отвечает (памятка дежурного)

Проверять по порядку, начиная с самого дешёвого. Не перезапускать «на всякий
случай» до проверки журнала: причина обычно уже написана.

```bash
cd /opt/kpbot

# 1. Сервис и порт
systemctl is-active kpbot
systemctl status kpbot --no-pager -n 30
curl -fsS http://127.0.0.1:8100/healthz || echo "health не ответил"

# 2. Что именно сломалось: ошибки за сутки, без всего шума
journalctl -u kpbot --since '24 hours ago' -p err --no-pager | tail -50
journalctl -u kpbot -n 100 --no-pager | tail -100

# 3. Свободное место и база
df -h /
.venv/bin/python scripts/doctor.py
sqlite3 data/kpbot.sqlite3 'PRAGMA quick_check;'

# 4. Таймеры (опрос почты, outbox, бэкап, сторож)
systemctl list-timers 'kpbot*' --no-pager
systemctl status kpbot-poll.service kpbot-backup.service --no-pager -n 20
```

Что делать по результату:

| Симптом | Действие |
|---|---|
| `systemctl is-active` = `inactive`/`failed` | `systemctl restart kpbot`, затем health и smoke |
| health не отвечает, журнал чист | проверить `ss -ltnp \| grep 8100`, свободное место, `df -h`; перезапустить |
| `disk full` | удалить старые бэкапы (`backup --keep 14`), `.tmp`, логи; перезапустить |
| `database is locked` | остановить сервис, проверить один ли процесс (`pgrep -af kpbot`), запустить снова |
| health ок, но письма не идут | `mail-check`; `systemctl start kpbot-poll.service`; смотреть `journalctl -u kpbot-poll` |
| health ок, КП не уходят | `smtp-check`; `python -m kpbot.cli retry-outbox`; смотреть `outbox_stats` в админке |
| `smtp-check`: «сервер закрыл соединение при входе» | почти всегда неверный пароль приложения (Rambler требует app password): перевыпустить в настройках почты и выполнить `smtp-setup --user … --port 2525 --security starttls`, затем рестарт и `smtp-check` |
| после деплоя всё сломалось | `git log -1`, затем откат: `git checkout <предыдущий-коммит>` и `./deploy/deploy.sh` |

Откат и восстановление:

```bash
# откат кода: deploy.sh сам делает git pull и рестарт
cd /opt/kpbot && git log -1 --oneline
git checkout <good-commit> && ./deploy/deploy.sh

# восстановление базы (сервис на время остановить)
systemctl stop kpbot
.venv/bin/python -m kpbot.cli restore --file data/backups/kpbot-....sqlite3 --yes
systemctl start kpbot
curl -fsS http://127.0.0.1:8100/healthz
```

Инцидент-дрилл 29.11.2026: «сервис остановлен» → `deploy.sh` вернул health за
6 секунд; «заведомо ломающая сборка» → `deploy.sh` вернул предыдущий коммит за
8 секунд, дерево чистое. Оба сценария проверены на проде.

---

*Источник: `docs/TESTING.md` (полный текст — в теге `snapshot-2026-12-01`).*

## Тесты

### Полный прогон

```powershell
python -m unittest discover -s tests
```

773 тестов, около 4–5 минут (включая браузерную матрицу через TestClient).
Прогон изолирован: ни одного пакета наружу, боевой `.env` не читается,
каталог данных — свой на каждый запуск.

### Браузерный проход

Отдельно от юнит-тестов: настоящий Chrome, настоящие формы и вёрстка.

```powershell
python scripts/e2e/pass.py --url http://127.0.0.1:8010 `
  --admin-email admin@local --admin-password '...' `
  --manager-email manager@local --manager-password '...' `
  --client-admin-email director@example.ru --client-admin-password '...' `
  --client-manager-email zakupki@example.ru --client-manager-password '...'
```

Проходит 41 страницу под ролями на 1500 и 390 px, проверяет код ответа,
текстовый маркер, ошибки консоли и CSP, горизонтальную прокрутку; делает
скриншоты и JSON-отчёт в `.tmp/e2e/`, возвращает 1 при провале. Playwright
не нужен: системный Chrome и голый CDP.

Демо-путь (загрузка настоящего файла через `input[type=file]`, правка строки,
одобрение, КП, отказ):

```powershell
python scripts/e2e/pass.py --url http://127.0.0.1:8010 `
  --admin-email admin@local --admin-password '...' --scenario demo
```

`--scenario all` — матрица и путь подряд. Данные меняются только на стенде;
письма генерируются с уникальным `Message-ID`, поэтому повторный запуск
не упирается в «письмо уже обработано».

Мастер подключения и панель владельца:

```powershell
python scripts/e2e/pass.py --url http://127.0.0.1:8010 `
  --admin-email admin@local --admin-password '...' --scenario setup
python scripts/e2e/pass.py --url http://127.0.0.1:8010 `
  --admin-email admin@local --admin-password '...' --scenario ops
```

`setup` проверяет три шага и честное «не всё готово» при выключенных каналах.
`ops` создаёт клиента, выпускает ключ (и проверяет, что он показан один раз),
входит в базу клиента и возвращается, убеждается, что чужая заявка даёт 404,
приостанавливает и включает клиента.

Админка и реквизиты:

```powershell
python scripts/e2e/pass.py --url http://127.0.0.1:8010 `
  --admin-email admin@local --admin-password '...' --scenario admin
```

16 шагов: семь вкладок, НДС 20 % отклоняется с жёлтым замечанием, 22 %
сохраняется, логотип большой/не картинка/нормальный, новое КП с новым
названием, дубль почты, блокировка и разблокировка пользователя.

Кабинет покупателя:

```powershell
python scripts/e2e/pass.py --url http://127.0.0.1:8010 `
  --admin-email admin@local --admin-password '...' `
  --client-admin-email director@example.ru --client-admin-password '...' `
  --scenario cabinet
```

10 шагов: каталог → корзина → заказ → счёт/КП/УПД/акт (суммы сверяются
с заказом) → повтор заказа → «забыл пароль» → битая ссылка сброса. Для стенда
клиент создаётся `python -m kpbot.cli cabinet-demo`.

### HTTP-матрица и CSRF

```powershell
python -m unittest discover -s tests -p test_pages_matrix.py -v
```

43 GET-маршрута и 50 POST-маршрутов × 5 ролей. Отдельный тест сверяет, что
у каждого POST есть CSRF-проверка или документированное исключение
(вход, восстановление пароля, API с ключом). Новый маршрут без записи в матрице
роняет тест «не описано», а не проходит молча.

### Объёмный стенд

```powershell
python scripts/e2e/volume.py --reset                 # собрать
python scripts/e2e/volume.py --skip-build --url http://127.0.0.1:8011 --password ...
```

10 000 позиций прайса, 1 000 заявок, 300 заказов ЛК. Бюджеты ТЗ §9: страница
и поиск — меньше секунды. Стенд живёт в `.tmp/volume/`, боевую базу не трогает.

### Отчёт пилота

`tests/test_report_periods.py` проверяет отчёт на реальной базе, а не на
заглушке: заявки с разным `created_at` дают ожидаемые числа за 1/7/30/365/3650
дней, сумма отчёта равна сумме счетов, пустой период не падает, статусы
русские, `/ui/stats` совпадает с `/ui/report`, а печатная версия не содержит
меню и кнопки «Выйти».

### API и 1С

`tests/test_api_contract.py` — полный цикл API (создание → повтор по
`Message-ID` → чтение → одобрение), JSON на 401/404/422, cookie не заменяет
ключ, чужой `X-Tenant` отклоняется. `tests/test_api_r3.py` — страницы заказов
1С, `tests/test_one_c_ui_messages.py` — кнопки прайса при выключенной и
недоступной 1С. `tests/test_one_c.py` — ставка 22 % не понижается, если в
базе нет `НДС22`.

### Эксплуатация

`tests/test_poll_timeout.py` — обрыв IMAP на отметке `\Seen` не валит
`kpbot-poll`: ошибки сокета обёрнуты в `MailError`, опрос возвращает 0, повтор
безопасен. Бэкап/восстановление и `deploy.sh` проверяются на копии вручную:
`python -m kpbot.cli backup --all`, порча копии, `restore --file … --yes`,
запуск сервиса на восстановленной базе. Разбор — [AUDIT_OPS](HISTORY.md).

### Rate limit

`tests/test_rate_limit.py` проверяет 429 для логина, загрузки письма и API.
Лимитер живёт в памяти процесса, поэтому тест временно уменьшает окно и
возвращает настройку обратно.

### Что делает стенд `tests/support.py`

Каждый тестовый модуль импортирует `support` **первым** — до любого `import kpbot`.
Стенд выставляет:

| Переменная | Значение | Зачем |
|---|---|---|
| `KPBOT_ENV_FILE` | `none` | боевой `.env` не читается: тесты не видят ключей |
| `KPBOT_OFFLINE` | `1` | реальные сетевые вызовы запрещены (см. `kpbot/net.py`) |
| `KPBOT_DATA_DIR` | `.tmp/run-<pid>-<ns>` | свой каталог на прогон, удаляется после |
| `KPBOT_LLM_ENABLED`, `KPBOT_TELEGRAM_ENABLED`, `KPBOT_MAX_ENABLED`, `KPBOT_SMTP_ENABLED` | `false` | внешние каналы выключены |
| `KPBOT_MATCH_*_THRESHOLD` | `0.75` / `0.50` | как в `.env`: результат не зависит от настроек окружения |

Сетевой замок подменяет транспорт `httpx` и точки подключения `smtplib`/`imaplib`.
Тесты, которым нужен «успешный» ответ, передают `httpx.MockTransport` — он не использует
`HTTPTransport` и под запрет не попадает. Локальные адреса (`127.0.0.1`) разрешены:
тест почты поднимает собственный SMTP-приёмник.

### Отладка

```powershell
# сохранить каталог прогона (по умолчанию он удаляется)
$env:KPBOT_TESTS_KEEP = "1"; python -m unittest discover -s tests

# один модуль
python -m unittest discover -s tests -p "test_api.py"
```

Раньше в `.tmp` копились заявки и выученные пары, и повторный прогон падал не из-за кода.
Теперь каждый запуск получает чистый каталог, поэтому чистить `.tmp` вручную не нужно.

### Почему это важно

До изоляции `python -m unittest` читал боевой `.env` и в одном прогоне отправлял
32 настоящих сообщения в Telegram и 29 запросов в LLM, а при повторном запуске
давал 8 падений. Сейчас любой такой вызов — ошибка `ConnectError` с текстом
«сеть запрещена в тестах».

---

*Источник: `docs/ACCEPTANCE.md` (полный текст — в теге `snapshot-2026-12-01`).*

## Аттестация kpbot

Дата: 2026-11-26

| Проверка | Итог | Детали |
|---|---|---|
| База: quick_check | ok | ok |
| База: содержимое | info | {"rfqs": 3, "quotes": 3, "price_items": 55, "decisions": 11, "users": 1, "stock": 0} |
| Бэкап и восстановление | ok | kpbot-20261126-101416-936849.sqlite3: quick_check=ok, счётчики совпали |
| healthz | ok | HTTP 200 |
| Форма входа | ok | HTTP 200 |
| API без ключа | ok | HTTP 401 |
| doctor.py | ok | код 0, ошибок 0 |
| 1С: доступ | ok | метаданные читаются |
| 1С: номенклатура | ok | 3 позиций, единицы из классификатора |
| 1С: остатки | warn | регистр остатков не найден или в нём нет остатков; пробовали: AccumulationRegister_ТоварыНаСкладах, AccumulationRegister_ЗапасыНаСкладах, Ac |

### Тесты
* 253 тестов, 49 с, внешних вызовов 0

### Нагрузка
* 10 000 позиций: индекс 473 мс, 4.08 мс на строку, 245 строк/с

### Smoke
* 8 из 8 проверок живого сервиса

---

## Статический лендинг (/promo/)

Промо-страница лежит в `landing/` и раздаётся nginx, а не приложением:
в server-блок 8443 добавлен `include /etc/nginx/snippets/kpbot-landing.conf;`
(шаблон — `deploy/nginx/kpbot-landing.conf`).

- Адрес: `https://debtcrm.duckdns.org:8443/promo/`
- Файлы: `landing/index.html`, `landing/assets/*`, `landing/one-pager.html`.
- PDF для письма: `presentation/kpbot-one-pager.pdf` — собирается из
  `one-pager.html` командой `chrome --headless --print-to-pdf`.
- Обновление: поправить файлы и выполнить `deploy.sh` — статика читается с
  диска, перезагружать nginx не нужно.
- Приложение не затрагивается: `/` и `/healthz` идут в uvicorn,
  `/promo/` — в nginx.

## Лимит размера запроса (nginx)

Файлы в интерфейс принимаются до 2 МБ — предел живёт в приложении
(`KPBOT_MAX_UPLOAD_BYTES`, по умолчанию 2 МБ). В server-блоке 8443 стоит
`client_max_body_size 2200k`: запас нужен на границы multipart, иначе файл
ровно 2 МБ отбивался бы nginx с 413 раньше, чем приложение объяснит причину.

- Конфиг на сервере: `/etc/nginx/sites-available/kpbot` (симлинк из
  `sites-enabled/`); применить — `nginx -t && systemctl reload nginx`.
- Ответ на слишком большое тело — своя страница: `error_page 413 = @too_big`,
  русский текст и ссылка «← К заявкам» вместо английского
  «413 Request Entity Too Large»; `charset utf-8`, чтобы текст не превращался
  в мусор в браузере.
- Откат: предыдущая версия конфига лежит рядом, `/root/kpbot-nginx-<дата>.conf.bak`;
  `cp -a` обратно, затем `nginx -t && systemctl reload nginx`.
- Проверка: 2 МБ доходит до приложения (303 на вход), 3 МБ — 413 со своей
  страницей. С сервера: `curl -sk --resolve debtcrm.duckdns.org:8443:127.0.0.1
  -F file=@big2.bin https://debtcrm.duckdns.org:8443/ui/upload`.
