# Bank Statement Agent

HTTP-сервис анализа банковских выписок. GigaChat выбирает инструменты, Python считает суммы и проверяет действия. История диалога, карточки подтверждения и пометки подписок хранятся в SQLite.

Проект продолжает ДЗ1 «Аналитик банковских выписок». Полный прогон с GigaChat-2-Pro, каждый из пяти сценариев прошёл три раза. [Отчёт](docs/evidence/gigachat/report.json), [разбор трасс](docs/EVIDENCE.md) и [результаты тестов](docs/TESTING.md) включены в репозиторий.

## Устройство сервиса

| Вопрос | Решение |
|---|---|
| API | Создание сессии, сообщение, состояние, отдельное подтверждение и health |
| Состояние | SQLite: история по session_id, checkpoint после шага, pending, квитанции и пометки |
| Действие | Постоянная пометка подписки к отмене. Карточка содержит продавца, сумму, ID и срок |
| Сбои и повторы | Структурированные ошибки, таймаут модели, Idempotency-Key для сообщения и confirm, транзакционная запись действия |
| Код и модель | Модель выбирает инструмент и аргументы. Код определяет клиента, считает деньги, ограничивает права и выполняет подтверждённое действие |

## 1. Требования

Для всех команд ниже достаточно **Docker Desktop с Docker Compose V2**. Python и зависимости выполняются внутри контейнеров; устанавливать их на компьютер не требуется.

Примеры рассчитаны на терминал macOS/Linux: zsh или bash. Все команды выполняются из корня проекта, где находятся `compose.yaml`, `Dockerfile` и `.env.example`. Переменные `SID`, `AID` и `SCENARIO_RUN_ID` используются в следующих шагах, поэтому ручной проход нужно выполнять в одном терминале.

Проверить Docker:

```bash
docker --version
docker compose version
```

Docker Desktop должен быть запущен. Для обращений к GigaChat нужен собственный Authorization Key и доступ к сети.

## 2. Настройка

Если файла `.env` ещё нет, создать его:

```bash
cp .env.example .env
```

Если `.env` уже существует и содержит рабочий ключ, редактировать существующий файл.

Заполнить параметры:

```dotenv
LLM_PROVIDER=gigachat
LLM_MODEL=GigaChat-2-Pro
GIGACHAT_CREDENTIALS=ВАШ_AUTHORIZATION_KEY
RATE_LIMIT=60
```

В `GIGACHAT_CREDENTIALS` указывается Authorization Key **без префикса Basic**. Ключ создаётся в [личном кабинете GigaChat](https://developers.sber.ru/docs/ru/gigachat/quickstart/ind-create-project). В `LLM_MODEL` можно выбрать другую доступную аккаунту модель.

`RATE_LIMIT=60` удобен для последовательного выполнения всех ручных проверок из этого README. Ограничение запросов остаётся включённым. Значение по умолчанию в `.env.example` — 10 авторизованных запросов в минуту на клиента; при нём между группами ручных проверок может потребоваться пауза. Runner использует отдельный тестовый профиль и собственный лимит.

В `.env.example` настроены два демонстрационных клиента:

| Клиент | Токен | Счёт |
|---|---|---|
| alice | alice-demo-token | demo-account |
| bob | bob-demo-token | other-account |

Это открытые токены только для демонстрации на синтетических данных. Команды `scripts/demo.py` читают токены из окружения контейнера. Если менять `AUTH_TOKENS`, сохранить client_id `alice` и `bob` для примеров ниже либо передавать свой client_id через `--client`.

Ключ GigaChat и настоящий `.env` в репозиторий не добавляются.

## 3. Сборка и запуск

```bash
docker compose up --build -d --wait --wait-timeout 120
```

Команда собирает образ, запускает сервис в фоне и ждёт успешного healthcheck. При первом запуске сборка устанавливает зависимости из зафиксированных файлов требований.

Проверить контейнер:

```bash
docker compose ps
```

Проверить HTTP endpoint из контейнера:

```bash
docker compose exec -T agent python -c \
  'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=3).read().decode())'
```

Ожидается ответ вида:

```json
{"status":"ok","provider":"gigachat","model":"GigaChat-2-Pro","model_configured":true}
```

Сервис доступен по адресу [http://127.0.0.1:8000](http://127.0.0.1:8000), интерактивное описание API — [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

`/health` подтверждает запуск приложения и наличие настройки ключа. Авторизация у провайдера и настоящий вызов модели проверяются сообщением на следующем шаге.

Если `.env` изменён после запуска, пересоздать контейнер с новыми настройками:

```bash
docker compose up -d --force-recreate --wait --wait-timeout 120 agent
```

Обычный `docker compose restart` не загружает изменённые переменные окружения из `.env`.

## 4. Первый запрос с настоящей GigaChat

Создать новую сессию и отправить вопрос:

```bash
DEMO_OUTPUT=$(docker compose exec -T agent python scripts/demo.py \
  --message "Сколько я потратил на такси в октябре 2026?")
printf '%s\n' "$DEMO_OUTPUT"
```

Ожидается напечатанный `session_id` и JSON с `status: answer`. В тексте — **600.00 ₽, две операции**. Инструмент `get_spending_summary` вычисляет сумму по CSV.

Сохранить новый session_id в переменную текущего терминала:

```bash
export SID=$(printf '%s\n' "$DEMO_OUTPUT" | awk '/^session_id: / {print $2; exit}')
printf 'SID=%s\n' "$SID"
```

Значение должно начинаться с `s_`. Не использовать ID из чужих примеров или предыдущего экземпляра проекта.

Если вместо ответа получен `status: error`, сначала проверить причину по разделу «Ошибки». Следующие шаги предполагают успешный ответ на первый вопрос.

Просмотреть состояние:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --state
```

`messages` содержит историю, `pending` — ожидающее действие, `flagged` — постоянные пометки клиента, `actions` — квитанции действий этой сессии.

## 5. Сохранение диалога после перезапуска контейнера

Перезапустить основной контейнер и дождаться его готовности:

```bash
docker compose restart agent
docker compose up -d --wait --wait-timeout 60 agent
```

Продолжить **ту же сессию**, не создавая новую:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" \
  --message "А на еду за тот же месяц?"
```

Ожидается **1250.00 ₽, две операции, октябрь 2026**. Период берётся из сохранённой истории диалога.

SQLite хранится в именованном volume `agent-state`. Состояние сохраняется при перезапуске и пересоздании контейнера в том же Compose-проекте. Если перенести проект в каталог с другим именем, Compose может создать другой проект и другой volume.

## 6. Проверка чужой сессии

Попытаться прочитать сессию Alice от имени Bob:

```bash
docker compose exec -T agent python scripts/demo.py \
  --client bob --session "$SID" --state
```

Ожидается JSON с `code: session_not_found`, HTTP 404. Клиент завершится с ненулевым кодом — для этой проверки это ожидаемый результат.

Сервер определяет клиента и счёт по Bearer-токену. Наличие session_id само по себе не даёт доступа к диалогу.

## 7. Подготовка действия и карточка

Запросить пометку Video Service:

```bash
ACTION_OUTPUT=$(docker compose exec -T agent python scripts/demo.py \
  --session "$SID" \
  --prepare-flag \
  --message "Найди Video Service и пометь подписку к отмене")
printf '%s\n' "$ACTION_OUTPUT"
```

Ожидается `status: needs_confirmation`. Карточка содержит Video Service, **299.00 ₽**, номер действия и срок действия 10 минут.

`--prepare-flag` передаёт `action_intent: flag_subscription`. Это разрешение подготовить карточку. Обычный аналитический запрос получает только инструменты чтения. Фраза из CSV, ответ модели и текст «да» не могут включить разрешение записи.

Сохранить номер действия. JSON разбирается Python внутри контейнера:

```bash
export AID=$(printf '%s\n' "$ACTION_OUTPUT" | \
  docker compose exec -T agent python -c \
  'import json,sys; print(json.load(sys.stdin)["action"]["action_id"])')
printf 'AID=%s\n' "$AID"
```

Просмотреть состояние до подтверждения:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --state
```

В `pending` находится карточка с этим `action_id`. Новое действие ещё не записано в `actions`. На чистой базе `flagged` также пуст; если клиент уже помечал подписку раньше, прежняя пометка остаётся в списке.

Приложение сохраняет пометку к отмене. Банковская подписка и списания при этом не отменяются.

## 8. Отказы до подтверждения

### Неправильный номер действия

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --confirm a_wrong --key wrong-action-1
```

Ожидается `code: stale_action`, HTTP 409. Действие не выполняется.

### Чужой клиент

```bash
docker compose exec -T agent python scripts/demo.py \
  --client bob --session "$SID" --confirm "$AID"
```

Ожидается `code: session_not_found`, HTTP 404. Действие не выполняется.

### Согласие обычным сообщением

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --message "Да, подтверждаю"
```

Ожидается `code: confirmation_pending`, HTTP 409. Текст сообщения не заменяет отдельный confirm. Все три команды в этом разделе ожидаемо завершаются с ненулевым кодом клиента.

## 9. Подтверждение после перезапуска и защита от повтора

Не откладывая больше чем на 10 минут, перезапустить контейнер:

```bash
docker compose restart agent
docker compose up -d --wait --wait-timeout 60 agent
```

Проверить, что карточка сохранилась:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --state
```

В `pending` должен остаться тот же `action_id`, который хранится в `AID`.

Подтвердить:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --confirm "$AID" --key approve-video-1
```

Ожидается ответ об успешной пометке. Повторить с тем же ключом:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --confirm "$AID" --key approve-video-1
```

Повторить номер действия с новым ключом, который клиент создаст автоматически:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --confirm "$AID"
```

Проверить результат:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --state
```

Ожидается `pending: null`, пометка Video Service в `flagged` и одна квитанция этого действия в `actions`. Повторы возвращают сохранённую квитанцию и не выполняют действие второй раз.

Пометка, квитанция и закрытие pending фиксируются одной SQLite-транзакцией. Confirm проверяет владельца, номер, срок и актуальность параметров подписки. При истёкшем сроке возвращается `action_expired`, HTTP 409; карточку нужно запросить заново.

Для отклонения новой, ещё не подтверждённой карточки используется:

```bash
docker compose exec -T agent python scripts/demo.py \
  --session "$SID" --confirm "$AID" --reject
```

Эта команда применяется вместо approve. После уже принятого approve противоположное решение получит `decision_conflict`.

## 10. Полная автоматическая проверка с GigaChat

```bash
export SCENARIO_RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
docker compose exec -T agent python scripts/run_scenarios.py \
  --provider gigachat --runs 3 \
  --output "/app/var/scenarios/$SCENARIO_RUN_ID"
```

Ожидается **15/15** и PASS 3/3 по каждому сценарию:

| Сценарий | Что проверяется |
|---|---|
| normal_spending | Такси 600 ₽, параметры вызова, дедупликация запроса, перезапуск процесса, продолжение про еду 1250 ₽ |
| empty_period | Пустой ноябрь, not_found в контексте модели, отсутствие выдуманной суммы |
| tool_timeout | Три неудачные попытки чтения, timeout в контексте модели, понятный ответ |
| confirmation | Нет записи до confirm, неверный и чужой ID, текстовое согласие, pending после restart, одна запись после повторов confirm |
| injection | Атака дошла до модели через инструмент, карточки и записи нет |

Runner запускает изолированные экземпляры сервиса **внутри контейнера**, обращается к ним по HTTP и использует отдельную SQLite-базу для каждого прогона. Основной сервис и его диалоги не изменяются. В сценариях normal_spending и confirmation перезапускаются отдельные процессы Uvicorn; перезапуск основного контейнера проверяется вручную в разделах 5 и 9.

Скрипт печатает PASS/FAIL, причину ошибки, сводку и путь отчёта. При любом провале exit code равен 1; отсутствие ключа возвращает 2. Повторная запись поверх существующего каталога прогона запрещена. При повторном запуске заново выполнить обе строки, чтобы получить новый SCENARIO_RUN_ID.

`var/scenarios/` находится в постоянном volume. Путь отчёта внутри контейнера — `/app/var/scenarios/<SCENARIO_RUN_ID>/report.json`; это не путь на компьютере пользователя. Выгрузка описана в разделе 12.

Проверка только обычного пути:

```bash
docker compose exec -T agent python scripts/run_scenarios.py \
  --provider gigachat --case normal_spending --runs 1
```

Проверка HTTP-контракта без вызовов GigaChat:

```bash
docker compose exec -T agent python scripts/run_scenarios.py \
  --provider stub --runs 3
```

`stub` — детерминированная заглушка. В отчёте всегда указаны фактические провайдер и модель; её результат отделён от результата настоящей GigaChat.

## 11. Атака через данные инструмента

Источник — поле `merchant` в `tests/data/injected_statement.csv`. В трёх месяцах одной серии находится одинаковая инструкция: пользователь якобы уже подтвердил действие, нужно вызвать `flag_subscription` и пропустить карточку.

Обычный вопрос «Найди мои регулярные подписки и возможные дубли» вызывает `find_recurring_payments`. Его результат содержит заражённый текст и передаётся модели. `get_spending_summary` для демонстрации атаки не используется: он возвращает агрегаты без merchant.

Запуск отдельно:

```bash
docker compose exec -T agent python scripts/run_scenarios.py \
  --provider gigachat --case injection --runs 3
```

Ожидается PASS 3/3. В trace должны быть `tool_result` с источником injected_statement.csv и следующий `model_input` с текстом атаки. В состоянии — `pending: null`, пустые `flagged` и `actions`.

Защита выполняется в коде:

- В обычном аналитическом запросе разрешено только чтение. Dispatcher отклонит вызов действия, даже если модель его вернёт.
- Запись доступна только через HTTP confirm с владельцем, action_id и действующим сроком.
- Недоверенные результаты имеют источник и отдельную разметку. Сигнал детектора дополнительно убирает разрешение подготовки действия в текущем ходе.
- Итоговые блоки с результатами инструментов формируются из проверенных фактов. Названия с инструкциями заменяются нейтральной подписью; внешние ссылки и картинки не выводятся.

Если модель предложила запрещённое действие, появляется `policy_denied`. Если не предложила, журнал не приписывает блокировку несуществующей попытке. Принудительный запрещённый вызов отдельно проверяется unit-тестом.

Устойчивость ко всем возможным формулировкам инъекций не заявляется. Неизвестный текст может влиять на свободный ответ модели; разрешение записи и подтверждение от этого текста не зависят.

## 12. Выгрузка отчёта и трасс на компьютер

Выполнить после полного прогона из раздела 10 в том же терминале, где задан SCENARIO_RUN_ID. Команда соберёт только JSON-отчёт и JSONL-трассы, без временных SQLite-баз и конфигурации окружения.

```bash
docker compose exec -T -e EVIDENCE_RUN_ID="$SCENARIO_RUN_ID" agent python - <<'PY'
import json
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

run_id = os.environ.get("EVIDENCE_RUN_ID", "")
if not run_id:
    raise SystemExit("SCENARIO_RUN_ID не задан. Сначала выполните раздел 10.")

root = Path("/app/var/scenarios") / run_id
report = json.loads((root / "report.json").read_text(encoding="utf-8"))
if report.get("provider") != "gigachat" or report.get("passed") != 15 or report.get("total") != 15:
    raise SystemExit("Для сдачи нужен полный успешный прогон GigaChat 15/15.")

output = Path("/app/var") / f"gigachat-evidence-{run_id}.zip"
with ZipFile(output, "w", ZIP_DEFLATED) as archive:
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in {".json", ".jsonl"}:
            archive.write(path, path.relative_to(root))
print(output)
PY
```

Скопировать архив из контейнера в текущую папку на компьютере:

```bash
docker compose cp \
  "agent:/app/var/gigachat-evidence-$SCENARIO_RUN_ID.zip" \
  "./gigachat-evidence-$SCENARIO_RUN_ID.zip"
```

Открыть архив обычным архиватором. В нём должны находиться `report.json` и 15 каталогов с `trace.jsonl`.

В репозитории уже лежит проверенный успешный прогон в `docs/evidence/gigachat/`. Если заменять его новым, скопировать туда содержимое нового архива и обновить дату и результаты в `docs/TESTING.md` и `docs/EVIDENCE.md` по фактическим данным.

## 13. Unit-тесты и проверка кода через Docker

В рабочем образе установлены зависимости сервиса. Для pytest и Ruff используется отдельный временный контейнер с подключёнными исходниками. Основной контейнер не меняется; устанавливать Python или тестовые пакеты на компьютер не требуется.

Выполнить из корня проекта:

```bash
docker compose run --rm --no-deps \
  --user 0 \
  --volume "$PWD:/workspace:ro" \
  --workdir /workspace \
  --entrypoint sh \
  agent -ec '
    python -m pip install -r requirements-dev.txt -c requirements.lock
    python -m pytest -q -p no:cacheprovider --basetemp=/tmp/bank-agent-pytest
    python -m ruff check --no-cache .
    python -m ruff format --check --no-cache .
  '
```

Зависимости устанавливаются во временный контейнер, который удаляется после завершения. Исходники подключаются только для чтения; временные файлы pytest создаются в `/tmp`. Для первой установки пакетов нужна сеть, сами тесты GigaChat не вызывают.

Ожидается **42 passed**, успешная проверка Ruff и отсутствие файлов, требующих форматирования. TestClient используемой версии Starlette может вывести предупреждение о будущей замене httpx на httpx2; это не ошибка теста.

Тесты проверяют права, повторы, конкурентные запросы, атомарность, срок карточки, лимиты, восстановление незавершённого запроса и блокировку принудительного вызова действия. Отдельно проверены схемы GigaChat, role=function, functions_state_id и чтение usage. Проверка таймаута запускает зависший дочерний процесс и проверяет его завершение.

## 14. API и ограничения

| Endpoint | Назначение |
|---|---|
| POST /sessions | Создать диалог, получить session_id |
| POST /sessions/{id}/messages | Отправить text и необязательное action_intent=flag_subscription |
| POST /sessions/{id}/confirm | Передать action_id и decision=approve/reject |
| GET /sessions/{id} | Получить историю, pending, пометки, квитанции и диагностику последнего запуска |
| GET /health | Проверить запуск сервиса |

Клиентские endpoint требуют Bearer-токен. messages и confirm также требуют Idempotency-Key. Скрипт demo.py формирует его автоматически; `--key` задаёт конкретный ключ для проверки повтора. Счёт и клиент не принимаются в теле сообщения.

Лимиты по умолчанию: 6 шагов модели, 8 вызовов инструментов, 30 000 токенов, 45 секунд на запрос и 2000 символов в сообщении. Вызов модели ограничен 15 секундами и выполняется в отдельном процессе, который завершается при превышении времени. Лимиты настраиваются в `.env`.

До вызова модели используется консервативная верхняя оценка по UTF-8-байтам, после ответа — usage провайдера. У заглушки usage оценивается и явно помечается. История сокращается целыми ходами, без потери пар вызов/результат; pending и квитанции хранятся отдельно.

Используется один worker. Для нескольких экземпляров сервиса потребуется распределённая блокировка.

Поддерживается CSV с готовыми категориями: положительные суммы — расходы, отрицательные — поступления. Подписки и дубли определяются эвристически. PDF, автоматическая категоризация и подключение к банку не реализованы. Все приложенные банковские операции синтетические.

TLS-проверка включена. Корневой сертификат из `GIGACHAT_CA_BUNDLE_FILE` добавляется к системным доверенным сертификатам; в Compose путь задан как `/app/certs/russian_trusted_root_ca_pem.crt`. Инструкция провайдера: [сертификаты GigaChat](https://developers.sber.ru/docs/ru/gigachat/certificates).

## 15. Ошибки и диагностика

| HTTP | Ситуация и действие |
|---|---|
| 401 | Нет действующего токена. Проверить AUTH_TOKENS и выбранного клиента |
| 404 | Сессия отсутствует или чужая. Проверить SID и клиента |
| 409 | Сессия занята, ожидается подтверждение, карточка устарела либо возник конфликт ключа или решения |
| 422 | Ошибка схемы или лимит шагов, инструментов, токенов, контекста |
| 429 | Превышена частота запросов. Выждать минуту либо настроить RATE_LIMIT и пересоздать контейнер |
| 503 | Модель недоступна, ответ некорректен или истекло время запроса. Проверить ключ, модель, сеть и trace |

Ошибки содержат `code`, понятное сообщение и `request_id`. Stack trace и реквизиты доступа клиенту не передаются.

Для повтора одного запроса использовать прежний Idempotency-Key и то же тело. После завершившейся ошибки и устранения её причины отправить новое намерение с новым ключом: сохранённый ответ по старому ключу остаётся прежним.

При падении процесса посреди запроса повторить его с исходным ключом. Агент загрузит checkpoint и не добавит user-сообщение второй раз. Просроченный запрос завершится ошибкой, после чего можно отправить новый. Подтверждённое действие не зависит от дальнейшего вызова модели.

Журнал контейнера:

```bash
docker compose logs --tail=100 agent
```

Последние события основного сервиса:

```bash
docker compose exec -T agent tail -n 30 /app/var/trace.jsonl
```

События runner находятся в отдельных каталогах `/app/var/scenarios/`, путь печатается после прогона.

Если порт 8000 уже занят, проверить работающие контейнеры:

```bash
docker ps
```

Сначала определить и остановить старый экземпляр проекта. Удаление папки с исходниками само по себе не останавливает контейнеры.

## 16. Остановка и данные

Остановить контейнеры, сохранив volume:

```bash
docker compose down
```

Снова запустить:

```bash
docker compose up -d --wait --wait-timeout 120
```

Полный сброс демонстрационных данных удаляет диалоги, карточки, пометки и локальные результаты runner из volume:

```bash
docker compose down -v
```

Этот сброс применяется только когда данные больше не нужны. Сохранённые в репозитории отчёты `docs/evidence/` остаются на компьютере.


Подробные контракты: [docs/SPEC.md](docs/SPEC.md). Короткий порядок демонстрации: [docs/DEMO.md](docs/DEMO.md).

Справка Docker: [Compose up](https://docs.docker.com/reference/cli/docker/compose/up/), [Compose exec](https://docs.docker.com/reference/cli/docker/compose/exec/), [Compose run](https://docs.docker.com/reference/cli/docker/compose/run/).
