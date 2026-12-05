# kpbot

Сервис для оптового поставщика: **письмо с заявкой → КП с расчётом по прайсу
1С → счёт/УПД/акт → документ в 1С**, плюс кабинет покупателя.

Версия **0.2.1**, состояние — рабочий пилот на сервере, не публичный SaaS.
**945 тестов**, `doctor` 0/0 на проде, пентест 28 PASS / 0 FAIL. Три страницы
интерфейса приняты владельцем («Вход», «Заявки», «Карточка заявки»),
«Проверка разбора» — на приёмке; аудит идёт по одной странице.

**Лендинг:** https://debtcrm.duckdns.org:8443/promo/ · PDF для письма —
`presentation/kpbot-one-pager.pdf`. Аналитика: Яндекс.Метрика № 114830467
(только после «Принять» в cookie-баннере), клики Telegram — через `/promo/tg`,
просмотры — по `access.log`.

- Что это и для кого — [docs/PRODUCT.md](docs/PRODUCT.md)
- **Конспект: продукт, процессы, «было → стало»** — [docs/PRODUCT_CONSPECT.md](docs/PRODUCT_CONSPECT.md)
- Куда движемся — [docs/ROADMAP.md](docs/ROADMAP.md)
- Как ставить и обслуживать — [docs/OPERATIONS.md](docs/OPERATIONS.md)
- 1С: подключение и обмен — [docs/INTEGRATIONS_1C.md](docs/INTEGRATIONS_1C.md)
- Продажи: рынок, демо, пилот — [docs/SALES.md](docs/SALES.md)
- 152-ФЗ: шаблоны документов — [docs/LEGAL.md](docs/LEGAL.md)
- История проверок и решений — [docs/HISTORY.md](docs/HISTORY.md)
- **Отчёт о проекте и росте** — [docs/REPORT_2026-12-05.md](docs/REPORT_2026-12-05.md)
- Реестр дефектов — [docs/BUGS.md](docs/BUGS.md)
- Постраничный аудит интерфейса — [docs/PAGE_AUDIT.md](docs/PAGE_AUDIT.md)
- ТЗ следующему агенту — [docs/HANDOVER_AI.md](docs/HANDOVER_AI.md)
- Правила для агентов — [AGENTS.md](AGENTS.md)
- Замер разбора на корпусе — [docs/CORPUS_2026-12-01.md](docs/CORPUS_2026-12-01.md)
- Исторические аудиты и пентесты — [docs/archive/](docs/archive/)
- Презентация и скриншоты — [presentation/README.md](presentation/README.md)
- Скриншоты для портфолио (hh.ru) — [presentation/portfolio/README.md](presentation/portfolio/README.md)

## Быстрый старт

```bash
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                            # заполнить KPBOT_* по необходимости

python -m kpbot.cli seed          # демо-прайс и письма
python -m kpbot.cli demo --fresh  # сквозной прогон без сервера
python -m kpbot.cli serve         # интерфейс на http://127.0.0.1:8000 и /api/docs
```

Минимум для работы: Python 3.12+ и файловая система. PDF требует Chrome/Edge
на машине сервера. Почта, 1С, LLM, Telegram и MAX необязательны: без них
работают ручная загрузка письма, правила и расчёт.

## Проверки

```bash
python -m unittest discover -s tests    # 945 тестов
python scripts/check_docs_links.py      # ссылки в документации
python scripts/check_bugs_tests.py      # ссылки BUGS → тесты
python scripts/doctor.py                # окружение и настройки
python scripts/smoke.py --url http://127.0.0.1:8100   # 8 быстрых проверок
```

## Сервер

```bash
cd /opt/kpbot
git pull --ff-only
KPBOT_DIR=/opt/kpbot bash scripts/deploy.sh   # бэкап, зависимости, перезапуск, health
.venv/bin/python scripts/doctor.py
```

Деплой идемпотентен, при неудачном health откатывается на предыдущий коммит.
systemd-таймеры: опрос почты, очередь отправки, бэкап, watchdog. Подробности —
[docs/OPERATIONS.md](docs/OPERATIONS.md).

## Структура

```
kpbot/            приложение: FastAPI, store, pipeline, документы, 1С, почта
scripts/          деплой, doctor, smoke, браузерный харнесс e2e, приёмка
tests/            изолированный прогон: свой каталог данных, без .env и сети
data/             базы SQLite, прайс, документы (не в git)
deploy/           systemd-юниты, HTTP-сервис 1С, конфиги
docs/             документация (10 актуальных файлов + архив)
presentation/     презентация, скриншоты, PDF для показа
```

## Настройки

Все настройки — переменные `KPBOT_*` или `.env` (пример — `.env.example`).
Секреты в git не хранятся; CI проверяет утечки (`gitleaks`) и зависимости
(`pip-audit`). Прод требует HTTPS, `KPBOT_SECRET_KEY` и отдельного
`KPBOT_SESSION_SECRET`.

## Статус и права

Продукт принадлежит владельцу; репозиторий — GitHub `IvanBurtsev/Kpbot`
(видимость настраивается в GitHub). Это пилот: до продажи
нужны замер на реальных письмах, документы по 152-ФЗ и хостинг в РФ — см.
[docs/ROADMAP.md](docs/ROADMAP.md) §4.
