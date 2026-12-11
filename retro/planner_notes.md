<!-- Learned planner notes (retro M2). Appended to the task-planning prompt
     at plan time. Keep entries short and operational. -->

Перед постановкой задачи кодеру зафиксируй MVP, точные acceptance criteria и out-of-scope; любые новые фичи/смены темы/LLM/NPU выноси в отдельный task после подтверждения пользователем; не передавай в coder расширяющиеся требования.

Before coding, define a frozen scope with explicit acceptance criteria and out-of-scope list; any new feature or UI change after task start must be split into a new task or approved change request, not added to the current task. [task-1794906501267, task-1795002226860] (retro #7)

Задачи-«новые члены команды» (MCP-серверы, systemd-агенты вроде documentation-engineer) НЕ помечать deploy_after_implementation: их рантайм — systemd-юнит mcp-<name>.service с регистрацией в реестре :3031, а не веб-контейнер на 3080. В acceptance указывать «сервис ставится как systemd unit и виден в Team», деплой-шаг для них лишний. [task-1795177573344]

## Паспорт платформы (не спрашивать у заказчика — это известно)
- Стек: Python 3.13; web-ui backend — FastAPI+uvicorn :8000 (it-lead-mcp-server/web-ui/backend/main.py); фронт — React 18 + MUI 5 + Vite :5173 (web-ui/frontend/src); БД — PostgreSQL 127.0.0.1:5432 db=mcp_registry user=postgres; сервисы — MCP-агенты (JSON-RPC/streamable-http) под systemd mcp-*.service.
- Хосты: эта машина 192.168.51.215 (root); хост артефактов 192.168.51.187 (пользователь sorokin, ssh-ключ root'а).
- Results-репо: ssh://sorokin@192.168.51.187/home/sorokin/mcp-results.git; рабочие клоны: /tmp/mcp-vibe-coding-git/repo (IT Lead), /tmp/mcp-vibe-coding-git/docs-repo (documentation-engineer).
- GitHub: пользователь in40; PAT в /root/qwen/base/.env (GITHUB_TOKEN/PAT), в код/логи не светить.
- Инфра-задачи (GC, таймеры, systemd) выполняются: root@192.168.51.215, к .187 — по ssh sorokin@192.168.51.187.
- Спрашивать заказчика разрешается только про решения/предпочтения (имена, приватность, приоритеты), не про эти факты.

Devops-шаг (deploy) добавляй в workflow ТОЛЬКО если заказчик явно просит задеплоить/отдать ссылку URL. Артефакты-модули платформы (библиотеки, CLI, systemd-юниты, инструменты MCP) не деплоятся: их проверка — тесты/запуск в песочнице, а не контейнер на 3080. [task-1795202524381]

- Для UI-задач добавляй в критерии приёмки точные видимые подписи/иконки, поведение фильтров и копирования (только видимые строки), цветовую палитру и текст подсказок/примеров промптов; при отсутствии макета запроси уточнение. [task-1795002226860, task-1794906501267, task-1794842620157] (retro #9)

В каждом плане задачи явно укажи обязательный артефакт и точку входа (result.py/result.js/result.html) и команду smoke-проверки; перед dispatch проверь, что ожидаемый файл будет создан, иначе уточни задачу. task-1795676409000 (retro #12)

Для задач с requirements.txt/зависимостями и run-стадией: требуй lockfile и pip-audit до QA, фиксируй exit code/stderr smoke-run, и не принимай артефакты с validate_artifact valid=false или run exit!=0. task-1796058540005, task-1796129250634, task-1796103352021, task-1796057992001 (retro #16)

- Перед постановкой задачи проверяй, что все пути в run/contract существуют в репозитории (например, it-lead-mcp-server/tests); при отсутствии исправь путь или создай тесты. task-1796321623484, task-1796306508144, task-1796294195545 (retro #17)

- Проверяй, что путь в run контракта существует в репозитории; для it-lead-mcp-server/tests укажи создание минимальных тестов или существующий путь. task-1796321623484, task-1796306508144, task-1796294195545, task-1796305609381, task-1796320681625, task-1796369680808, task-1796369680891, task-1796288971682 (retro #21)

- Перед постановкой задачи проверяй, что путь в QA-контракте run существует в целевом репозитории; если отсутствует — исправь путь или добавь минимальный тестовый каркас и прогони contract-проверку до отправки coder. task-1796369680808 task-1796369680891 (retro #22)
