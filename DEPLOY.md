# Развёртывание AI-orchestration (single host)

## Быстрый старт (чистый хост, одна команда)
С управляющей машины (или вручную скопировав единственный файл deploy/provision.sh):
```
export LLM_PROVIDER_URL=http://<llm-host>:8081/v1/chat/completions LLM_MODEL=<model> \
       MCP_GIT_REPO_URL=ssh://<user>@<host>/home/<user>/mcp-results.git \
       DEPLOYMENT_HOST=<этот-хост> USE_POSTGRES=false
bash deploy/provision.sh
```
provision.sh сам ставит git/curl (apt/dnf/yum/apk), клонит репозиторий с GitHub,
генерирует .env и opencode.json, вызывает install.sh и в конце заводит
self-E2E задачу через весь конвейер (PASS = система жива).

Конвейер «IT Lead → coder → QA → security → devops» с web-дашбордом,
колокольчиком уточнений и ночным ретро-циклом.

## Требования к хосту
| Компонент | Зачем | Обязателен |
|---|---|---|
| python3.11+ (с `python-is-python3`), node 18+, nginx, postgres, git | стек сервисов; QA-gate вызывает `python` | да |
| OpenAI-совместимый LLM-эндпоинт (`LLM_PROVIDER_URL`, `LLM_MODEL`) | планировщик, гейты, ретро | да (сильная модель для coder-fallback) |
| [opencode](https://github.com/sst/opencode) CLI (`curl -fsSL https://opencode.ai/install | bash`) + `~/.config/opencode/opencode.json` | основной режим сборки coder'а | **да** |
| docker | запуск деплоев (devops + warden) | **да** |
| git-репозиторий результатов (`MCP_GIT_REPO_URL`, ssh-ключ для root И пользователя) | хранение артефактов | да |
| chromium (или chrome-headless-shell) | visual-gate и скриншоты: `HEADLESS_SHELL=/usr/bin/chromium` | рекомендовано |
| secure-search MCP (`SECURE_SEARCH_URL` в .env, подставляется в opencode.json) | поиск для coder'а | опционально |
| flux2-совместимый image API (`IMAGE_API_BASE`) | генерация картинок coder'ом | опционально |
| nginx edge :3080 | публичные URL деплоев | да |

## Установка
```
git clone https://github.com/in40/ai-orchestration && cd ai-orchestration
sudo ./deploy/install.sh /opt/ai-orchestration
# редактор откроет .env.example -> .env: заполните POSTGRES_*, LLM_*,
# MCP_GIT_REPO_URL, DEPLOYMENT_HOST, OPENCODE_PASSWORD — скрипт попросит повторить запуск
sudo ./deploy/install.sh /opt/ai-orchestration
```
Скрипт идемпотентен: повторный запуск после `git pull` = апгрейд.

## Что поднимается
`mcp-registry`, 5 агентских MCP-серверов, `mcp-it-lead` (оркестратор),
web-ui (:8000 backend + :5173 frontend), edge-proxy :3080,
`mcp-deployment-warden` (watchdog), `mcp-retro-observer.timer` (03:00).
Опционально `mcp-opencode-serve` (:4097) — если установлен opencode CLI.

⚠️ **Два serve — не перепутать.** `:4097` — конвейерный, его держит юнит
`mcp-opencode-serve` и на него указывает `OPENCODE_SERVE_URL` в `.env`; кодер
ходит только туда. `:4096` — центральный интерактивный serve (ручной запуск,
сессии людей и агентских сессий OpenCode), к конвейеру отношения не имеет и
**убивать его нельзя**. CLI-фолбэк (`opencode run`) поднимает третий,
одноразовый `serve --stdio` — он живёт ровно одну сборку.

⚠️ **Память юнитов — не мелочь.** Конвейер порождает `opencode` (Bun) внутри
юнита гейта, а Bun резервирует ~7 ГБ виртуальной памяти и в memcg умирает на
512M. Признаки убитого opencode: `smoke_run error: Read timed out` (QA
раскрылся в fail-open), `security_gate` по таймауту, `agent returned empty
text` → CLI-фолбэк → `build_silent`. Проверять так:

```bash
journalctl -k --since "1 hour ago" | grep -i "killed process"   # кто умер
systemctl show mcp-qa-engineer -p MemoryMax --value             # потолок
```

Потолки заданы в `systemd/*.service` (источник истины) и продублированы
дроп-инами на живом хосте (`systemctl set-property <u> MemoryMax=...` —
применяется без рестарта юнита, поэтому гейты не рвёт): qa/security — 1500M,
coder/it-lead — 2G, frontend — 1500M. Хост: 22 GB, потолки одновременными не
бывают (гейты идут по одному).

⚠️ **Смоук артефакта не имеет права быть root.** QA-контракт (`install`/`run`)
составляется планировщиком по тексту самого артефакта, то есть это код из
непроверенной задачи. Раньше он выполнялся `shell=True` под root (в юните
`ProtectSystem=no`), и для задачи на платформу контракт вышел
`bash deploy/install.sh` — скрипт, который пишет `/etc/systemd/system/*` и
делает `systemctl enable --now`. Спасло только отсутствие rsync (задача
`task-1796057992000`). Теперь: команды артефакта идут через
`systemd-run --wait --collect` под `QA_SMOKE_USER` (по умолчанию `nobody`), с
`NoNewPrivileges`, `MemoryMax`/`TasksMax` и **минимальным окружением** (без
`POSTGRES_PASSWORD`, ssh-ключа, `OPENCODE_SERVE_PASSWORD`); команды вида
`systemctl`/`apt`/запись в `/etc`/`curl | sh`/`rm -rf /` отклоняются до запуска
с этапом `stage: sandbox`. Неймспейсы (`ProtectSystem`, `PrivateTmp`) на этом
хосте не работают — `status=226/NAMESPACE`, поэтому изоляция пользовательская, а
не mount-namespace.

## Продукт = один репозиторий (вариант A)

Раньше у продукта было две копии: GitHub (откуда работает сервис) и «зеркало»
на .187 (откуда кодер брал базу). Они разъехались — кодер писал по вчерашней
копии, её `done` не попадало в рантайм, а ручное слияние откатывало сегодняшние
фиксы. Теперь источник истины один.

Разделение в таблице `products`:

| поле | смысл |
|---|---|
| `work_url` | куда летят ветки и PR (обычно = `github_url`) |
| `upstream_url` + `upstream_readonly` | чужой read-only реп: база = он, работа = наш форк |
| `mirror_url` | легаси-копия на .187, используется, если GitHub не настроен |

База для задачи: `upstream_url`, если продукт read-only, иначе `work_url`.

Как выглядит приёмка задачи продукта:

1. кодер собирает поверх **актуального** `work_url`;
2. гейты (QA = свой pytest, security = по диффу) проходят;
3. конвейер пушит ветку `task/<id>` и открывает **pull request** — в него же
   попадает архив openspec-изменения, чтобы спеки и код мержились вместе;
4. `done` ≠ «в проде»: мержит человек. После мержа — обычный деплой:
   `git pull` + безопасный рестарт юнитов.

```bash
# где PR по задаче
psql ... -c "select metadata->>'pr_url' from task_registry where task_id='...'"
```

⚠️ Синхронизация продукта в дерево задачи **аддитивна**: файлы, которых задача не
касалась, не удаляются. Прежний `product_sync` затирал всё дерево деревом артефакта
и однажды сократил зеркало платформы с 744 файлов до 25 (задача following на этой
обрезанной базе падала на отсутствующем `ARTIFACTS_DIR`).

## Очередь задач (MAX_CONCURRENT_TASKS)

Тяжёлую фазу (сборка + гейты) может проходить ограниченное число задач сразу:

```bash
MAX_CONCURRENT_TASKS=1   # в .env; применяется после рестарта mcp-it-lead
```

Кому слота не хватило — ставится в `queued` с причиной и ждёт сама (в activity
`queued_slot`, затем `slot_granted`). Ограничитель нужен потому, что каждая
сборка поднимает свою пару opencode (serve или CLI-фолбэк) плюс QA-смоук, а хост
двухъядерный: параллельные сборки душат друг друга, медленная попадает в
`pipeline_stalled`, а дочерние процессы — в OOM.

Если `mcp-it-lead` рестартует, задачи в `queued` считаются осиротевшими (поток
жил внутри процесса) и уходят в `needs_revision` с объяснением — как и
`in_progress`.

## Конфигурация
Все настройки в `.env` (см. `.env.example`). Ключевые:
- `LLM_PROVIDER_URL` / `LLM_MODEL` — мозг конвейера
- `MCP_GIT_REPO_URL` — ssh-url репозитория артефактов (нужен ssh-доступ)
- `DEPLOYMENT_HOST` — адрес хоста для публичных URL деплоев
- `POSTGRES_*` — БД реестра задач (таблицы создаются сервисами); при
  `USE_POSTGRES=true` локальный кластер ставится/создаётся установщиком,
  не-локальный `POSTGRES_HOST` = внешний кластер (роль/БД создаёт админ,
  `POSTGRES_PASSWORD` обязателен)
- `USE_POSTGRES=false` — работать на SQLite вместо PostgreSQL (см. ниже)
- `SHOTS_DIR`, `HEADLESS_SHELL`, `IMAGE_API_BASE` — vision/generation

## SQLite fallback (без PostgreSQL)
`USE_POSTGRES=false` (или недоступный сервер) — весь стек работает на SQLite
(`SQLITE_PATH`, по умолчанию `$BASE_DIR/data/mcp_registry.db`, WAL).
Проверено боевым E2E: полный конвейер (plan→build→QA→security→docs→done),
clarifications, дашборд. Ограничение: retro-аналитика (`retro/*`) на SQLite
пропускается. Бэкап — копия файла `*.db` (+ `-wal`).

## Проверка
```
curl -s localhost:8000/api/tasks | head -c 200        # web-ui backend
curl -s -X POST localhost:3061/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 200   # IT Lead
```
Дашборд: `http://<DEPLOYMENT_HOST>:5173` → создать задачу «python script,
prints date» → дождаться done.

## Дашборд по HTTPS (рекомендовано)
Системные уведомления браузера работают только на secure-context:
```
openssl req -x509 -newkey rsa:2048 -keyout /root/certs/dash.key \
  -out /root/certs/dash.crt -days 3650 -nodes \
  -subj "/CN=<HOST>" -addext "subjectAltName=IP:<HOST>"
```
vite подхватит сертификаты автоматически (см. vite.config.js).

## Промоушен сервиса, собранного конвейером
Конвейер кладёт код в results-репо (`results/<task>/`), но сервис становится
ставящимся на любой хост только когда он задекларирован в оркестрационном репо:
`systemd/<name>.service` + строка в `deploy/install.sh` (`UNITS`). Раньше этот
шаг был ручным, и documentation-engineer через него провалился (юнит сделали
вручную только на проде → на свежих хостах 8 сервисов, на проде 9).

`scripts/promote_service.py` (stdlib-only) закрывает разрыв:
- `check` — структурный гейт: каждый юнит из `systemd/` ставится install.sh,
  каждая запись `UNITS` имеет файл юнита, нет коллизий портов; `*-mcp-server/`
  без юнита показывается как подсказка. `--strict` → exit 1 (для CI/QA),
  `--json` — машиночитаемо, `--deliverable DIR` — проверить заготовку.
- `promote --source <results/task|*-mcp-server/>` — генерит портируемый юнит
  (env-driven, без хардкодов хоста; `MCP_ADVERTISE_HOST`/`RESULTS_REPO` из
  `.env`) и добавляет его в `UNITS`. `--copy` кладёт код в репо, `--commit`/
  `--push` — git. Идемпотентно; `--dry-run` — предпросмотр.
- `ports` — занятые/свободные порты (новый сервис берёт следующий свободный от 3075).

```
python3 scripts/promote_service.py check --strict
python3 scripts/promote_service.py promote --source results/<task>/ \
    --name foo-engineer --copy --commit
./deploy/install.sh   # хост подхватит новый сервис
```
Юнит на `python3` подходит только stdlib-сервисам; при зависимостях передайте
`--exec "python -m <pkg>.server ..."` — install.sh перепишет `python -m` на venv.

## Безопасный рестарт сервисов
`mcp-implementation-engineer` держит долгие HTTP-запросы it-lead (opencode-сборка
— до часа). Рестарт юнита **обрывает активную сборку**: задача падает в `failed`
с `RemoteDisconnected` (проверено боем). Поэтому перед рестартом coder/it-lead:

```bash
# есть ли живые задачи?
curl -s localhost:8000/api/tasks | python3 -c "import json,sys; \
print([t['id']+'='+t['status'] for t in json.load(sys.stdin) \
if t['status'] in ('in_progress','review','rework_in_progress','awaiting_input')])"
```

Если есть активные — дождаться, либо остановить задачи (кнопка ■ Stop /
`cancel_task`). (Список сессий `GET :4097/api/session` для этой проверки не
годится: он показывает и давно простаивающие сессии без признака завершенности.)
Если рестарт назрел, а сборку жалко: workspace (`/tmp/oc-builds/<task>`) при
рестарте **не теряется** — после рестарта восстановить задачу в 1 клик:
`POST /api/tasks/<id>/restart {"from_step":"build"}` (резюм той же
opencode-сессии). web-ui backend, наоборот, перезапускать можно свободно —
его запросы короткие; порядок: `stop mcp-web-ui-watchdog` → `restart
mcp-web-ui-backend` → `start mcp-web-ui-watchdog`.

## Self-fix (команда чинит сама себя)

Колокольчик → «Заявить проблему платформе». Команда делает снимок выбранной
области в results-репозиторий, чинит **копию**, гейты прогоняются на ней, а
дифф приходит на ревью; в живой репозиторий он попадает только после «Одобрить»
(откат — `git revert` записанного коммита).

| область | что снимается | гейт |
|---|---|---|
| `web-ui-frontend` | `it-lead-mcp-server/web-ui/frontend/{src,index.html,package.json,vite.config.js}` | зелёный `npx vite build` |
| `platform` | код сервисов конвейера, `deploy/`, `scripts/`, `systemd/` (venv/кэш игнорируются) | **строгий**: изменение обязано компилироваться И содержать зелёный `test_*.py` (pytest) на именно исправленное поведение; после мержа автоматически планируется рестарт затронутых сервисов в безопасном порядке (см. «Безопасный рестарт»), а при наличии активных задач — откладывается с явной пометкой |

Правки вне whitelist путей отклоняются и на этапе ревью, и при мерже.
Тесты гейта: `it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q`.

## Откат/бэкап
Код — git; состояние — `pg_dump mcp_registry` (или копия `data/*.db*` на SQLite);
конфиги — `.env`,
`~/.config/opencode`, `/etc/nginx`. Пример полного бэкапа:
`/root/backups/20261123-pre-open-hardening/RESTORE.md`.

## Android-тулчейн (сборка APK)

Состав и версии пинятся в `it-lead-mcp-server/build_environment/build-environment.json`
(android-sdk 34 + gradle 8.7 с sha256). Корень тулчейна берётся из `MCP_TOOLCHAIN_DIR`
в `.env`, абсолютных путей в коде нет.

Установка на хост (идемпотентно, повторный запуск — no-op):

```bash
set -a; . ./.env; set +a
bash it-lead-mcp-server/deploy/install_build_toolchain.sh   # SDK (если ещё не стоит)
python3 -m pip install --no-deps -e it-lead-mcp-server       # или PYTHONPATH=it-lead-mcp-server
PYTHONPATH=it-lead-mcp-server python3 -m build_environment.installer  # gradle: скачивание + sha256-проверка
```

Проверка: `$MCP_TOOLCHAIN_DIR/gradle/8.7/bin/gradle --version`; сборка APK —
`build_environment.android_project.build_apk` (env: ANDROID_HOME, GRADLE_USER_HOME).
Эмулятор выключен (`EMULATOR_ENABLED=false`): QA проверяет APK статически
(zip + aapt2 badging + apksigner verify), запуск на устройстве — вне контура.

### Раздача артефактов (APK и др.)

`deploy/nginx/artifacts.conf` -> `/etc/nginx/mcp-deployments/artifacts.conf`:
`/artifacts/` отдаётся с того же nginx-порта 3080, что и деплои задач
(`alias /var/www/artifacts/`, MIME apk). Наружный URL для телефона:
`http://<host>:3080/artifacts/<task>/<file>` — порт 8000 (uvicorn напрямую)
извне недоступен. После правки конфига: `nginx -t && systemctl reload nginx`.
