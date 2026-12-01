# Task-1796101430011 — binary-артефакт: выложить, отдать по HTTP, не деплоить

## Why
Конвейер заточен под веб: после QA идут `_deploy_multifile` →
`_deployment_healthy` → `_capture_screenshot` → `_visual_gate` →
`_run_client_acceptance` (`it_lead_mcp_server/utils/task_assignment.py`, блок
`want_deploy`, 1977–2037). Для не-веб deliverable (APK, CLI-бинарь, образ) они
бессмысленны: контейнер не поднимется, скриншота нет.
Поле `artifact_kind` (введено предыдущей задачей в metadata) в дереве нигде не
читается — `grep -rn "artifact_kind"` даёт 0 совпадений. Для `binary` нужен путь
«собрал → выложил → отдал ссылку с хешем»: запросчику надо поставить APK на
телефон одним тапом и сверить целостность.

## What changes
- Монтированный каталог `/artifacts/<task_id>/<file>` в web-ui backend по образцу
  `/shots` (`web-ui/backend/main.py:111-112`); корень — `ARTIFACTS_DIR` из `.env`
  (дефолт `/var/www/artifacts`), не хардкод.
- `TaskAssignmentManager`: при `artifact_kind=binary` после QA-гейта файл из
  results-дерева (`/tmp/mcp-vibe-coding-git/repo/results/<task_id>`) копируется в
  `ARTIFACTS_DIR/<task_id>/`, считается `sha256` и размер, в metadata пишется
  `artifact: {name, url, sha256, size, kind}`. Deploy-стадии не вызываются; в
  activity — `artifact_published` вместо `deploy_done`.
- `get_task_history` (`handlers/extended_server_handlers.py:1397`) и
  `formatted_history` (`main.py:1787-1801`) пробрасывают `artifact` как `screenshots`.
- Фронт: блок «Артефакт» в диалоге истории задачи (`TaskManagement.jsx`, рядом с
  `Render`, 959–969) — скачать + `sha256` + размер; `artifact_published` в «зелёном»
  списке событий (986); в `vite.config.js` — прокси `/artifacts`.
- Очистка: `ARTIFACTS_DIR + "/{task}"` в `DISK_PURGE` (`task_lifecycle.py:21`) и
  purge в `delete_task_endpoint` (`main.py:971-981`) рядом с чисткой `task-files`.
- Доки в том же диффе: `.env.example`, `DEPLOY.md:64`, `deploy/provision.sh:183`,
  `deploy/install.sh:85`. Тесты: `tests/test_binary_artifact.py`.

## Impact
- Файлы: `web-ui/backend/main.py`, `web-ui/frontend/vite.config.js`,
  `web-ui/frontend/src/components/TaskManagement.jsx`,
  `it_lead_mcp_server/utils/task_assignment.py`, `it_lead_mcp_server/utils/task_lifecycle.py`,
  `it_lead_mcp_server/utils/artifact_publish.py` (новый),
  `it_lead_mcp_server/handlers/extended_server_handlers.py`, доки, `.env.example`.
- Зависимости: только stdlib (`hashlib`, `shutil`); фронт — существующий MUI 5.
  Схема БД не меняется: `metadata` — существующий `jsonb` (`_merge_metadata`,
  `task_assignment.py:856`). Не затрагивается: `deploy/nginx-edge.conf` (3080,
  только деплои), зеркала Products, ретро, веб-маршрут конвейера (при
  `artifact_kind != "binary"` — без изменений).
- Риски: размер бинарника (лимит 500 МБ, как у вложений, `main.py:1012`), выход за
  каталог (валидация `task_id` по образцу `_task_files_dir`, 990-993).
