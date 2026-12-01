# AI-orchestration

Конвейер мультиагентной разработки: **IT Lead → requirements → coder → QA →
security → devops + documentation** с web-дашбордом, колокольчиком уточнений,
реестром агентов (MCP) и ночным ретро-циклом. Прислал задачу через дашборд —
получил проверенный артефакт в git-репозитории результатов.

Работает на одном хосте (Debian 12+ / Ubuntu 24), PostgreSQL или SQLite.

## Установка

Ставится одним самодостаточным файлом `deploy/provision.sh`: он ставит
зависимости ОС (git/curl/rsync через apt/dnf/yum/apk), клонирует этот
репозиторий с GitHub, генерирует `.env` и `opencode.json`, вызывает
`deploy/install.sh` и в финале заводит self-E2E задачу через весь конвейер.
Идемпотентен: повторный запуск = переконфигурация/апгрейд.

### Вариант 1 — прямо на хосте (без управляющей машины)

Зайти на целевой хост по ssh под root и выполнить:

```bash
# 1. забрать установщик (единственный нужный файл)
curl -fsSL https://raw.githubusercontent.com/in40/ai-orchestration/v0.5.11/deploy/provision.sh -o /tmp/provision.sh
# нет curl? wget -O /tmp/provision.sh <тот же url>; совсем голо — скопировать
# файл любым способом (scp с ноутбука, paste)

# 2. настройки (см. таблицу ниже)
export LLM_PROVIDER_URL=http://LLM-ХОСТ:8081/v1/chat/completions
export LLM_MODEL=имя-модели
export USE_POSTGRES=false          # true = PostgreSQL
# опционально — общий results-репозиторий (иначе заведётся локальный
# bare-репо в /opt/ai-orchestration/data/mcp-results.git, ключи не нужны):
# export MCP_GIT_REPO_URL=ssh://user@results-хост/home/user/mcp-results.git
# export RESULTS_SSH_KEY_B64=$(base64 -w0 /root/.ssh/id_ed25519)
# опционально — адрес наружу (по умолчанию первый IP хоста; нужен при NAT,
# нескольких интерфейсах или если хотите DNS-имя):
# export DEPLOYMENT_HOST=публичный-ip-или-dns

# 3. запуск (от root)
bash /tmp/provision.sh
```

Готово через ~10–15 минут: `E2E PASS - dashboard: http://ХОСТ:5173`.

### Вариант 2 — удалённо с управляющей машины

```bash
scp deploy/provision.sh root@ХОСТ:/tmp/
ssh root@ХОСТ "bash -lc 'export LLM_PROVIDER_URL=... LLM_MODEL=... \
  MCP_GIT_REPO_URL=... DEPLOYMENT_HOST=... USE_POSTGRES=false; bash /tmp/provision.sh'"
```

Пример готового запуска для своей сети — `deploy/provision.lan.example.sh`
(скопируйте и подставьте свои адреса; ключ держите вне git).

### Вариант 3 — совсем вручную (без provision.sh)

Если нужен полный контроль каждого шага:

```bash
apt-get install -y git curl rsync      # или dnf/yum/apk
git clone https://github.com/in40/ai-orchestration && cd ai-orchestration
cp .env.example .env                   # заполнить LLM_*, MCP_GIT_REPO_URL,
                                       # DEPLOYMENT_HOST, POSTGRES_*
./deploy/install.sh                    # идемпотентен; повтор после git pull = апгрейд
```

Устанавливает то же самое, но без генерации `.env`/`opencode.json`,
ssh-ключа results-репо и self-E2E — см. разделы «Конфигурация» и «Проверка»
в [DEPLOY.md](DEPLOY.md).

### Переменные окружения

| Переменная | Что |
|---|---|
| `LLM_PROVIDER_URL` | OpenAI-совместимый chat endpoint (планировщик, гейты, ретро) |
| `LLM_MODEL` | модель для конвейера |
| `DEPLOYMENT_HOST` | адрес хоста для публичных URL деплоев (иначе — первый IP) |
| `USE_POSTGRES` | `true` (по умолчанию) или `false` = SQLite без сервера БД |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` | только при `USE_POSTGRES=true`; по умолчанию локальный кластер `127.0.0.1:5432/mcp_registry/postgres` — установщик сам ставит сервер и создаёт роль/БД. Не-локальный `POSTGRES_HOST` = **внешний** кластер: локальный сервер не ставится, роль и БД должны быть уже созданы вашим админом |
| `POSTGRES_PASSWORD` | для локального генерируется, если не задан; для **внешнего обязателен** |
| `MCP_GIT_REPO_URL` | git-репозиторий артефактов (`results/<task>/`): ssh-url или любой путь, который понимает git. По умолчанию создаётся **локальный bare-репозиторий** на хосте (`$ORCH_DIR/data/mcp-results.git`) — настраивать не нужно |
| `RESULTS_SSH_KEY_B64` | только для удалённого results-репо: base64 приватного ключа с правом push на него |

Опционально: `SECURE_SEARCH_URL` (поиск для coder'а), `IMAGE_API_BASE`
(генерация картинок), `REPO_REF` (ветка, по умолчанию `v0.5.11`),
`ORCH_DIR` (каталог установки, по умолчанию `/opt/ai-orchestration`).

Фактически безальтернативны только `LLM_PROVIDER_URL` + `LLM_MODEL`: остальное
либо имеет рабочие дефолты (SQLite, локальный results-репозиторий, первый IP),
либо отключается.

## Что поднимается (9 сервисов)

| Сервис | Порт | Роль |
|---|---|---|
| mcp-registry | 3031 | реестр агентов (heartbeat 30s, self-heal) |
| mcp-implementation-engineer | 3060 | coder (opencode или per-file fallback) |
| mcp-it-lead | 3061 | оркестратор конвейера |
| mcp-requirements-engineer | 3062 | декомпозиция требований |
| mcp-team-management | 3063 | состав команды |
| mcp-devops-release-engineer | 3071 | деплой артефактов (docker + nginx edge :3080) |
| mcp-qa-engineer | 3072 | QA-гейт (тесты, visual) |
| mcp-security-reviewer | 3073 | security-гейт |
| mcp-documentation-engineer | 3074 | авто-доки по задаче (arc42/Diátaxis) |
| web-ui | :8000 + :5173 | дашборд (backend + vite frontend) |

Плюс systemd-таймеры `mcp-retro-observer` (ночное ретро) и
`mcp-deployment-warden` (watchdog деплоев).

## Проверка после установки

```bash
curl -s localhost:8000/api/tasks | head -c 200     # web-ui backend
curl -s -X POST localhost:3061/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 200   # IT Lead
```

Дашборд: `http://DEPLOYMENT_HOST:5173` → создать задачу «python script,
prints date» → дождаться `done`.

### Проверка задачи «гейты приёмки done» (эта поставка)

```bash
python -m pytest it-lead-mcp-server/tests -q   # 35 тестов, incl. гейт-кейсы
python -m pytest -q                            # то же дерево, скоуп из pytest.ini
python result.py                               # self-check гейта: 4 сценария
```

Файл `result.py` — самодостаточная (stdlib-only, import-safe) копия логики
гейта из `it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py`
(`_done_gate`); переключатели `.env`: `ACCEPTANCE_REQUIRE_ARTIFACT`,
`ACCEPTANCE_REQUIRE_PRODUCT_DIFF` (по умолчанию включены).

**Смоук-контракт для QA (`kind=cli`):** `install=""`,
`run="python -m pytest -q it-lead-mcp-server/tests"` — тесты задачи поднимаются
без третьесторонних пакетов (см. ниже), `python result.py` проходит как
standalone-проверка.

Две правки, из-за которых проверка артефакта раньше падала не на коде гейта:

- `pytest.ini` — `python -m pytest -q` от корня дерева собирал все
  legacy-скрипты `test_*.py`; `devops-release-engineer-mcp-server/test_port_detection.py`
  вызывает `exit(0)` на импорте и ронял весь прогон с
  `INTERNALERROR: SystemExit: 0`. Теперь сбор огранизован на `testpaths =
  it-lead-mcp-server/tests` (легаси-скрипты и `mcp-std-coder/**/tests` — не
  часть приёмки этой задачи).
- `it_lead_mcp_server/__init__.py` — импортировал `server` (а через него
  fastapi/uvicorn/requests) eagerly, поэтому импорт любого utils-модуля падал
  в чистом venv с одним pytest. Инициализация стала ленивой (PEP 562
  `__getattr__`), публичные имена не изменились; `tests/conftest.py`
  дополнительно подставляет inert-заглушку `requests`, если пакета нет.

## Далее

- [DEPLOY.md](DEPLOY.md) — требования к хосту, конфигурация `.env`, SQLite
  fallback, HTTPS для уведомлений, промоушен сервисов (`promote-service`),
  бэкап/откат.
- Структура: `systemd/` — юниты сервисов (единственный источник правды,
  ставятся `deploy/install.sh`); `deploy/provision.sh` — bootstrap хоста;
  `*-mcp-server/` — агенты; `it-lead-mcp-server/web-ui/` — дашборд;
  `scripts/promote_service.py` — превращение deliverable в ставящийся сервис.

## Visual assets

Сгенерированных изображений нет: задача (гейты приёмки задач в
`it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py`) — чистый
backend, UI не затрагивается — существующая графика дашборда (CSS/SVG)
достаточна.
