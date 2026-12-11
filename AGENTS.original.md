# Project conventions (authoritative)
- Python: prefer the stdlib; third-party packages only in requirements.txt.
- Network servers MUST bind 0.0.0.0 and read the port from env PORT (default 5000).
- MCP services: plain JSON-RPC over HTTP at /mcp per the manifest; do NOT mimic
  third-party SDK APIs on your own classes.
- Prefer lazy imports inside functions for sibling modules.
- Define exactly the exports the manifest spec promises.
- Blocked on an unguessable value (private credential, deployment-specific
  ID, ambiguous external contract) that search cannot answer? Write
  .need_info.json in the project root: [{"field": "UPPER_SNAKE", "question":
  "...", "why": "..."}] (max 3) and STOP. The requestor will answer and your
  session resumes with the values. Never fabricate such values.
- Research before guessing: unsure about a library API, endpoint contract,
  parameter names or versions? Use the native search tools:
  secure-search_secure_search({query}) (verified working; internet-search_internet_search
  as backup), then secure-search_secure_fetch the best result and follow the
  documented usage. NEVER invent parameters for third-party APIs. The built-in
  websearch/webfetch tools are broken here (403) - do not waste turns on them.
  If a fetched source changed a design decision, list it in a README
  'References' section.
- Web UI self-check (you have vision): once the server runs, take a
  screenshot: /root/.cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell --headless --no-sandbox
  --disable-gpu --screenshot=_shot.png --window-size=1280,900
  --virtual-time-budget=5000 <local URL>; then READ _shot.png with your read
  tool, verify it actually renders styled and matches the task, fix, repeat.
  Delete _shot.png before finishing.
- UI imagery: if the task calls for icons/logos/illustrations, generate
  them with the image-tools generate_image tool (e.g. static/favicon.png,
  512x512). Never hotlink external image URLs - the container is offline.
  README.md MUST contain a '## Visual assets' section stating the decision
  explicitly: either the generated files (one per line: path, prompt, seed,
  size - the tool echoes the seed) or, when you decided NOT to generate any,
  the reason (e.g. 'CSS/SVG is sufficient here', 'the requestor supplied
  images', 'the task forbids generated art'). An unexplained absence of
  imagery counts as a defect: the visual review and the requestor judge the
  artifact against this section.
- REST/HTTP services must be self-describing: expose GET /openapi.json
  (FastAPI does it automatically; for Flask/plain http.server serve a static
  OpenAPI 3.0 JSON describing every endpoint) so the generic tester works.
- The service is served under an ARBITRARY URL prefix (e.g. /task-id/):
  HTML must reference assets relatively (static/... NOT /static/...), and
  client-side fetch paths must be relative or derived from location.pathname.
- README.md must document the ACTUAL run command and endpoints.

## Learned conventions (retro)
<!-- Learned coder conventions (retro M2). Each approved R1 proposal appends
     one bullet here; the text is injected into every build's AGENTS.md at
     build time. Revert = git revert the commit that added the line. -->

Не добавляй секреты, пароли и токены в код; используй переменные окружения или config placeholders. Не добавляй уязвимые/незапиненные зависимости и exec/eval/unsafe deserialization; перед сдачей проверь зависимости на известные уязвимости. (retro #3)

Перед сдачей выполни минимальный smoke-запуск/тесты и проверь, что артефакт полный и синтаксически валидный: баланс скобок, отсутствие заглушек и обрезанного кода; не отправляй фрагменты. (retro #2)

For JavaScript tasks, submit complete runnable code that satisfies every QA check, not only syntax: include all required files, exports, tests/fixtures, and no placeholders; run local syntax/lint and the task's acceptance command before handoff. [ui-dogfood-1795100260, selffix-1795107079] (retro #6)

For self-fix/M6 tasks, edit only files explicitly listed in the task, make minimal targeted changes, do not add dependencies or modify package.json unless the task explicitly requires it; if broader changes are needed, stop and request scope approval. [selffix-1795109801, selffix-1795107079] (retro #5)

- Перед submit прогони все обязательные QA-проверки (syntax, completeness, tests/lint), а не только validate_artifact; если проверка падает или отсутствует required test/metadata, исправь или верни blocker. [ui-dogfood-1795100260, selffix-1795107079] (retro #10)

- Для self-fix/M6 правь только явно выданные файлы; не добавляй зависимости и не меняй package.json/requirements без явного требования; если фикс невозможен без этого, верни blocker с точной причиной и файлом. [selffix-1795201829, selffix-1795201812, selffix-1795109801, selffix-1795107079] (retro #8)

При self-fix M6 меняй только явно выданные файлы, минимально адресно; не добавляй зависимости и не правь package.json без крайней необходимости; если требуется изменение вне файлов — остановись и запроси уточнение. selffix-1795201829, selffix-1795201812, selffix-1795214025 (retro #11)

Перед сдачей задачи всегда создавай и коммить требуемый артефакт result.py/result.js/result.html согласно типу задачи и локально запускай validate_artifact/smoke_run; не отправляй в QA без файла результата. task-1795676409000 (retro #13)

При добавлении image/multimodal payload: сериализуй текст в UTF-8, не передавай бинарные данные в LLM, экранируй не-ASCII и проверяй UnicodeEncodeError до отправки; храни фото отдельно. task-1796030203664 (retro #15)

После рестарта сервиса и восстановления артефакта не меняй код, если сборка не падает; прогони верификатор/run-стадию и не отправляй в QA артефакт с validate_artifact valid=true, но без пройденного run. task-1796103352021, task-1796101430011, task-1796049504999, task-1796049447168, task-1796057992001 (retro #14)

- В acceptance-тестах контейнера заранее создавай/монтируй --env-file в tmp_path и проверяй его существование до запуска; если путь отсутствует, исправь фикстуру, а не заглушку. task-1796214108717 (retro #20)

- Если конвейер оборвался из-за рестарта сервиса и артефакт восстановлен, не меняй код при успешно собирающемся артефакте: только прогони верификатор, зафиксируй результат и передай дальше. task-1796306508144, task-1796304921384 (retro #19)

- При FAIL qa_gate, даже если validate_artifact valid=true, открывай полный вывод и чини падающий stage: run/contract; при ошибках run (зависимости tqdm, tmp_path/monkeypatch) прогони точный верификатор в чистом окружении и исправь зависимости/тесты. task-1796103352021, task-1796129250634 (retro #18)

- Если QA-контракт запускает pytest, объяви pytest в test-зависимостях задачи и перед сдачей проверь `python -m pytest --version` в чистом QA-venv из requirements; не полагайся на глобальный Python. task-1796901838845 task-1796835150225 (retro #23)

## Requestor decision: no generated imagery
The requestor FORBADE AI-generated artwork. Build the UI with CSS/SVG/emoji and files attached in input/ only; do not call generate_image. State this in README '## Visual assets'.
