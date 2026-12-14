# Платформа AI-оркестрации: как всё устроено на самом деле

Карта системы по состоянию на 2026-12-14. Написана проходом по коду (каждый факт — файл:строка), а не по памяти разговоров. Цель — отдать на ревью: ищем несостыковки, пробелы, логические ошибки. Всё, что уже выглядит как дефект, вынесено в раздел 16, но по возможности помечено и по тексту.

Префиксы путей:
- **TA** = `it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py` (~7700 строк, сердце оркестратора)
- **TS** = `it-lead-mcp-server/it_lead_mcp_server/utils/task_storage.py`
- **BE** = `it-lead-mcp-server/web-ui/backend/main.py`
- **UT** = `it-lead-mcp-server/it_lead_mcp_server/utils/`
- **HND** = `it-lead-mcp-server/it_lead_mcp_server/handlers/`

---

## 1. TL;DR

Один оркестратор (**IT Lead**, :3061) принимает задачу, планирует её LLM'ом, заставляет **кодера** (opencode-агент, :3060) собрать артефакт в изолированном workspace, прогоняет дерево через **QA** (:3072), **security** (:3073), **деплой** (devops, :3071, docker), синхронизирует результат в GitHub как **pull request** (мерж — только человек), публикует артефакты (nginx :3080) и закрывает задачу. Всё состояние — в PostgreSQL `mcp_registry`. Очередь задач: **строго 1 слот** (`MAX_CONCURRENT_TASKS=1`). Наблюдение — набор watchdog'ов и ночной ретро-обсервер; у гейтов сознательная политика **fail-open** (см. §6, §16).

Хосты: прод оркестрации = **192.168.51.215** (этот сервер). Git-сервер результатов = **192.168.51.187** (`ssh://sorokin@…/home/sorokin/mcp-results.git`). LLM планировщика = **192.168.51.237:1234** (unit-переменная, не .env). LLM для продуктов (чат-апп и т.п.) = **192.168.51.105:8081/v1**. Эмулятор Android — на **192.168.51.109** (доступ через adb-туннель).

---

## 2. Компоненты, порты, юниты

Все сервисы — systemd-юниты (`/etc/systemd/system/`), общий протокол **streamable-http** (JSON-RPC 2.0 поверх HTTP, `POST /mcp`, метод `tools/call`), общий `EnvironmentFile=/root/qwen/base/.env`, `NoNewPrivileges=true`.

| Сервис | Порт | Роль |
|---|---|---|
| mcp-registry | 3031 | реестр сервисов (таблица `services`), heartbeat 30s |
| mcp-it-lead | 3061 | оркестратор + MCP-инструменты управления |
| mcp-implementation-engineer | 3060 | кодер (фасад над opencode) |
| mcp-requirements-engineer | 3062 | анализ требований |
| mcp-team-management | 3063 | координация команды |
| mcp-devops-release-engineer | 3071 | деплой в docker + edge-роутинг |
| mcp-qa-engineer | 3072 | валидация артефакта, smoke, контракт-планировщик |
| mcp-security-reviewer | 3073 | статический скан дерева |
| mcp-documentation-engineer | 3074 | авто-доки по задаче |
| mcp-web-ui-backend | 8000 | FastAPI REST/UI-бэкенд |
| mcp-web-ui-frontend | 5173 | Vite-фронт |
| mcp-opencode-serve | 4097 | рантайм агентов (`opencode serve`) |
| veriagent-proxy | 8100 | прокси модели+MCP для верификации (`/root/hybrid`) |
| llm-proxy / llama-tunnel / langflow-tunnel | — | туннели к внешним моделям |
| nginx | 3080 | раздача `/var/www/artifacts/` и реверс деплоев (`/etc/nginx/mcp-deployments/`) |

Единственный «не-скелет» — documentation-engineer: свой `ThreadingHTTPServer` (`documentation-engineer-mcp-server/main.py:1322`).

Реестр: клиенты регистрируются сами (`registry/register`, heartbeat 30s, `last_seen`; `mcp-std-skeleton/mcp_std_server/handlers/server_handlers.py:92`, `qa_engineer_server.py:155-215`). Рекламится достижимый адрес, не `0.0.0.0` (`MCP_ADVERTISE_HOST`). Оркестратор при вызове везде делает `endpoint.replace("0.0.0.0","127.0.0.1")` (TA:1053,1476,1855,4642).

---

## 3. Точки входа: как задача попадает в систему

1. **MCP-инструмент `assign_task(task_id, task_description, assignee, priority, deadline)`** — HND/extended_server_handlers.py:36 → `_execute_assign_task_async` (TA:1497).
2. **REST `POST /api/tasks/assign`** (BE:750) — проксирует в `/mcp` тем же инструментом; принимает `metadata` как алиас `context`.
3. **REST `POST /api/requirements/submit`** (BE:814).
4. **Внутренние повторные входы**: `requeue_stale_tasks`/`requeue_stale_submitted` (UT/stale_task_recovery.py:52,84), orphan-sweep в stall-watchdog (TA:751), `_auto_retry_task` (TA:1102), ответ на уточнение (TA:3417).

Человеческие интерфейсы (MCP-тулы HND/human_interface_handlers.py:26-160): `request_task_rework`, `restart_task(from_step∈auto|build|gates|deploy)`, `answer_clarification`, `cancel_task`, `escalate_to_human`, `request_self_fix` + `approve/reject_selffix`, `archive_task`, `get_pending_clarifications`, `get_deploy_env`.

Принцип: **снаружи задача создаётся только явным вызовом** — автоматика ничего не выдумывает, только перезапускает уже существующее.

---

## 4. Модель данных (PostgreSQL `mcp_registry`)

Ключевые таблицы:
- `task_registry` — задача: `task_id, title, description, submitter(_type), assigned_to, status, status_reason, priority, result, metadata jsonb, status_history jsonb, activity jsonb, archived` + временные метки. `activity` — журнал шагов (`{ts,event,agent,detail}`, TS:877 `log_activity`).
- `products` — продукты: `mirror_url` (bare-репозиторий-зеркало), `work_url` (GitHub), `upstream_url/upstream_readonly`, `deploy_container/port/url`, `required_env`, `activity`.
- `task_deployments` — живые деплои (контейнер, порты, url, sha).
- `services` — реестр MCP-сервисов.
- `selffix` — жалобы на платформу с диффами; `retro_reports`/`retro_proposals` — ночная наблюдение/предложения; `ambiguity_log`, `requirements_specifications`, `traceability_matrix`, `async_tasks`.

**Важный дефект**: CHECK `task_registry_status_check` в живой БД **не содержит** `queued` и `awaiting_input`, хотя код их пишет (TA:4119, TA:2998). Запись статуса падает в CheckViolation, `except` глотает (`TS:820`), `_update_task_status` возвращает False (TA:6153) — то есть «в очереди» и «ждёт ответа» в БД не фиксируются, задача формально остаётся в предыдущем статусе. См. §16.1.

Полный легальный набор статусов (CHECK): `submitted, received, pending_assignment, assigned, requirements_collection, in_progress, blocked, review, done, failed, cancelled, needs_revision, rework_in_progress` (+ фактически используемые без CHECK: `queued, awaiting_input`).

---

## 5. Жизненный цикл задачи

### 5.1 Маршрутизация
`_route_policy` (TA:2655) — детерминированная, не LLM: наличие deploy/`requires_client`/`product_id`/манифеста ⇒ **gated**; `cli|library|sdk|component` ⇒ **simple** (пропускает security и deploy, TA:4496).
`artifact_kind` (`web-service | android-apk | cli | container-only`, `_resolve_artifact_kind` TA:2479 по ключевым словам): бинарный артефакт не деплоится, а публикуется (TA:4539 → `_finalize_binary_artifact` TA:2540).

### 5.2 Gated-конвейер (`_execute_multifile_plan_body`, TA:4185)

```
received → in_progress → [queued, если слот занят]
  → build (coder build_project, TA:4318) → file_generated
  → qa_gate (TA:4395)
      fail → _repair_and_recheck (TA:1712, один проход) → needs_revision
  → review (TA:4487)
  → security_gate (TA:4504) → security_repair/rescan (TA:4521)
  → deploy (TA:4555) → deploy_health (TA:4570)
      unhealthy → repair → redeploy
  → client_acceptance (TA:4597, если у продукта есть client.py)
  → product_sync → PR в GitHub (TA:4607)
  → docs (TA:4610) → done (TA:4611)
```

Каждый упавший гейт ⇒ `needs_revision` с `status_reason`. Ветка бинарных артефактов: `artifact_published` вместо `deploy_done` (TA:2540-2575).

### 5.3 Уточнения (clarify)
Пайплайн может задать вопросы: `_create_clarifications` (TA:3314) → статус `awaiting_input` (TA:2998, см. §16.1) → ожидание до 24h (TA:3407) → ответ `answer_clarification` перезапускает вход (TA:3417); таймаут ⇒ `needs_revision`.
Гард: `_stall_kill_decision` (TA:906+) **никогда не убивает** задачу с pending-уточнениями или pending-разрешением — ожидание человека защищено от watchdog'а, даже когда статус `awaiting_input` не записался (§16 C1).
Правило платформы: **вопросы наружу только то, что нельзя узнать из конфигурации хоста** (хост-факты подставляет `_host_facts`, TA:3060+). Контракт-планировщик QA аналогично: `settle_contract` (QA `qa_engineer_handlers.py:330`) сам принимает дефолт плана, если `kind` уже предложен, — без человека.

### 5.4 Слоты и очередь
`PIPELINE_SLOTS = MAX_CONCURRENT_TASKS` (=1 в проде), `BoundedSemaphore` (TA:28-31). `_task_slot` (TA:4042): FIFO по времени заявки, реентерабелен по thread-local; повторная заявка на ту же задачу помечает старого等待ателя `superseded` (`SlotSuperseded`, TA:77). Задачи `test-*` идут вне очереди (`_CHILD_SEM`, дедлок-фикс 2026-12-11). Голодание: `SLOT_STARVE_SECONDS=900` применяется только если сборка уже начиналась (TA:122) — **задача, честно ждущая слот, не ограничена ничем** (по дизайну: очередь и есть ожидание). `_reclaim_slot` (TA:4150) отбирает слот у зомби-потока той же задачи при restart/rework.

### 5.5 Реворк (rework)
`request_task_rework` → `_trigger_rework_workflow` (TA:7129): отбор слота → `needs_revision` → `rework_in_progress` (raw-SQL, TA:7260 — **мимо `_update_task_status`, без записи в status_history**) → поток `_execute_rework_plan` (TA:7627): кодер чинит **то же дерево** (`base_tree=git_url`), затем полный gated-конвейер под тем же task_id. Первая сборка идёт в режиме `low`, реворк — `high` (coder `vibe_coder.py:1707`).

### 5.6 Restart
`restart_task(from_step)` (TA:7372): `auto` определяет шаг по наличию git_url/workspace/активности; `build` резюмивает живую opencode-сессию или пересобирает из дерева; `gates` перепрогоняет QA/security/docs; `deploy` только пересобирает деплой. Проходит через слот.

### 5.7 Self-fix (самопочинка платформы)
`request_self_fix(complaint, area)` → кодер делает дифф по платформе → очередь `selffix` (таблица) → **approve/reject только человек** (BE:1300/1309) → approve мержит и перезапускает сервисы. Реворк-задачи платформы идут тем же путём реворка (UT/self_fix.py:138).

---

## 6. Гейты: что проверяют и чем являются отказы

Политика: **fail-open по дизайну** — недоступный сервис-гейт не должен блокировать конвейер; но «skipped» обязан писаться в activity честно (не PASS).

### 6.1 QA-гейт (`_run_qa_gate`, TA:1449)
- `validate_artifact` (QA `:1019`): клон results-дерева; «code too short» <100 символов; html без `</html>` — fail; python — `ast.parse`; gradle/Android-дерево — `_gradle_tree_static` (маркеры `settings.gradle(.kts)`, `gradlew`, скан секретов `sk-live-…|AKIA…|-----BEGIN`).
- `smoke_run` (QA `:1066`): по **контракту запуска** (`kind=static|cli|service`): service — ephemeral-порт, healthcheck 25s; cli — run 240s; плюс `_run_generated_tests` (venv + pytest). Песочница: `systemd-run --wait`, пользователь `nobody`, `MemoryMax=1500M`, env-allowlist (QA `:127`).
- Контракт планирует opencode-агент `contract-planner` (кэш `/tmp/qa-contracts/<task>.json`), фолбэки: LLM → эвристика (QA `:564-670`).
- Таймауты: validate/smoke 600s + 1 ретрай (TA:1568).
- **Fail-open**: реестр недоступен / QA не зарегистрирован / ошибка инструмента после ретрая ⇒ `(True, {skipped})` (TA:1459-1466,1477,1590) — в activity пишется `qa_gate SKIPPED fail-open: …`, но задача идёт дальше.

### 6.2 Security-гейт (`_security_gate`, TA:1847)
- Единственный тул `scan_artifact`: regex-паттерны (eval/exec/os.system/shell=True/pickle/yaml.load/AKIA…/hardcoded-password; medium: `__import__`, `except: pass`), `pip-audit` в docker (найденное = high), LLM-агент `sec-reviewer` — его findings **принудительно medium, «LLM never blocks deploy»** (security `:112-118`).
- Блокирует только `high`. Scope: findings делятся на «что тронула задача» и «наследственный долг» (TA:1875-1900); без «до»-снимка всё блокирующее.
- Fail-open при недоступном реестре/ревьюере (TA:1852-1861).

### 6.3 Деплой и health
Devops `deploy_web_application` (:224): docker build из QA-контракта (`python:3.11-slim`, CMD=run, EXPOSE=порт healthcheck), `docker run -p 127.0.0.1:<port>`, health = `docker inspect State.Status + RestartCount==0` (devops `:1226`). Edge: nginx `location /<task>/` (`/etc/nginx/mcp-deployments/`), фолбэк на прямой URL при ошибке nginx (`:574-596`). Запись в `task_deployments` + `deployment_url` в задачу.
`_deployment_healthy` (url-проба) после деплоя (TA:4570); краш контейнера после зелёного QA ⇒ traceback в `_repair_and_recheck` (TA:4564).

### 6.4 Visual review и client acceptance
- `visual_review` (QA `:485`): vision-модель по скриншоту против утверждённого UI — **advisory**, вердикт не блокирует; skipped без модели/файла.
- `client_acceptance` (TA:4597): прогон `client.py` продукта против задеплоенного URL; нет файла — skipped; FAIL ⇒ needs_revision.

---

## 7. Как пишется код (implementation-engineer)

- Фасад `build_project` (coder `vibe_coder.py:1316`) — асинхронный job: workspace `<gettempdir()>/oc-builds/<task_id>` (`vibe_coder.py:1418`); it-lead использует **тот же** `tempfile.gettempdir()/oc-builds` (TA:2098,2243,2502,2814) — в проде это `/tmp/oc-builds`, пути согласованы (юниты TMPDIR не ставят), в workspace пишутся `MANIFEST.md` + `AGENTS.md` с конвенциями (bind 0.0.0.0, относительные ассеты, `.need_info.json`).
- Реальный рантайм — **opencode serve** (:4097): сессия `ses-build-<task>`, поллинг `/api/session/<sid>/message`, stall-guard ~2 мин (coder `opencode_run.py:41-140`); фолбэк — CLI `opencode run` (`OPENCODE_FALLBACK=1`). Агенты-роли: `opencode-agents/{coder,fixer,contract-planner,sec-reviewer,ui-designer,spec-writer,code-reviewer}.md`.
- Разрешения на опасные действия: opencode спрашивает → `threading.Timer(180s)` → **авто-отклонение** (TA:2360-2375).
- `need_info`: агент может задать ≤3 вопроса — тогда дерево НЕ пушится, сборка возвращает `need_info` (coder `vibe_coder.py:1700`).
- После сборки: `ast.parse` каждого .py (синтаксическая ошибка = fail), затем push: клон `MCP_GIT_REPO_URL` → копия в `results/<task_id>/` → `git push origin HEAD:main` (coder `:680-745`). **Results-репозиторий — источник истины артефакта.**
- Лимит сборки `BUILD_MAX_SECONDS` (default 4h).

---

## 8. Артефакты и релизы

Бинарный путь (APK и т.п.): `_publish_binary_artifact` (TA:2496) ищет бинарь в workspace/results → `publish_artifact_file` (UT/artifact_publish.py:120) кладёт в `ARTIFACTS_DIR` (default `/var/www/artifacts`) + zip; metadata получает `artifact_url/sha256/size/zip_url`; nginx :3080 раздаёт. Уведомление заказчику — идемпотентно по sha256 (UT/artifact_notify.py), «повторная сборка тех же байт не пагинается».

Продуктовые релизы: `publish_product` (products.py:592) — **только с явным `confirm=="publish"`** (человек), пуш mirror→GitHub; `deploy_product` — прод-путь через `product_deploy.py` (docker run того же образа, алиас-реверс).

---

## 9. product_sync: результат задачи → GitHub PR

`_sync_product_mirror` (TA:4679), вызывается на финализации (обоими путями — web и binary):
1. `product_id` из metadata; **фолбэк на сохранённые метаданные задачи** (фикс 2026-12-14: реворк передаёт минимальный metadata без product_id — раньше product_sync молча не запускался на реворках).
2. Клон **base-зеркала продукта** (не GitHub), аддитивная копия `results/<task>/` поверх (ничего не удаляется молча — урок «744→25 файлов»), коммит на ветке `task/<task_id>`.
3. В spec-архив openspec в ту же ветку (`_archive_spec_change`).
4. **stale-base детектор** (UT/stale_base.py): база задачи (`.build-base`/merge-base) vs HEAD main; stale только при пересечении файлов PR и main. Лечение `_treat_stale_base` (TA:5001): чистый rebase + перепроверка QA; иначе один `_auto_reseed` (restart from build); если main уже содержит файлы PR — только алерт «не мержи».
5. Merge `origin/main` перед push (конфликт ⇒ needs_revision «нужен пересев»).
6. `git push --force` ветки + `open_pr` (products.py:556). **Платформа никогда не мержит PR** — мерж только человек. «PR already exists» при реворке = успех (force-push уже обновил ветку).
7. Эвристика в описании PR: >500 удалений и >2× от добавлений ⇒ предупреждение «похоже на устаревшую базу» (TA:4877).

GitHub-доступ: `GITHUB_PAT` из env или `/root/qwen/base/.env` (products.py:33-40), redact в логах.

---

## 10. Наблюдение: кто за чем следит

Внутри IT Lead (daemon-потоки, старт TA:766-788):
- **`_stall_watch`** (TA:835): все `in_progress`/`rework_in_progress`; два сигнала тишины (отсутствие событий шагов агента + mtime workspace); `STALL_KILL_MINUTES=10`; максимум 2 авто-килла (убийство = `needs_revision` + requeue), дальше `watchdog_gave_up`.
- **`_auto_recovery_loop`** (TA:1066, 120s): пересборка `needs_revision` с флагом `auto_retry`; будит `blocked` по `depends_on`.
- **`_silence_watchdog`** (TA:2291): во время сборки — 60s-полл, 300s тишины ⇒ действие.
- **`_watch_session`** (TA:2317): SSE-зеркало шагов opencode-сессии в activity.
- **`_tmp_gc`** (TA:790): чистка workspace'ов терминальных задач старше 6ч.
- `schedule_startup_recovery` (stale_task_recovery.py:118): через 20s после старта — requeue осиротевших `submitted` (max_age 900s, abandon 86400s).

Внешние systemd-таймеры/вотчдоги:
- `mcp-impleng-watchdog` → `scripts/impleng_liveness.py`: curl `/health` каждые 60s, 3 фейла ⇒ restart coder-юнита (лечит зависший event loop).
- `mcp-web-ui-watchdog`: авторестарт бэкенда.
- `mcp-deployment-warden` (timer): docker inspect всех `running`-деплоев; неживой — только лог (см. §16.5).
- `mcp-retro-observer` (nightly): `retro/observer.py` — метрики (гейты, реворки, уточнения, stuck>6h за 7 дней) → `retro_reports` + предложения `retro_proposals` (approve/reject — человек, BE:994/999).
- `mcp-docs-backfill` (nightly): доки для done-задач без docs.
- `disk-watchdog` (timer): ≥85% — чистка temp, ≥90% — алерт-файл `/run/disk-watchdog.alert`.

Web UI: бэкенд **не имеет фоновых поллеров** — всё pull (фронт поллит `/api/tasks` 15/30/60s; `WS /ws` для broadcast). Прогресс задачи: `/api/tasks/{id}/progress`, `/stream` (SSE), activity.

---

## 11. Конфигурация и секреты

- Единый `.env` (`/root/qwen/base/.env`) + pydantic-обёртка `config.py`. Часть переменных читается в рантайме без рестарта (слоты, таймауты — TA:28-74).
- **Приоритет unit-переменных над .env**: `mcp-it-lead.service` переопределяет `LLM_PROVIDER_URL=http://192.168.51.237:1234/v1/chat/completions`, `LLM_MODEL=qwen3.5-35b-a3b@q5_k_xl` — планировщик оркестратора живёт НЕ на том эндпоинте, что в .env (там 105:8081 — это модель для продуктов).
- Секреты: `GITHUB_PAT`, `POSTGRES_PASSWORD`, `OPENCODE_SERVE_PASSWORD` — только в `.env`/unit, в git не попадают; search-ключ продуктов (`sk-live-…`) — в `~/.config/opencode/opencode.json`, в код задач не попадает (QA сканит деревья на `sk-live-`).
- Конф opencode: `~/.config/opencode/opencode.json` — к ядру оркестрации не подключён (это конфиг агентов-рантайма).

---

## 12. Кто принимает решения (человек vs автомат)

Только человек:
- **мерж PR** (платформа физически не умеет — open_pr не мержит);
- **publish продукта** (`confirm=="publish"`);
- **approve/reject selffix** и **retro-предложений**;
- **ответ на уточнения** (clarify) — хотя хост-факты и дефолты контрактов автоматика берёт на себя (`settle_contract`);
- откат `upstream`-продуктов (`rollback_upstream`).

Автомат: планирование (LLMTaskPlanner, temp 0.3, фолбэк-план при ошибке), маршрутизация gated/simple (детерминированная), починка ImportError (`_repair_and_recheck`, 1 проход), rebase/auto-reseed при устаревшей базе, stall-килл (≤2), авто-отклонение опасных permissions opencode (180s), retry QA (1), авто-ответы на «узнаваемые» вопросы.

---

## 13. Слот «кто за чем НЕ следит» (сводно)

- Прямой вызов MCP-тулов агентов **мимо оркестратора** никем не контролируется (реестр открыт на запись любому локальному процессу).
- `task_registry` — единственная правда; **дублирующего health-мониторинга самих MCP-сервисов нет**, кроме impleng/web-ui watchdog (QA/devops/security/docs/registry падают молча — оркестратор просто получит fail-open).
- Warden деплоев видит смерть контейнера, но **не эскалирует** (лог в journal).
- Ночной ретро — единственный «взгляд сверху»; stuck>6h считается по активности, задачи в `awaiting_input` (которые не пишутся из-за §16.1) в stuck не попадают корректно.
- Results-репозиторий (187) и mirror-репозитории продуктов — без бэкап-гейча; потеря = потеря артефактов задач (артефакты в /var/www/artifacts дублируют только бинарники).
- Нет алертинга наружу вообще (кроме уведомлений заказчику об артефактах): все watchdog'ы пишут в БД/journal.

---

## 14. Поток «задача → результат»: полная схема

```
человек/UI ──POST /api/tasks/assign──▶ BE(:8000) ──tools/call──▶ IT Lead(:3061)
   IT Lead: план (LLM .237) → слот(1) → coder(:3060) build_project
        coder → opencode serve(:4097) [сессия, stall-guard, perm-timeout]
        coder → push results/<task>/ → git@187:mcp-results.git
   IT Lead → QA(:3072) validate+contract-smoke → security(:3073) → devops(:3071) docker
        edge nginx :3080/<task>/ ; task_deployments
   (binary) → /var/www/artifacts/<task>.apk(+zip) → уведомление заказчику
   IT Lead → product_sync: mirror clone + results tree → task/<id> → PR → GitHub(in40/…)
   человек: ревью → мерж
   параллельно: stall-watch, silence-watch, SSE-зеркало, activity jsonb
   наблюдение: UI-поллинг /api/tasks/{id}{,/progress,/activity}, WS, retro nightly
```

---

## 15. Тесты и проверка самой платформы

- `it-lead-mcp-server/tests` — 369 pytest (гейты, слоты, артефакты, реворки, product_sync-фолбэк).
- `qa-engineer-mcp-server/tests` — 10 pytest.
- UI-регрессия продукта: `tools/aichat_ui_test.py` (27 проверок, uiautomator2 на эмуляторе .109 через adb-туннель).
- Ручной прогон: `python -m pytest it-lead-mcp-server/tests -q`.

---

## 16. Цепочки отказов (переписано по итогам ревью 2026-12-14)

Формат: не симптомы, а причинно-следственные связки. Статус каждой: **[прод]** — подтверждено запросом к живой системе; **[код]** — подтверждено чтением кода; **[гипотеза]** — не проверено; **[взято]** — пункт ревью, не подтвердился при проверке (документ признаёт ошибку).

### C1. Статусы `queued`/`awaiting_input` не пишутся — но НЕ через kill-цикл **[прод+код]**
CHECK живой БД их не содержит (проверено `pg_get_constraintdef`), `update_task_status_only` падает в CheckViolation и возвращает False без activity-записи (TS:820, TA:6153). Реальные следствия:
- UI/ретро видят устаревший статус («in_progress» вместо «ждёт слот/уточнения»);
- эскалация «ждёт слота N часов» строится не на статусе, а на activity `slot_waiting` (TA:1021) — работает, но только пока IT Lead жив (activity пишется его потоком).

**[взято]** Ревью предсказал цепочку «queued не записался → stall-watch убивает за 10 мин → 2 килла → gave_up». Она не держится: `_stall_kill_decision` (TA:906+) берёт кандидата «ждёт слота» по метке `_build_not_started` (сборка не начиналась = не кандидат — postmortem flux2 зафиксирован в коде), а ожидание уточнений защищено проверкой pending-clarifications/pending_permission в metadata — то есть защита сознательно привязана к metadata, а не к статусу, именно потому что статус пережил CHECK-деградацию. 5 `watchdog_gave_up` за 14 дней — настоящие тишины сборок (дизайн: 2 килла и give_up), не очередь.
Остающийся дефект: статус-машина врёт в UI + `update_task_status` без единой строки в activity о том, что запись статуса не удалась. Фикс: ALTER CHECK (добавить queued/awaiting_input) + логировать CheckViolation.

### C2. Булев возврат гейта: «не проверялось» = «прошло» **[код]**
Все три гейта возвращают `bool`, и вызывающий (TA:4395, 4504) смотрит только на него:
- QA fail-open (реестр/QA/тул недоступны) ⇒ `(True, {skipped})` — в activity честный «SKIPPED fail-open», но конвейер идёт дальше;
- security fail-open ⇒ `(True, {})` — то же;
- JS-smoke без node ⇒ `passed: True, note: skipped` (QA:1138) — «проверки не было» = «проверка прошла», это уже не fail-open, а штатная ветка.
Инвариант §6 («skipped ≠ PASS») нигде не enforced. Фикс: трёхзначный вердикт (`pass|fail|skipped`) и явное решение политика: skipped на production-задаче = needs_revision или явный флаг «принято с пропуском».
Политическая асимметрия того же гейта: сервис security упал ⇒ всё зелёное; сервис жив и нашёл наследственный долг без «до»-снимка ⇒ всё красное (TA:1875-1900). Ни одна крайность не настраивается.

### C3. Классификация артефакта по ключевым словам описания **[код, прод-случаев не найдено]**
`_resolve_artifact_kind` (TA:2474-2479) режет по словам заголовка/описания. Ошибка классификации:
- web-сервис со словом «cli» в тексте ⇒ simple-маршрут ⇒ без security и deploy ⇒ done без URL и без единого гейта — watchdog'и молчат (активность есть, гейтов не было);
- apk, опознанный как web-service ⇒ docker-деплой ⇒ health fail ⇒ needs_revision ⇒ auto-retry ⇒ та же классификация ⇒ цикл до gave_up. При реворке `artifact_kind` не пересчитывается.
Отсутствующий инвариант: «done ⇒ артефакт существует и доступен» (URL отвечает / файл в /var/www/artifacts). `artifact_published` и `deploy_done` — записи о намерениях, а не пробы; `_deployment_healthy` есть только в gated-web-ветке.

### C4. Stale-base rebase перепроверяет QA, но не security **[код]**
`_treat_stale_base` (TA:5001): чистый rebase ⇒ `_recheck_qa_after_rebase` (только QA, TA:4934). Rebase подмешивает в ветку чужой код main после security-гейта — повторного скана нет. Хуже: scope security («что тронула задача») после rebase считает тронутым и влитый код main ⇒ либо изменённое дерево прошло security не сканированным, либо задача заблокирована чужим долгом. Нужен: security-рескан после rebase (или diff-scope относительно pre-rebase HEAD).

### C5. PR не создан — задача всё равно done **[код]**
`_sync_product_mirror`: push ветки и `open_pr` разделены; при ошибке `open_pr` (нет PAT, GitHub 5xx) пишется activity «ветка есть, но PR не открыт» — и конвейер идёт в docs→done. Итог: код лежит в ветке, ревьюер его не видит, алертинга наружу нет. Фикс: ошибка создания PR = needs_revision (или повтор на follow-up).

### C6. Один слот × мёртвый деплой = висящая очередь **[код, частично гипотеза]**
Warden видит смерть контейнера и только логирует (scripts/deployment_warden.py). `_auto_recovery_loop` (120s) пересобирает needs_revision с auto_retry ⇒ деплой снова умирает по той же причине ⇒ stall-кикл ×2 ⇒ gave_up. Одна такая задача держит единственный слот ~20+ минут; за ней стоит вся очередь (включая человеческие реворки, которым тоже нужен слот). Минимальный фикс: после N=2 неудачных деплоев одной причиной — стоп авто-ретрай + явный «деплой мёртв, нужна помощь» в UI.

### C7. Тесты зелёные на другой схеме БД **[код]**
369 pytest используют SQLite, где CHECK статусов намеренно нет (TS:246). Живая PG — с CHECK. Ни один тест не может поймать CheckViolation-класс дефектов (C1). Нужен CI-тест «множество статусов, которые пишет код (grep `_update_task_status\(`) ⊆ CHECK живой/эталонной PG-схемы».

### C8. Мёртвые статусы и поля модели **[прод]**
`requirements_collection` и `blocked` — 0 задач в живой БД; колонки `depends_on` у `task_registry` нет (зависимости читаются из metadata jsonb в `_auto_recovery_loop`). requirements-engineer (:3062) и REST `/api/requirements/submit` зарегистрированы, но в gated-конвейере (§5.2) их стрелок нет — либо путь требований идёт мимо оркестратора (тогда §3 неполон), либо компоненты законсервированы. veriagent-proxy (:8100) — вне всех потоков карты. `async_tasks`/`tasks`/`tasks_trash` — не использованы нигде в конвейере (кандидаты в удаление).

### C9. Self-fix рекурсивен **[код, дизайн-дыра]**
Платформу чинит тот же coder/opencode-рантайм, который чаще всего и является предметом жалобы (зависший :3060/:4097). Если сломан рантайм агентов — очередь selffix растёт, а approve человека ничего не запускает. `OPENCODE_FALLBACK=1` (CLI-путь, §7) в selffix не подключён. Отклонённые selffix-записи никем не чистятся.

### C10. Heartbeat пишется, но почти никем не читается **[код]**
`services.last_seen` обновляется (heartbeat 30s), из потребителей — только team_coordination_manager. Гейты при lookup не проверяют свежесть записи: «QA зарегистрирован 3 часа назад и мёртв» = fail-open C2, а не «сервис умер». Circuit breaker «N skipped подряд → платформенный алерт» отсутствует; ретро (ночной, окно 7 дней) — единственный наблюдатель.

### C11–C14. Прежние пункты, без изменений формулировки
— rework пишет `rework_in_progress` raw-SQL мимо status_history (TA:7260) — ретро считает реворки криво;
— 202 места `except: pass` по 8 сервисам (список: /tmp/opencode/swallow2.txt) — кандидаты «хотя бы логировать»;
— PR-тело не обновляется при реворке (только activity);
— планировщик LLM (.237:1234) без мониторинга: `_get_fallback_plan` тихо упрощает маршрутизацию при его недоступности.

---

## 17. Прогон проверок ревьюера (2026-12-14, прод .215)

| Проверка | Результат |
|---|---|
| GROUP BY status (неархивные) | только done/cancelled — активных нет, queued/awaiting_input не видны (C1 косвенно) |
| watchdog_gave_up за 14 дней | 5 — но это тишины сборок, не очередь (C1 «взято») |
| /tmp/oc-builds vs /tmp/opencode/oc-builds | существует только `/tmp/oc-builds`; обе стороны (coder и it-lead) используют `gettempdir()/oc-builds` — **претензия ревьюера §3 снята**, моя §16.2 была ошибочной |
| requirements_collection/blocked | 0 задач — мёртвые статусы (C8) |
| колонка depends_on | нет (C8) |
| `_recheck_qa_after_rebase` | только QA, security не перепроверяется (C4) |
| `_finalize_binary_artifact` при отсутствии бинаря | needs_revision, не тихий done — **претензия ревьюера §3 (publish молча) снята** |

### До-проверки тем же днём (все три «открытых хвоста» закрыты)

**C5 — подтверждён на проде.** Три задачи `done` с записью «ветка есть, но PR не открыт: Validation Failed»: `task-aichat-v2-001`, `task-1796924071873`, `task-1796912541843` — код уехал в ветку, PR никто не открывал, статус done. Плюс один `product_sync skipped (Out of diskspace)` (задача отменена). То есть цепочка «PR не создан → done → тишина» — не гипотеза, а три состоявшихся случая. (PR #2 по v2-001 в итоге открывал человек руками.)

**C3 — случаев на проде нет.** Задачи `done` без qa_gate за 60 дней — только тестовые/шаблонные (`tmpl*`, `flappy*`, `e2e-*`, `test-*`). Ошибочных классификаций artifact_kind по ключевым словам за последний месяц не случилось; риск остаётся потенциальным (код C3 подтверждён), не активным дефектом.

**C6 — не наблюдалось.** `mcp-deployment-warden.timer` активен (сутра), за 30 дней ноль записей WARDEN/unhealthy — мёртвых деплоев не было. Но цикл перекладки реален в другой форме: три задачи имели ≥4 `deploy_done` (рекорд — 10 переразвёртываний у task-1794906501267). Цепочка «смерть деплоя → авто-ретрай → gave_up» остаётся правдоподобной по коду, без свежих жертв.
