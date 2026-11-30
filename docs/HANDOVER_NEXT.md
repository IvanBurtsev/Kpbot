# HANDOVER_NEXT: продолжение доведения kpbot до продакшена

> **Статус на 01.12.2026:** смена тотальной проверки прошла на копии базы:
> **204 ячейки / 41 страница, 0 провалов, 0 пропусков**, smoke стенда **8/8**,
> тестов **797**, `check_docs_links` — 57 файлов, 0 сломано. Исправлены B-039
> (кабель «3х2,5»), B-040 (вход в кабинет без ссылки), B-041 (paused → 403),
> B-043 (`1c-setup` не ждёт ввод вне терминала), B-044 (Chrome под root).
> Прод развёрнут на текущий `HEAD`: health ok, **doctor 0/0**, 4 таймера,
> `journalctl -p err` пуст, серверные тесты **797 OK**, smoke **8/8**,
> прод-матрица аноним + admin — **148/0/5**.
> Отчёт — [AUDIT_FULL_2026-12-01](audits/AUDIT_FULL_2026-12-01.md) (§11 —
> дополнение смены).
> **Осталось внешнее:** 152-ФЗ и живая передача копии человеку. TG/MAX
> проверены и подтверждены владельцем, B-042 (счёт в 1С) закрыт, второй ящик
> (Gmail) по решению владельца не подключается.
> Живой Rambler проверен через `mail-preview` (3/3 строки). Ниже сохранено
> историческое ТЗ; актуальные остатки — в отчёте §11 и [BUGS.md](audits/BUGS.md).

**Следующему агенту:** [NEXT_AGENT.md](NEXT_AGENT.md) — что уже закрыто,
что осталось (1С-счёт, TG/MAX, прод-матрица, `1c-setup`) и с чего начать.

**Тотальная проверка продукта (смена 01.12.2026):**
[TZ_FULL_AUDIT_2026-11-30.md](TZ_FULL_AUDIT_2026-11-30.md) — постраничный
чек-лист: клиенты и ЛК, права, 1С, почта, TG/MAX, безопасность, мобильный вид,
бэкап и приёмка.

**Дата передачи:** 01.12.2026 · **Коммит:** текущий `HEAD` (сверь `git log -1`) · **Ветка:** `main` ·
**Сервер:** `45.152.202.114`, `/opt/kpbot` — развёрнут текущий `HEAD`, health ok,
`doctor` 0/0, 4 таймера · **Тесты:** 797 OK локально и на сервере ·
**Тесты-файл:** `tests/`

Это ТЗ следующей смены. Читать вместе с [HANDOVER.md](HANDOVER.md) версии 2
(общий контракт), [PROJECT_STATUS.md](PROJECT_STATUS.md) (что сделано),
[ROADMAP.md](ROADMAP.md) и [audits/BUGS.md](audits/BUGS.md) (реестр дефектов).

---

## 0. Статус на 29.11.2026 (история; актуальное — в блоке выше)

**Коммит:** `27db7f3` · локально = `origin/main` = сервер · дерево чистое.
**Тесты:** 778 OK локально и на сервере. **Сервер:** `active`, health
`{"status":"ok","version":"0.2.1"}`, 4 таймера, `doctor` 0 ошибок /
1 предупреждение, `journalctl -p err` пуст.

**Этап 8 закрыт по автоматическим доказательствам:**

| Проверка | Результат |
|---|---|
| Браузерный прогон стенда | **246 ячеек / 82 экрана, 0 провалов, 0 пропусков** |
| Production smoke (реальный пароль `admin@local`) | **8/8** |
| Production read-only матрица | **152 ячейки, 0 провалов**, 3 пропуска (нет заказа в основной базе) |
| Production обход GET-ссылок | **100 ссылок, 0 битых, 0 пустых** |
| Тесты | **778 OK** локально и на сервере |
| Документация | `check_docs_links.py`: 53 файла, 0 сломано |
| Исправлено дефектов | **27** (B-012…B-038), S1/S2 = 0 |
| Сдаточный отчёт | [AUDIT_DELIVERY_2026-11-29.md](audits/AUDIT_DELIVERY_2026-11-29.md) |

### 0.1. Что осталось — и что для этого нужно

Это единственные пункты, которые не закрываются кодом без внешнего доступа
или решения владельца.

| # | Остаток | Почему не закрыто | Что нужно | Критерий приёмки |
|---|---|---|---|---|
| 1 | **1С с `НДС22`** | **закрыт 30.11.2026:** 1С:Fresh 3.0.212.9, `НДС22` в метаданных, счёт `Нет00-00001` создан и проведён на 22 %; см. [AUDIT_SHIFT_2026-11-30](audits/AUDIT_SHIFT_2026-11-30.md) | — | `1c-invoice` создаёт и проводит счёт с НДС 22 % на живой базе |
| 2 | **Rambler IMAP** | **закрыт 30.11.2026:** пароль приложения подошёл, правило «заявки → `kpbot`» проверено, прод опрашивает папку `kpbot`, заявка `94b4b87b` создана; см. [AUDIT_SHIFT_2026-11-30](audits/AUDIT_SHIFT_2026-11-30.md) | — | `poll` забирает письмо из Rambler и создаёт заявку |
| 3 | **Живая передача копии** | нужен человек со стороны; в смене его не было | 10–15 минут владельца или сотрудника | человек поднимает копию по README/DEPLOY и проходит DEMO без подсказок |
| 4 | **Акт сверки и `pending`** | **закрыт 30.11.2026:** по лучшей практике в оборот входят только `shipped`; `pending`/`processing` показаны отдельным счётчиком и исключены; см. [AUDIT_SHIFT_2026-11-30](audits/AUDIT_SHIFT_2026-11-30.md) | — | правило записано в документации и покрыто тестом |
| 5 | **`KPBOT_SECRET_KEY`** | **закрыт 30.11.2026:** отдельный ключ добавлен, когда в базах не было ни одного `enc:v1:`; см. [AUDIT_SHIFT_2026-11-30](audits/AUDIT_SHIFT_2026-11-30.md) | — | `doctor` — 0 предупреждений |
| 6 | **152-ФЗ / сервер за границей** | юридический риск, вне кода | решение владельца/юриста | документы подписаны, уведомление РКН подано |

### 0.2. Чего НЕ делать в следующую смену

- не «переисправлять» B-012…B-038: они закрыты, регрессии в
  `tests/test_prod_fixes_2026_11_29.py` и `tests/test_api.py`;
- не запускать `pass.py --scenario all` на проде: он создаёт клиентов и
  заказы; на проде — только `--scenario matrix` и read-only обход;
- не коммитить `.env`, пароли, токены, копии баз; после аудита `.tmp/live`
  удалять;
- не менять мобильные CSS-правила и не добавлять функции вне ROADMAP без
  решения владельца.

### 0.3. Быстрая приёмка следующей смены

```powershell
cd C:\WORK\777
git status && git log -1 --oneline
python -m unittest discover -s tests          # 797 OK
python scripts/check_docs_links.py            # 0 сломано
```

На сервере:

```bash
cd /opt/kpbot && git log -1 --oneline
systemctl is-active kpbot
curl -fsS http://127.0.0.1:8100/healthz
systemctl list-timers 'kpbot*' --no-pager
journalctl -u kpbot --since '24 hours ago' -p err --no-pager | tail
.venv/bin/python scripts/doctor.py
```

Ожидание: local = `origin/main` = сервер; health ok; 4 таймера; doctor
0 ошибок / 0 предупреждений.

---

## 1. Где мы сейчас (история этапов)

**Актуальный статус — в §0.** Этапы 0–8 закрыты; ниже сохранена история
стоп-точек. Этап 8 (приёмка «как часы») **закрыт 29.11.2026**, сдаточный
отчёт — [AUDIT_DELIVERY_2026-11-29.md](audits/AUDIT_DELIVERY_2026-11-29.md).
Репозиторий, GitHub и сервер на одном коммите `27db7f3`; рабочее дерево
чистое; `systemctl is-active kpbot` — `active`; health
`{"status":"ok","version":"0.2.1"}`; `doctor` — 0 ошибок, 1 осознанное
предупреждение (см. §0.1, п. 5).

Что закрыто и чем доказано:

| Этап | Итог | Доказательство |
|---|---|---|
| 0. Стенд и инструменты | `pass.py`, HTTP-матрица, `BUGS.md`, объём, дрилл | [AUDIT_STAGE0](audits/AUDIT_STAGE0_2026-11-29.md): 204 ячейки, 0 провалов; 10 000 позиций — 315 мс, поиск 201 мс |
| 1. Ядро «Заявки» | загрузка файла, карточка, КП, одобрение, отказ | `pass.py --scenario demo` — 7 шагов; `tests/test_upload_formats.py` |
| 2. Прайс/Подключение/Клиенты | мастер, ключ один раз, вход в базу и назад | `--scenario setup` (2), `--scenario ops` (7) |
| 3. Админка/реквизиты | 7 вкладок, НДС 20/22, логотипы, PDF-кэш | `--scenario admin` (16); `test_cabinet_r3.py::test_pdf_cache…` |
| 4. Кабинет | каталог → заказ → счёт/КП/УПД/акт → повтор | `--scenario cabinet` (10) |
| 5. Отчёт | периоды 1/7/30/365, МСК, сверка со `/ui/stats` | `tests/test_report_periods.py` |
| 6. API/1С | контракт API, сообщения 1С | `tests/test_api_contract.py`, `test_one_c_ui_messages.py`; живая 1С читается |
| 7. Эксплуатация | деплой, бэкап/restore, таймеры, журнал, doctor | [AUDIT_OPS](audits/AUDIT_OPS_2026-11-29.md); B-011 закрыт |

Инструменты, которые уже есть и которыми надо пользоваться:

```powershell
python -m unittest discover -s tests                       # 797 OK
python scripts/check_docs_links.py                         # 0 сломано
python scripts/e2e/pass.py --url … --scenario matrix|demo|setup|ops|admin|cabinet|all
python scripts/doctor.py
python scripts/smoke.py --url … --email … --password … --api-key …
python -m kpbot.cli backup --all --keep 14
python -m kpbot.cli restore --file … --yes
```

`pass.py` берёт пароли из аргументов или `KPBOT_E2E_<РОЛЬ>_EMAIL/PASSWORD`.

---

## 2. Историческое ТЗ этапа 8 (выполнено)

Этот раздел сохранён как история: этап 8 закрыт 29.11.2026. Полный прогон
стенда — **246 ячеек / 82 экрана, 0 провалов, 0 пропусков**; production
smoke — **8/8**; production read-only матрица — **152 ячейки, 0 провалов**.
Памятка дежурного дописана в [DEPLOY.md §9](DEPLOY.md); сдаточный отчёт —
[AUDIT_DELIVERY_2026-11-29.md](audits/AUDIT_DELIVERY_2026-11-29.md).

**Актуальные остатки — только в §0.1.** Не повторять пункты 2.1–2.5: они
закрыты и подтверждены отчётом.

---

## 3. Как поднять стенд для приёмки (Windows, локально)

```powershell
cd C:\WORK\777
Remove-Item .tmp\live -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force .tmp\live\data\out | Out-Null

# 1) копия боевой базы и реестра клиентов
python -c "import sqlite3; s=sqlite3.connect(r'data/kpbot.sqlite3'); t=sqlite3.connect(r'.tmp/live/data/kpbot.sqlite3'); s.backup(t); t.close(); s.close()"
python -c "import sqlite3; s=sqlite3.connect(r'data/tenants.sqlite3'); t=sqlite3.connect(r'.tmp/live/data/tenants.sqlite3'); s.backup(t); t.close(); s.close(); c=sqlite3.connect(r'.tmp/live/data/tenants.sqlite3'); c.execute('update tenants set db_path=? where id=?', (r'C:\WORK\777\.tmp\live\data\kpbot.sqlite3','default')); c.execute('delete from tenants where id != ?', ('default',)); c.commit()"

# 2) документы КП и образцы писем
Copy-Item data\out\* .tmp\live\data\out -Force
Copy-Item data\samples -Destination .tmp\live\data\samples -Recurse -Force

# 3) пользователи стенда (В БОЕВОЙ БАЗЕ ИХ НЕТ)
$env:KPBOT_DATA_DIR='C:\WORK\777\.tmp\live\data'
$env:KPBOT_LLM_ENABLED='false'; $env:KPBOT_SMTP_ENABLED='false'
python -m kpbot.cli user-add --email admin@test.local --password 'TestAdmin2026!' --role admin --name 'Администратор стенда'
python -m kpbot.cli user-add --email manager@test.local --password 'TestManager2026!' --role manager --name 'Менеджер стенда'

# 4) демо-клиент кабинета (создаёт компанию, двух пользователей, цены, остатки)
python -m kpbot.cli cabinet-demo

# 5) заказ ЛК для матрицы (иначе cabinet-order* пропустятся)
#    взять компанию/пользователя и первые две позиции прайса, создать заказ:
python - <<'PY'   # в PowerShell heredoc не работает — сохранить как .tmp\make_order.py
PY
```

Скрипт заказа (сохранить в `.tmp\make_order.py` и запустить с тем же
`KPBOT_DATA_DIR`):

```python
import sys; sys.path.insert(0, r"C:\WORK\777")
from decimal import Decimal
from kpbot.cabinet_store import CabinetStore
from kpbot.config import settings
from kpbot.store import Store

cabinet = CabinetStore(settings.db_path)
company = cabinet.list_companies()[0]
user = next(u for u in cabinet.list_users(company["id"]) if u["role"] == "client_admin")
items = Store(settings.db_path).price_items()[:2]
lines, total = [], Decimal("0")
for item in items:
    amount = (item.price * 10).quantize(Decimal("0.01"))
    total += amount
    lines.append({"sku": item.sku, "name": item.name, "unit": item.unit,
                  "qty": 10, "price": str(item.price), "amount": str(amount)})
order = cabinet.create_order(company_id=company["id"], created_by=user["id"],
    number=cabinet.next_number(), comment="Заказ для приёмки",
    total=str(total), lines=lines)
print("order", order["id"], order["number"], total)
```

Запуск сервиса:

```powershell
$env:KPBOT_DATA_DIR='C:\WORK\777\.tmp\live\data'
$env:KPBOT_TENANTS_DIR='C:\WORK\777\.tmp\live\data\tenants'
$env:KPBOT_LLM_ENABLED='false'; $env:KPBOT_TELEGRAM_ENABLED='false'
$env:KPBOT_MAX_ENABLED='false'; $env:KPBOT_SMTP_ENABLED='false'
$env:KPBOT_PDF_ENABLED='false'; $env:KPBOT_IMAP_USER=''; $env:KPBOT_IMAP_PASSWORD=''
$env:KPBOT_OAUTH_CLIENT_ID=''; $env:KPBOT_OAUTH_CLIENT_SECRET=''
$env:KPBOT_PUBLIC_BASE_URL='http://127.0.0.1:8010'
python -m kpbot.cli serve --port 8010
```

Пароли стенда: `admin@test.local / TestAdmin2026!`,
`manager@test.local / TestManager2026!`,
`director@garant-stroy.example / client-admin-1`,
`zakupki@garant-stroy.example / client-manager-1` — **только для стенда**,
в git не попадают.

После проверок: остановить сервис, удалить `.tmp/live` (копия с данными) и
`.tmp/e2e` после того, как отчёт сохранён.

---

## 4. Готовность по 15 критериям §2 ТЗ: текущая оценка

| # | Критерий | Статус | Чем доказано / что осталось |
|---|---|---|---|
| 1 | Нет 500 и пустых страниц | да | матрица + сценарии; 500 не встречено |
| 2 | Роль под собой 200, чужая 403 | да | `test_pages_matrix.py` (43 GET × 5 ролей) |
| 3 | Нет мёртвых кнопок | частично | сценарии проверяют ключевые действия; полный обход действий не автоматизирован |
| 4 | Плохие пути объясняются | да | тесты загрузки/1С/ролей; сценарий «битый сброс» |
| 5 | Внешние каналы честно выключены | да | `setup`, `demo`: «отправка выключена», «1С не настроена» |
| 6 | Деньги и даты одинаковы | да | `test_math_invariants`, счета/КП/УПД в сценарии |
| 7 | Повторные действия безопасны | да | дубль письма, двойной клик, B-011 (повтор Mark-Seen) |
| 8 | 390 px без прокрутки | да | 204 ячейки × 390 px |
| 9 | 0 ошибок консоли | да | `pass.py` собирает console/CSP |
| 10 | 0 ERROR/Traceback в журнале | да, после B-011 | перепроверить `journalctl` за прогон демо |
| 11 | BUGS: S1/S2 = 0 | да | `BUGS.md`: S1 нет, S2 закрыты, B-010 S3 закрыт |
| 12 | Объёмные данные | да | 10 000 позиций: 315 мс, поиск 201 мс |
| 13 | Бэкап/восстановление, откат | да | 5→0→5; инцидент-дрилл 6 с / 8 с; памятка — дописать в DEPLOY |
| 14 | Копию поднимает человек со стороны | частично | автоматически: чистый `git archive`, пустая база, smoke 8/8; человек ещё не проверял |
| 15 | Документация = поведение, ссылки живые | да | `check_docs_links.py`: 51 файл, 0 сломано |

Главное, что мешает поставить «готово»: п. 3 (полнота действий), п. 14
(живая передача человеку) и отсутствие сдаточного отчёта.

---

## 5. Внешние ограничения (не код)

* **1С:** закрыт 30.11.2026 — тестовая 1С:Fresh 3.0.212.9
  (`msk1.1cfresh.com/a/ea/4326852`) содержит `НДС22`; `1c-invoice` создал и
  провёл счёт `Нет00-00001` на 22 % (3 строки, 2 470,50 ₽). Прод смотрит в
  облако, туннель не нужен. Синхронизация товаров: чтение цен из
  `_RecordType` и отчёт об остатках исправлены, остатки по документам
  проверены (3 позиции), цены проверены живьём (3 позиции, прайс обновлён).
  Остатки — только если появится регистр; в Бухгалтерии его нет.
* **Rambler IMAP:** закрыт 30.11.2026 — пароль приложения подошёл, правило
  Rambler «заявки → `kpbot`» проверено, прод опрашивает папку `kpbot` (заявка
  `94b4b87b`: 3/3 строки, 3 336,70 ₽). Личный INBOX не читается. Детали —
  [AUDIT_SHIFT_2026-11-30](audits/AUDIT_SHIFT_2026-11-30.md).
* **`KPBOT_SECRET_KEY`:** закрыт 30.11.2026 — отдельный ключ добавлен, когда
  в базах не было ни одного `enc:v1:`; терять было нечего. При следующем
  `mail-setup` пароль ящика шифруется этим ключом; хранить его вместе с
  резервными копиями `.env`. См. [AUDIT_SHIFT_2026-11-30](audits/AUDIT_SHIFT_2026-11-30.md).
* **Один процесс + SQLite:** несколько воркеров без Postgres/Redis не
  запускать.
* **Юридика 152-ФЗ** и сервер за границей — вне кода, решение владельца.

---

## 6. Правила смены (не нарушать)

1. Секреты — только `.env` на сервере/локально, в git их нет. Пароли из этой
   сессии в репозиторий не записывать.
2. Работать только на копии базы в `.tmp/`; копию с данными после аудита
   удалять.
3. Смена заканчивается зелёным репозиторием: 797+ тестов, 0 сломанных ссылок,
   smoke 8/8, health ok, выкат.
4. Не переписывать историю git; старый пароль 1С обезврежен сменой пароля.
5. Не добавлять функции вне `ROADMAP.md`; не менять мобильные CSS-правила без
   решения владельца.
6. Один коммит — одна логическая правка, сообщение «что было не так».
7. После изменений: полный прогон тестов, `pass.py` по затронутым страницам,
   `check_docs_links.py`, `smoke.py`, коммит → push → `deploy.sh`.

---

## 7. Приёмка смены (быстрая)

```powershell
cd C:\WORK\777
git status && git log -1 --oneline
google-chrome --version   # или системный Chrome
python -m unittest discover -s tests        # 797 OK
python scripts/check_docs_links.py          # 0 сломано
```

На сервере (plink, отпечаток `SHA256:JmwEkbK545up0qybtbYbD7pfObDB0rsBWbtDaIQnXB4`):

```bash
cd /opt/kpbot && git log -1 --oneline
systemctl is-active kpbot
curl -fsS http://127.0.0.1:8100/healthz
systemctl list-timers 'kpbot*' --no-pager
journalctl -u kpbot --since '24 hours ago' -p err --no-pager | tail
.venv/bin/python scripts/doctor.py
```

Ожидание: local = origin/main = сервер (сверь `git log -1 --oneline`); дерево
чистое; 4 таймера;
health ok; doctor 0 ошибок / 0 предупреждений. Сервер: root по паролю, файл с
паролем после работы удалять.

---

## 8. Первые шаги следующей смены

1. Принять смену по §0.3 (быстрая приёмка) и §7.
2. Взять из §0.1 только те пункты, по которым появился доступ/решение.
   Начинать с п. 1 (1С `НДС22`) и п. 2 (Rambler IMAP): они разблокируют
   живую приёмку.
3. Живая передача копии (п. 3): дать человеку `git archive`, README/DEPLOY и
   DEMO; каждая подсказка — дефект документации.
4. Если нужно менять акт сверки (п. 4) — сначала решение владельца, потом код
   и тест; не менять финансовую семантику молча.
5. После изменений: полный прогон тестов, `pass.py` по затронутым страницам,
   `check_docs_links.py`, `smoke.py`, коммит → push → `deploy.sh` →
   финальный production smoke.
6. Задачу «довести до продакшена» закрывать только когда в §0.1 не осталось
   пунктов, зависящих от кода; внешние пункты фиксировать как ограничения
   владельца.
