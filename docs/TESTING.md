# Тесты

## Полный прогон

```powershell
python -m unittest discover -s tests
```

773 тестов, около 4–5 минут (включая браузерную матрицу через TestClient).
Прогон изолирован: ни одного пакета наружу, боевой `.env` не читается,
каталог данных — свой на каждый запуск.

## Браузерный проход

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

## HTTP-матрица и CSRF

```powershell
python -m unittest discover -s tests -p test_pages_matrix.py -v
```

43 GET-маршрута и 50 POST-маршрутов × 5 ролей. Отдельный тест сверяет, что
у каждого POST есть CSRF-проверка или документированное исключение
(вход, восстановление пароля, API с ключом). Новый маршрут без записи в матрице
роняет тест «не описано», а не проходит молча.

## Объёмный стенд

```powershell
python scripts/e2e/volume.py --reset                 # собрать
python scripts/e2e/volume.py --skip-build --url http://127.0.0.1:8011 --password ...
```

10 000 позиций прайса, 1 000 заявок, 300 заказов ЛК. Бюджеты ТЗ §9: страница
и поиск — меньше секунды. Стенд живёт в `.tmp/volume/`, боевую базу не трогает.

## Отчёт пилота

`tests/test_report_periods.py` проверяет отчёт на реальной базе, а не на
заглушке: заявки с разным `created_at` дают ожидаемые числа за 1/7/30/365/3650
дней, сумма отчёта равна сумме счетов, пустой период не падает, статусы
русские, `/ui/stats` совпадает с `/ui/report`, а печатная версия не содержит
меню и кнопки «Выйти».

## API и 1С

`tests/test_api_contract.py` — полный цикл API (создание → повтор по
`Message-ID` → чтение → одобрение), JSON на 401/404/422, cookie не заменяет
ключ, чужой `X-Tenant` отклоняется. `tests/test_api_r3.py` — страницы заказов
1С, `tests/test_one_c_ui_messages.py` — кнопки прайса при выключенной и
недоступной 1С. `tests/test_one_c.py` — ставка 22 % не понижается, если в
базе нет `НДС22`.

## Эксплуатация

`tests/test_poll_timeout.py` — обрыв IMAP на отметке `\Seen` не валит
`kpbot-poll`: ошибки сокета обёрнуты в `MailError`, опрос возвращает 0, повтор
безопасен. Бэкап/восстановление и `deploy.sh` проверяются на копии вручную:
`python -m kpbot.cli backup --all`, порча копии, `restore --file … --yes`,
запуск сервиса на восстановленной базе. Разбор — [AUDIT_OPS](audits/AUDIT_OPS_2026-11-29.md).

## Rate limit

`tests/test_rate_limit.py` проверяет 429 для логина, загрузки письма и API.
Лимитер живёт в памяти процесса, поэтому тест временно уменьшает окно и
возвращает настройку обратно.

## Что делает стенд `tests/support.py`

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

## Отладка

```powershell
# сохранить каталог прогона (по умолчанию он удаляется)
$env:KPBOT_TESTS_KEEP = "1"; python -m unittest discover -s tests

# один модуль
python -m unittest discover -s tests -p "test_api.py"
```

Раньше в `.tmp` копились заявки и выученные пары, и повторный прогон падал не из-за кода.
Теперь каждый запуск получает чистый каталог, поэтому чистить `.tmp` вручную не нужно.

## Почему это важно

До изоляции `python -m unittest` читал боевой `.env` и в одном прогоне отправлял
32 настоящих сообщения в Telegram и 29 запросов в LLM, а при повторном запуске
давал 8 падений. Сейчас любой такой вызов — ошибка `ConnectError` с текстом
«сеть запрещена в тестах».
