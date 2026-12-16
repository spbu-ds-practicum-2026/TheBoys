# Музыкальный мессенджер (TheBoys)

Распределённый музыкальный мессенджер с гарантированной доставкой сообщений, реплицированным хранилищем треков и автоматическим обнаружением отказов.
Подробная архитектура, протоколы и технические сценарии описаны в [Техническом решении](docs/tr.md).

## Структура проекта
- `services/app/` — узел веб-приложения (FastAPI, Jinja2 + HTMX, WebSocket, статика, тесты)
- `services/storage/` — узлы реплицированного хранения MP3, воркер восстановления реплик и скрипт наполнения каталога (`seed`)
- `infra/` — конфигурации инфраструктуры (балансировщик Nginx, SQL-схема и миграции PostgreSQL)
- `docs/` — ТР (техрешение), архитектурные схемы и спецификации
- `.github/` — шаблоны задач и PR. Автоматический CI не подключён.

---

## Запуск системы

Docker Compose одной командой разворачивает **полный кластер системы**:
- СУБД **PostgreSQL 16** с версионируемыми миграциями схемы данных (`0001`–`0003`);
- Обратный прокси-балансировщик **Nginx 1.30.7** с блокировкой внутренних API (`/internal/*`), проксированием WebSocket и динамическим обнаружением узлов приложения;
  > **Архитектурное примечание:** Nginx динамически распределяет трафик и изолирует отказы узлов приложения, однако сам по себе в данной базовой конфигурации Compose (как и PostgreSQL) запускается в единственном экземпляре без резервирования и остаётся единой точкой отказа (SPOF).
- **2 взаимозаменяемых узла приложения (`app`, `scale: 2`)** — FastAPI с веб-интерфейсом мессенджера и аудиоплеера (Jinja2 + HTMX), аутентификацией по подписанным cookie, транзакционной доставкой сообщений через WebSocket, межузловым `/internal/deliver` и потоковой выдачей аудио с поддержкой `Range`;
- **3 узла хранения (`storage`, `storage-2`, `storage-3`)** — внутреннее HTTP-хранилище неизменяемых MP3-реплик на изолированных Docker-томах с проверкой контрольных сумм SHA-256 и токенов ограждения;
- **2 фоновых воркера (`worker`, `scale: 2`)** — обработка очереди `jobs` в PostgreSQL с арендой (`lease`) и токенами ограждения для автоматического восстановления потерянных реплик;
- **Наполнение каталога (`seed`)** — одноразовая идемпотентная загрузка двух демотреков («Boysic Demo» и «Маяк») по две реплики каждого после готовности PostgreSQL и всех узлов хранения.

### 1. Настройка окружения и секретов

Для проекта предусмотрено два режима конфигурации секретов:

1. **Локальный режим разработки (Local Development):**
   По умолчанию Docker Compose содержит тестовые плейсхолдеры (`SESSION_SECRET`, `INTERNAL_SECRET`, пароль БД) исключительно для быстрого локального запуска разработчиком «из коробки». **Данные значения по умолчанию являются общеизвестными тестовыми заглушками и категорически не подходят для открытых сетей и общего доступа.**

2. **Боевой/стейджинг режим (Production/Staging):**
   Для любого общего или рабочего окружения обязательно скопируйте файл конфигурации и сгенерируйте уникальные 32-байтные криптографические ключи, чтобы исключить компрометацию сессионных cookie:
   ```bash
   cp .env.example .env
   # Генерация уникальных секретов:
   python -c "import secrets; print('SESSION_SECRET=' + secrets.token_hex(32))"
   python -c "import secrets; print('INTERNAL_SECRET=' + secrets.token_hex(32))"
   ```

### 2. Запуск контейнеров

Стандартная команда запуска автоматически поднимает весь кластер (PostgreSQL, 2 узла `app`, 3 узла `storage*`, 2 воркера `worker`, одноразовый `seed` и Nginx):

```bash
# Старт всей системы со сборкой образов:
docker compose up --build

# Фоновый запуск:
docker compose up -d
```

- **Порядок готовности:** `app`, `storage*` и `worker` ждут готовности PostgreSQL; `seed` ждёт `healthy` от PostgreSQL и всех трёх узлов хранения; Nginx ждёт `healthy` от `app`.
- **Распределение нагрузки:** Каждый узел `app` автоматически получает уникальный `node_id` (на основе hostname контейнера). Nginx динамически балансирует трафик между экземплярами через Docker DNS (`resolver 127.0.0.11 valid=5s`).
- **Отказоустойчивость:** При остановке одного узла `app`, одного узла `storage` или одного `worker` система продолжает работу; недостающие реплики восстанавливаются воркерами автоматически.
- **Дополнительное масштабирование:** При необходимости число узлов приложения можно увеличить на лету:
  ```bash
  docker compose up --scale app=3 -d --no-recreate
  ```

Входная точка через балансировщик Nginx:
- **Веб-интерфейс и HTTP/WebSocket API:** `http://localhost` (или `http://localhost:8080`, если задан `NGINX_PORT=8080` в `.env`);
- **Проверка доступности балансировщика:** `http://localhost/nginx-health`;
- **Проверка доступности узла приложения:** `http://localhost/health`;
- **Прямой доступ к PostgreSQL:** `127.0.0.1:5432` (доступ ограничен `localhost` в целях безопасности; порты `app`, `storage*` и `worker` наружу не публикуются).

### 3. Управление миграциями базы данных

Схема базы данных версионируется в каталоге `infra/postgres/migrations/`.

- **Создание с нуля (пустой том):**
  При первом запуске на чистом томе `init.sql` автоматически создает актуальную схему (все таблицы, индексы, CHECK-ограничения) и регистрирует примененные миграции в таблице `schema_migrations`.

- **Обновление существующей базы без потери данных:**
  При изменении структуры схемы выполните миграции одной из команд:
  ```bash
  # Из контейнера PostgreSQL (рекомендуемый способ, строгая атомарность --single-transaction):
  docker compose exec -T postgres sh /docker-entrypoint-initdb.d/migrate.sh

  # Либо через Python-раннер миграций:
  python -m infra.postgres.migrate apply
  ```
  Просмотр статуса миграций:
  ```bash
  python -m infra.postgres.migrate status
  ```

---

## Тестирование

[План проверок](docs/testplan.md) и [пример CI](infra/ci-workflow-sample.yml). Команды для Bash из корня проекта, Python 3.12, Node.js 22+, Docker Compose 2.24.4+. Для тестов используйте отдельную оболочку со стандартными настройками БД.

```bash
python -m pip install -r services/app/requirements-dev.txt
# 1. Локально без подключения к работающему стенду
unset DATABASE_URL TEST_DATABASE_URL
export TEST_NGINX_URL=http://127.0.0.1:1 NGINX_URL=http://127.0.0.1:1
python -m pytest services/app/tests/ --ignore=services/app/tests/test_infra.py --ignore=services/app/tests/test_e2e_and_chaos.py -k "not nginx_dynamic_scaling" -v

# 2. Клиентские JS-тесты (Node.js 22+):
node --test services/app/tests/js/*.test.mjs

# 3. Тесты приложения, хранилища и межузлового восстановления на ОТДЕЛЬНОЙ PostgreSQL
#    (не запускайте их поверх БД живого Compose-кластера; для тестов штатного JS-клиента нужен Node.js 22+):
# Отдельные контейнеры, сеть, тома и порты. В Git Bash на Windows разделитель файлов — ;
export COMPOSE_PROJECT_NAME=theboys_audit NGINX_PORT=18080
export COMPOSE_FILE="docker-compose.yml:infra/compose.audit.yaml"
if [[ "$OSTYPE" == msys* ]]; then export COMPOSE_FILE="docker-compose.yml;infra/compose.audit.yaml"; fi
docker compose up -d --wait postgres
# Один раз на новом томе
docker compose exec -T postgres createdb -U theboys_user theboys_test
PG_TEST_URL="postgresql://theboys_user:theboys_secret_pass@127.0.0.1:25432/theboys_test"

# 3a. Применение миграций к отдельной тестовой БД (DATABASE_URL передаётся только миграциям):
DATABASE_URL="$PG_TEST_URL" python -m infra.postgres.migrate apply

# 3b. Общий набор тестов приложения, хранилища и двухпроцессных A/B сценариев
#     (передаётся ТОЛЬКО TEST_DATABASE_URL — без экспорта DATABASE_URL, чтобы in-memory тесты не переключались на БД):
TEST_DATABASE_URL="$PG_TEST_URL" \
python -m pytest services/app/tests/test_app_integration.py \
       services/app/tests/test_music_storage.py \
       services/app/tests/test_cross_node_concurrency.py \
       services/app/tests/test_cross_node_client_recovery.py \
       services/app/tests/test_failover_and_reconnection.py -v

# 3c. Отдельный прогон live PostgreSQL тестов конкурентности и failover, требующих DATABASE_URL:
DATABASE_URL="$PG_TEST_URL" \
TEST_DATABASE_URL="$PG_TEST_URL" \
python -m pytest services/app/tests/test_cross_node_concurrency.py \
       services/app/tests/test_failover_and_reconnection.py \
       -k "live_postgres" -v

unset TEST_NGINX_URL NGINX_URL
# 4. Инфраструктурные, E2E-, chaos-тесты и динамическое масштабирование на ЧИСТОМ стенде Compose:
# ВНИМАНИЕ! Удаляет все тома PostgreSQL и MP3 тестового проекта, включая theboys_test.
# Только для одноразового стенда с указанным выше COMPOSE_FILE.
docker compose -p theboys_audit down -v
docker compose up -d --build
docker compose wait seed

TEST_DATABASE_URL="postgresql://theboys_user:theboys_secret_pass@127.0.0.1:25432/theboys" \
TEST_NGINX_URL="http://127.0.0.1:18080" \
NGINX_URL="http://127.0.0.1:18080" \
python -m pytest services/app/tests/test_infra.py services/app/tests/test_e2e_and_chaos.py -v

NGINX_URL="http://127.0.0.1:18080" \
python -m pytest services/app/tests/test_failover_and_reconnection.py -k "nginx_dynamic_scaling" -v
```

---

## Как работать в репозитории

1. **Создание ветки:** Создайте ветку от `main`:
   ```bash
   git checkout -b feature/<task-name>
   ```
2. **Разработка:**
   - Пишите сервисы в `services/<service>/`.
   - Инфраструктурный код и оркестрацию ведите в `infra/` и `docker-compose.yml`.
   - Утверждённое ТР (`docs/tr.md`) в рамках локальных PR не меняется без предварительного согласования.
3. **Фиксация изменений:** Пишите понятные коммиты на английском языке в формате Conventional Commits (`feat:`, `fix:`, `ci:`, `test:`).
4. **Тестирование:**
   - Запустите локальные проверки из раздела «Тестирование».
   - Перед созданием PR убедитесь, что тесты проходят и проект собирается в Docker.
5. **Создание Pull Request:**
   - Откройте PR в ветку `main`.
   - Заполните шаблон PR (`.github/PULL_REQUEST_TEMPLATE.md`).
