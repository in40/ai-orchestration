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

## Бинарные артефакты (`artifact_kind=binary`)

Задача «файл на устройство» (APK, CLI-бинарник, container-only образ) не
деплоится как веб: конвейер определяет `artifact_kind` детерминированно
(флаг формы → ключевые слова описания → `web-service` по умолчанию), и для
`binary` стадии deploy / healthcheck / visual_review / client-acceptance
**не вызываются** — в activity вместо `deploy_done` пишется
`artifact_published`.

Собранный файл копируется в дерево результатов задач и отдаётся по HTTP
web-ui бэкендом (тот же образец, что и `/shots`):

| Путь | Значение |
|---|---|
| `ARTIFACTS_DIR/<task>/<file>` | корень из `.env` (`.env.example`), не хардкод |
| `GET /artifacts/<task>/<file>` | смонтированный каталог (read-only, скачивание) |

В metadata задачи публикуются `artifact_url`, `artifact_sha256`,
`artifact_size`, `artifact_filename` + `artifact_zip_url`, `artifact_zip_sha256`:
рядом с бинарником создаётся `<file>.zip` (stdlib `zipfile`, один файл
внутри) — MIUI-браузер молча блокирует прямую загрузку `.apk`, а zip
скачивается нормально. В диалоге истории задачи блок **«Артефакт»** показывает
ссылку на скачивание + SHA-256 (с копированием) + размер, а рядом — ссылку
«скачать zip (для телефонов, блокирующих apk)»; она видна только когда у
задачи есть `artifact_zip_url` (старые задачи без zip не меняются). После
удаления задачи файлы пургируются вместе с ней (как task-files), а в
диалоге остаётся хеш/размер при `available=false`.

**Уведомление в колокольчик (`notify_done`).** После публикации бинарного
артефакта конвейер сам зовёт заказчика: в metadata задачи пишется запись
`notifications` — типа `notify_done`, **ответа не требует** («APK готов:
<file> (<размер>)» + кликабельная **абсолютная** ссылка на `.zip`, чтобы
можно было отправить себе на телефон). Механика та же, что у уточнений:
`get_pending_clarifications` → `/api/clarifications/pending` → колокольчик.
Идемпотентно по `task_id+sha256`: ретраи и повторная публикация тех же
байт зовут один раз; задачи без артефакта не меняются. Абсолютный base —
только из env: `ARTIFACT_PUBLIC_BASE_URL`, иначе `http://DEPLOYMENT_HOST:
DEPLOY_EDGE_PORT` (`product_deploy`), хардкода нет
(`artifact_publish.public_base_url`). В блоке «Артефакт» карточки задачи
тот же абсолютный URL показан отдельной строкой с кнопкой «копировать
ссылку» (новые поля `public_url`/`public_zip_url` в `artifact` из
`get_task_history`); относительные href оставлены как есть — прокси
работает.

Тесты: `python -m pytest it-lead-mcp-server/tests -q`
(публикация фикстуры — url+sha256+размер сходятся; отсутствие вызовов
deploy-стадий для binary; очистка при удалении задачи).

## Деплой продуктов: стабильный URL, декларативный env, уборка старого

Постмортем «дневника давления» (:3080/task-<id>/ привязывал URL продукта к id
задачи; перевыкатка на новом образе теряла runtime-переменные; старые прод-
контейнеры копились живыми). Три исправления, код —
`it_lead_mcp_server/utils/product_deploy.py` + deploy-стейдж в
`utils/task_assignment.py` (`_product_env_file`, `_promote_product_alias`,
`_deploy_multifile(env_file=...)`):

1. **Стабильный алиас.** У продукта появляется URL по имени: `/bp-diary/`.
   После healthcheck нового контейнера IT-Lead генерирует
   `/etc/nginx/mcp-deployments/<alias>.conf` (шаблон —
   `deploy/nginx/products.conf`) с `proxy_pass` на порт ТЕКУЩЕГО прод-
   контейнера, `nginx -t && nginx -s reload`, старый task-URL остаётся
   редиректом 301 на алиас, и только потом гасится старый контейнер.
2. **Декларативный env.** Runtime-переменные продукта живут в `.env` хоста как
   `PRODUCT_<NAME>_ENV_<VAR>` (секреты не коммитятся); каждый деплой
   материализует их в `--env-file` (0600, каталог `PRODUCT_ENV_DIR`) и devops
   стартует контейнер с `docker run --env-file`, а не с запечённым в образ env.
3. **Уборка.** При успешном healthcheck того же продукта предыдущий его
   контейнер останавливается (`docker stop` + `rm`), событие `deploy_retired`
   в activity; контейнеры `test-*` не трогаются. Текущий контейнер продукта
   хранится в колонках `products.deploy_*` (ALTER TABLE по конвенции products.py).

Задачи **без** `product_id` (одноразовые превью) деплоятся как раньше: task-URL,
без алиаса, env-file и уборки. Хост/порт только из `.env`: `DEPLOYMENT_HOST`,
`DEPLOY_EDGE_PORT` (3080), `MCP_EDGE_CONF_DIR`, `PRODUCT_ENV_SOURCE`.

Импорт devops-хендлера больше не падает под не-root пользователем (QA-раннер):
файл логов `DEPLOYMENT_LOG_FILE` (по умолчанию `/tmp/devops_deployment.log`)
создаётся толерантно — при отсутствии прав на запись лог идёт только в консоль.
Набор тестов зелёный и под root, и под не-root раннером: watchdog-тесты больше
не пишут в `/tmp/oc-builds/` (песочница через `tempfile.gettempdir` → `tmp_path`,
та же конвенция, что в `test_artifact_publish.py`).

Тесты: `python -m pytest it-lead-mcp-server/tests -q`
(генератор nginx-локаций и переключение порта, rollback при `nginx -t` fail,
`nginx -t` на реально сгенерированных локациях (тест пропускается, если nginx
не установлен), выбор env-источника `PRODUCT_<NAME>_ENV_*`, `--env-file` в
`docker run`, `/api/config`-заглушка получает переменную из `--env-file` после
смены образа, retire только своего продукта, нет product_id → поведение не
меняется).

## Реестр рантаймов продуктов (вкладка Deployments)

Продукт — не «разовый деплой задачи»: его контейнер закреплён за продуктом и
управляется с секции «Продукты», а не из «задачного мусора».

- Колонки `products.deploy_container / deploy_port / deploy_url /
  deploy_task_id / deploy_alias` гарантируются идемпотентным ALTER при
  импорте/использовании `products` и `product_deploy`
  (`product_deploy.ensure_schema`).
- `product_deploy.adopt_existing_deployments(conn, log_activity=None)` —
  backfill (исправлен регресс PR #37): принимает контейнер-кандидат только если
  он **запущен** (state из `docker ps`, а не inspect остановленного) **и** его
  порт из `HostConfig.PortBindings` реально слушает (`port_is_listening`);
  среди нескольких живых кандидатов берёт контейнер самой свежей задачи
  продукта по `created_at`, а не последний по имени/id. Продукт с **валидным**
  `deploy_container` (существует и running) не трогает и алиас не перегенерирует.
  Перед записью сверяет порт: если он уже слушается живым контейнером ДРУГОГО
  продукта — это конфликт, пишется событие `alias_port_conflict` в activity
  задачи-кандидата и никаких записей в `products`. `test-*` контейнеры в
  продукты не бэкфиллятся. Запускается при старте web-ui-backend и перед каждым
  `GET /api/deployments`. flux2-image-studio (products.id=2) после backfill
  виден в «Продукты» с кнопкой start.
- MCP-инструменты IT Lead: `adopt_existing_deployments`,
  `list_product_runtimes`, `get_product_runtime`, `control_product_runtime`,
  `get_task_titles`, `deploy_product`.
- Web-ui backend (прокси к IT Lead, docker вызывается только на его стороне):
  - `GET /api/products/runtimes` — строки секции «Продукты» (после backfill;
    у продукта с незавершённой задачей-деплоем стоит `deploy_pending`);
  - `GET /api/products/{id}/runtime` — `{container, status(running/degraded/
    exited/none), url, port}`, у `degraded` есть `reason` — текстовая причина
    для тултипа;
  - `POST /api/products/{id}/runtime/{start|stop|restart}` — docker
    start/stop/restart контейнера продукта (таймаут 90s, ошибки — понятным
    текстом, HTTP 502). Тело `{"force_new_port": true}` — переехать на
    ближайший свободный порт пула, даже если сохранённый выглядит рабочим
    (кнопка «Переехать на свободный порт»); ответ содержит `port` и `rebound`;
  - `POST /api/products/{id}/deploy` — «Задеплоить»: 400 `в репозитории нет
    кода`, если в mirror_url нет коммитов; 409 `продукт уже задеплоен,
    используйте start/restart` при запущенном контейнере; идемпотентно — при
    активной задаче-деплое возвращает её `task_id`; иначе создаёт задачу через
    тот же assign-механизм, что `POST /api/tasks/assign` (context:
    `product_id`, `deploy_after_implementation=true`, `spec_first=false`,
    `visual_assets=forbid`), ответ `{task_id, status:'queued'}`;
  - `GET /api/deployments` — джойнит `title` из `task_registry` в каждую
    строку.
- Вкладка Deployments: секция «Продукты» (статус-чип, чип `deploy pending`,
  кликабельный стабильный URL, кнопка «Задеплоить» (🚀) для продуктов без
  контейнера — подтверждение, POST, Snackbar с кликабельным `task_id` →
  `TaskDetails`, текст ошибки 400/409 в Snackbar; start/stop/restart с
  подтверждением на stop) и «Задачные деплои»
  (таблица как была) + «Остановить всё, кроме продуктов» — останавливает
  запущенные `deploy-task-*`, не перечисленные в `products.deploy_container`;
  `test-*` не трогает; в обеих секциях task_id — ссылка на карточку задачи
  (`TaskDetails.jsx`) с тултипом-заголовком.
- **Честный статус и переезд на свободный порт** (живой случай flux2-image-studio:
  внешний процесс занял :5001, `docker restart` поднял контейнер БЕЗ
  `PortBindings`, nginx-алиас отдавал 404 чужого процесса, UI показывал
  «running»):
  - `product_deploy.port_free(port, ignore=())` — порт свободен, только если на
    `127.0.0.1:port` никто не принимает TCP (`port_is_listening`, socket
    connect) **и** ни один running-контейнер docker его не публикует
    (`docker ps --format {{.Names}}\t{{.Ports}}`, `docker_published_ports`).
    Вызывается перед `docker start`/`docker run` продукта; `ignore` — собственный
    контейнер продукта (его порт при рестарте переезжать не нужно).
  - `PORT_POOL` env — пул хостовых портов для продуктов, включительно
    `lo-hi`, дефолт `5010-5099` (`DEFAULT_PORT_POOL`); синтаксис
    `5010-5099` или `5010,5020-5030` (`port_pool`, `pool_ports`,
    `pool_description`).
  - `rebind_product_port(conn, product_id, log_activity=None, force=False)` —
    занятый порт: `pick_free_port` берёт ближайший свободный из пула,
    `recreate_container_on_port` делает `docker rm -f` + `docker run -d` тем же
    образом с `-p 127.0.0.1:<новый>:<контейнерный>` и `--env-file` продукта,
    `apply_alias` перегенерирует nginx-алиас, `remember_deployment` обновляет
    `products.deploy_port/deploy_url/deploy_alias`, в activity задачи пишется
    событие `port_rebound`. Весь пул занят — `{"success": false, "error":
    "весь пул 5010-5099 занят - освободите порт или расширьте PORT_POOL"}`.
  - `runtime_status(container, port, state)` — `running` только при трёх
    условиях: контейнер running, `HostConfig.PortBindings` непуст и порт
    отвечает TCP; иначе `degraded` (с `reason` от `degraded_reason` — «порт не
    привязан» / «порт не отвечает»). Ложного `running` больше нет.
  - UI: для `degraded` — жёлтый чип с подсказкой в `title` (текст `reason`) и
    кнопка «Переехать на свободный порт» → `POST /api/products/{id}/runtime/start`
    с `{"force_new_port": true}`.
- Тесты: `it-lead-mcp-server/tests/test_product_runtime.py` (backfill по
  фиктивному `docker ps`, runtime-эндпоинты с моками, join title, port_free по
  сокету и docker-публикациям, переезд на следующий свободный порт с
  `port_rebound`, `degraded` при пустом `PortBindings` и при неотвечающем
  порте, занятый весь пул — текст ошибки, парсинг `PORT_POOL`, проброс
  `force_new_port` через эндпоинт и MCP-инструмент; docker и `ss`/сокеты
  мокаются полностью). Прогон: `python -m pytest it-lead-mcp-server/tests -q`.

## Продукты: github как источник правды, .187 — резервное зеркало

Корневая ловушка (устаревшее дерево в спеках/сборках, молча откатывающий PR)
закрыта: `products.import_product` больше не сажает новый продукт на
ssh-зеркало `.187`.

- **import**: при наличии `GITHUB_PAT` создаётся/линкуется github-репозиторий
  (`GITHUB_OWNER`, по умолчанию in40) и `mirror_url = work_url = github_url =
  github`. Без PAT фолбэк на `.187` разрешён, но явно: `origin='ssh_fallback'`
  + предупреждение в ответе (не тихо).
- **резервное зеркало**: после импорта/публикации/деплоя github пушится в
  `.187` (`git push --mirror`, `products.sync_backup_mirror`), событие
  `mirror_synced` пишется в `products.activity` (jsonb).
- **консистентность**: `consistency_warnings(mirror, work, github)` — при
  `mirror_url != github_url` (оба заданы) предупреждение «product mirror
  расходится с github (риск stale-tree PR)»; включено в `list_products`
  (бейдж «mirror ≠ github» на карточке Products.jsx) и в ответы import/publish.
- **миграция** (явный запуск, НЕ при старте): `migrate_products_to_github(conn)`
  — продукт на `.187` + github-репо с тем же именем существует → переключение
  URL на github и push в нужную сторону (`migrated_github_seeded` /
  `migrated_github_wins`); репо нет → `needs_github_repo` (ничего не трогается).
  Отчёт `[{id, name, action}]`.
- **runtime-env подсказка**: `env_status` — ожидаемые `PRODUCT_<NAME>_ENV_*`
  из хостового `.env` (`product_deploy.parse_env_file`) + `products.required_env`
  (jsonb, пусто по умолчанию); ТОЛЬКО наличие, значения наружу не уходят.
  На карточке — чип «runtime-env: 2/3 задано» с тултипом незаданных имён.
- MCP-инструменты IT Lead: `check_product_consistency`, `migrate_products`,
  `product_env_status`.
- Web-ui backend: `GET /api/products/{id}/consistency`,
  `GET /api/products/{id}/env-status`, `POST /api/products/migrate`
  (плюс кнопка «Мигрировать на GitHub» на вкладке Products).
- Новые колонки (идемпотентный ALTER в `products._sql`): `activity jsonb`,
  `required_env jsonb`.
- Тесты: `it-lead-mcp-server/tests/test_products_github.py` (github/ssh/psycopg
  мокаются). Прогон: `python -m pytest it-lead-mcp-server/tests -q`.
## Watchdog не режет ожидающих слота (`queued_slot`)

Постмортем flux2-деплоя: задача простояла 13 мин в `queued_slot` (слот занят) и
была убрана stall-watchdog за «тишину» (`watchdog_kill`), а перезапуск не
состоялся — воркспейса ещё нет (`nothing to restart from`). Очередь — это норма
ожидания, а не зависание: у задачи нет ни `agent_step`, ни воркспейса. PR #36
починил только slot-starved путь; здесь починен stall-путь
(`it_lead_mcp_server/utils/task_assignment.py`).

1. **Ранний выход `None`.** `_stall_kill_decision` (сигнатура не менялась:
   `status, md, now, last_step_ts, ws_newest_ts, kill_min=None`) сначала зовёт
   `_build_not_started(md, last_step_ts, ws_newest_ts)` и возвращает `None` —
   такую задачу watchdog не убивает никогда, сколько бы она ни ждала. Признаки
   «сборка не начиналась» (достаточно одного): в activity нет ни одного события
   `build_project`/`build_resumed`/`rework_*` **после** последнего
   `restarted`/`assign`, либо переданный `last_step_ts` пуст/`None` и воркспейс
   отсутствует (`ws_newest_ts is None`). Без activity-лога решение остаётся
   прежним (два сигнала) — регресс #29 сохранён.
2. **Наблюдаемость очереди.** Задача в очереди дольше 30 мин получает событие
   `slot_waiting` раз в `SLOT_WAIT_LOG_SECONDS` (1800 с, не спам) — и в цикле
   ожидания слота (`_slot_wait_for_turn`), и в витке watchdog'а
   (`_slot_wait_visible`, маркер `metadata.slot_waiting_at`). Тишина видна, но
   не наказывается; задачи, ждущие человека (`pending_permission`,
   pending-уточнения), не получают и этого.
3. **Тюнинг и герметичность тестов.** Пороги читаются из env при вызове:
   `STALL_KILL_MINUTES` (10), `SLOT_STARVE_SECONDS` (900),
   `SLOT_WAIT_LOG_SECONDS` (1800). На проде хост экспортирует свои значения
   (например `STALL_KILL_MINUTES=240`), поэтому `test_stall_watchdog_kill.py` и
   `test_stall_watchdog_queued.py` фикстурами пинят дефолты — набор даёт один и
   тот же вердикт там, где бы его ни прогнали.
4. **Зависимость web-ui backend.** `POST /api/tasks/{id}/attachments`
   (`UploadFile = File(...)`) требует `python-multipart` — он был установлен на
   хосте, но отсутствовал в `it-lead-mcp-server/requirements.txt`, поэтому
   чистая установка из requirements не поднимала backend и 4 теста падали на
   сборе. Пин добавлен (`python-multipart==0.0.22`).

Тесты: `it-lead-mcp-server/tests/test_stall_watchdog_queued.py` (queued + 60 мин
тишины → `None`; queued + pending clarification → `None`; нет шагов и нет
воркспейса → `None`; начатая сборка с тишиной → `kill`; `give_up` после 2
киллов; `slot_waiting` раз в интервал, не спам) и
`it-lead-mcp-server/tests/test_stall_watchdog_kill.py` (регресс #29).
Прогон: `python -m pytest it-lead-mcp-server/tests -q`.

## Живой поток на мёртвой сборке: watchdog больше не смотрит на heartbeat

Слепая зона #29/#41: flux2 (галерея) — coder-сессия зависла в 16:26 (0 шагов,
0 правок файлов), pipeline-поток при этом жив (сидит в HTTP-вызове build с
таймаутом 3600 с) и обновляет `last_beat`. `_stall_watch` брал кандидатов по
`last_beat < now() - STALL_KILL_MINUTES`, то есть живой heartbeat означал
«задача здорова», а тишина шагов и воркспейса вообще не анализировалась;
`build_silent` от impl-eng стучал в 16:41 и 16:51, watchdog молчал, слот
освободился сам только через 25 мин. Лечится руками оператора — поэтому чиним.

1. **Кандидаты — все `in_progress`/`rework_in_progress`** (`_stall_watch`):
   фильтр по `last_beat` из запроса убран (`LIMIT 100`), heartbeat остаётся
   только как `idle_s` для наблюдаемости очереди (`slot_waiting`).
2. **Сигнал шагов — из activity, не из heartbeat** (`_stall_act` →
   `_stall_signals`): `last_step_ts` = самый свежий `agent_step` текущего
   запуска; если шагов в этом запуске не было вовсе, тишина считается от
   события, открывшего запуск (`build_project`/`build_resumed`/`rework_*`
   после последнего `restarted`/`assigned`, см. `_run_started_ts`) — иначе
   сборка, не выдавшая ни одного шага, выглядела бы вечно живой.
3. **Оба сигнала заземлены на старт текущего запуска**: файлы и шаги
   предыдущей попытки не считаются; перезапущенную минуту назад задачу
   watchdog не режет за тишину прошлой сборки.
4. **Пороги разделены (AND, как и было):** `kill` только если И шагов нет
   `>= STALL_KILL_MINUTES`, И воркспейс молчит столько же
   (`min(step_idle, ws_idle)` в `_stall_kill_decision`), чтобы не резать
   долгие легитимные LLM-ходы без правок файлов.
5. **Гарды сохранены:** `awaiting_input`, pending-clarifications,
   `pending_permission`, «сборка не начиналась» (`_build_not_started`) — не
   трогаются; лимит 2 авто-килла на задачу (`give_up` → `needs_revision` +
   `watchdog_gave_up`) не менялся.

Тесты: `it-lead-mcp-server/tests/test_stall_watchdog_live_beat.py` (живой
heartbeat + 15 мин тишины шагов/воркспейса → `kill`; живой heartbeat +
свежие правки файлов → `None`; queued без `build_project` + живой heartbeat →
`None` (регресс #41); `awaiting_input` → `None`; плюс виток свипа без
фильтра по `last_beat`) и обновлённый
`it-lead-mcp-server/tests/test_stall_watchdog_queued.py`
(`test_stall_act_still_kills_started_build` теперь молчит по `agent_step`, а
не по heartbeat). Прогон: `python -m pytest it-lead-mcp-server/tests -q`.

## Baseline полного набора pytest при посеве задачи (`baseline_green`)

Свежий пропуск регресса: #44 сломал тесты #42/#43, а гейт этого не увидел —
QA-контракт (решение #34) прицелен только на тесты самой задачи, межзадачные
семантические конфликты ему не видны. Требовать полный прогон всегда нельзя:
на легаси-деревьях он падает по окружению (история с sandbox-тестами).

1. **Baseline при посеве.** `_seed_baseline_pytest` (it-lead,
   `utils/task_assignment.py`) для web-service задач (кроме `binary`) ДО
   сборщика прогоняет полный набор pytest на посеянном базовом дереве
   (поверхностный клон зеркала продукта; для платформенного репо ~10 с,
   потолок `BASELINE_PYTEST_TIMEOUT`, по умолчанию 120 с) и пишет в metadata
   `baseline_green: true/false` + счётчики (`baseline_passed/failed/errors/
   seconds`), в activity — событие `qa_baseline`. Нет дерева / клон упал /
   таймаут → красный (fail-safe: прежний скоуп), задача не страдает.
2. **Правило для планировщика контрактов.** `contract_scope_hint(file_manifest,
   baseline_green)` и блок `BASELINE GREEN/RED` в подсказке QA: при зелёном
   baseline `run` обязан покрывать весь набор (или тесты задачи + полный
   прогон отдельным шагом), падение ЛЮБОГО теста = провал гейта; при красном —
   прежний скоуп-на-задачу. То же правило записано в
   `opencode-agents/contract-planner.md` и в дефолтный контракт QA-хендлеров
   (`_heuristic_contract`: маркер BASELINE GREEN + тесты в дереве →
   `python -m pytest -q` на весь набор).

Тесты: `it-lead-mcp-server/tests/test_baseline_gate.py` (моки прогона: green
baseline → контракт полный; red → скоуп задачи; binary — мимо; счётчики;
дефолтный контракт QA). Прогон: `python -m pytest it-lead-mcp-server/tests -q`.

## Спасение «хода без текстового отчёта» (opencode_run)

Ход reasoning-модели может закончиться без text-части (рассуждения съели
output-бюджет) либо с `outcome != succeeded`, при живой сессии serve. Раньше
это означало ошибку → CLI-фолбэк → слепой перезапуск сборки. Теперь `_via_serve`
шлёт в ту же сессию follow-up (`FOLLOWUP_NO_TEXT`, до `MAX_TEXT_RETRIES = 2`) с
тем же поллингом; CLI-фолбэк остаётся только на смерть транспорта (`_serve_up`
None, сессия выпала из active и новых сообщений нет, таймаут поллинга). При
первом empty text в лог пишется `parts=[...]` (типы content-частей последнего
assistant-сообщения) — он же попадает в `detail` события `build_failed`, если
ретраи не помогли. Follow-up не дублирует работу: если с момента idle-события
добавились сообщения, ждём дальше.

Копии синхронны: `mcp-std-coder/mcp-vibe-coding-agent/dependencies/opencode_run.py`
и `it-lead-mcp-server/it_lead_mcp_server/utils/opencode_run.py`.

Прогон тестов (`requests` замокан, сети нет):

```
python -m pytest it-lead-mcp-server/tests -q
python -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests/test_opencode_followup.py -q
python -m pytest mcp-std-coder/mcp-vibe-coding-agent/tests/test_build_jobs.py -q
python -m pytest it-lead-mcp-server/tests/test_build_job_poll.py -q
```

## Сборка как job (`build_project`)

Раньше `build_project` был блокирующим HTTP-вызовом: it-лид держал один
`requests`-запрос к implementation-engineer (порт 3060) с read timeout 3600, и
легитимная долгая компиляция (NDK/boost/openvpn3 — час и больше) рвала задачу
на живом шаге с `Read timed out`. Теперь сборка — это job, а не таймаут.

Сервер сборки (`mcp-std-coder/mcp-vibe-coding-agent`, реестр jobs —
`dependencies/build_jobs.py`):

- `build_project` по умолчанию отвечает сразу: `{"job_id", "status": "started",
  "task_id"}`; сама сборка крутится в фоновом потоке сервиса.
- Статус: JSON-RPC-тул `build_status` (`{"job_id": ...}`) или plain
  `GET /build/{job_id}` на том же HTTP-транспорте. Ответ:
  `{status: running|done|failed|cancelled, steps_count, last_step,
  files_changed, mtime_newest, error?, result?}` — `result` отдаётся и при
  `failed`, чтобы не потерять `need_info` висячей сборки.
- Внутренний лимит — `BUILD_MAX_SECONDS` из `.env` (дефолт 14400 = 4 часа),
  а не жёсткий час. Превышение job помечает `failed` с явной причиной, сессию
  opencode он убивает.
- `abort_build` (`{"task_id": ...}`) теперь реально останавливает job: снимает
  serve-сессию, убивает дочерние процессы сборки (командная строка которых
  содержит путь воркспейса) и помечает job `cancelled`; ответ содержит
  `jobs_cancelled`.
- Обратная совместимость: `build_project` с `sync: true` выполняется ровно как
  раньше, блокирующим вызовом — `resume_build` и прочие существующие callers
  менять не нужно.

Вызывающая сторона (`it-lead-mcp-server`, `utils/task_assignment.py`):

- `_coder_supports_build_jobs` один раз на эндпоинт смотрит `tools/list`: есть
  `build_status` — работаем job-режимом, нет — прежнее блокирующее обращение с
  `timeout=3600`.
- `_poll_build_job` опрашивает статус каждые `BUILD_POLL_SECONDS` (дефолт 30);
  каждые `BUILD_QUIET_LOG_SECONDS` (дефолт 300) пишет `build_quiet_progress`,
  если шаги/файлы/mtime двигаются, иначе `build_silent` — источник прогресса
  теперь поля статуса job, а не только SSE-активность (в CLI-фолбэке stream
  молчит).
- Цикл не может крутиться вечно: `done`/`failed`/`cancelled` обрабатываются
  штатно, три неудачных опроса подряд (или `status: unknown`, то есть
  implementation-engineer перезапустился и реестр job'ов потерял) дают понятную
  ошибку, а дедлайн `BUILD_MAX_SECONDS + 600` страхует от вечно `running`.

## Visual assets

AI-арт не генерировался: правка колокольчика (task-1796981209932) не требует
новых графических ассетов — крестик «скрыть» (Close) и «Прочитать все»
(DoneAll) взяты из уже подключённого `@mui/icons-material` (SVG), остальное —
CSS/MUI-типографика. Иконки блока «Артефакт» (скачивание, копирование хеша и
абсолютной ссылки) и колокольчика — тоже `@mui/icons-material`. Файлы
`it-lead-mcp-server/web-ui/frontend/bell-fix-*.png` — скриншоты ручной
проверки (доказательства к отчёту), а не арт-ассеты.

## Далее

- [DEPLOY.md](DEPLOY.md) — требования к хосту, конфигурация `.env`, SQLite
  fallback, HTTPS для уведомлений, промоушен сервисов (`promote-service`),
  бэкап/откат.
- Структура: `systemd/` — юниты сервисов (единственный источник правды,
  ставятся `deploy/install.sh`); `deploy/provision.sh` — bootstrap хоста;
  `*-mcp-server/` — агенты; `it-lead-mcp-server/web-ui/` — дашборд;
  `scripts/promote_service.py` — превращение deliverable в ставящийся сервис.

## Дым

[docs/smoke-opencode-245.md](docs/smoke-opencode-245.md)
