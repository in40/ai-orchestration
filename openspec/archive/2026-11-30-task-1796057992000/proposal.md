# Proposal: Не-веб артефакты в конвейере (artifact_kind + validate_binary_artifact)

## Why

Цепочка гейтов в `it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py`
заточена под «python-сервис в docker, проверить HTTP»: `_run_qa_gate`
(validate_artifact + smoke_run) → `_security_gate` → `_deploy_multifile`
(devops `deploy_web_application`) → `_deployment_healthy(url)` → `_capture_screenshot`
→ `_visual_gate` (`visual_review` по URL) → `_run_client_acceptance(url)`. Для
артефакта «файл на устройство» (APK, CLI-бинарник, container-only образ) проверять
нечего: healthcheck не имеет URL, скриншотить нечего, деплоить «как веб» некуда.
Сейчас такая задача либо падает на веб-гейтах, либо (хуже) проходит их вхолостую.

## What changes

1. **artifact_kind** — детерминированное разрешение типа артефакта в IT-Lead:
   `"web-service"` (по умолчанию, регресса нет) | `"binary"` (подтипы
   `android-apk` | `cli` | `container-only`). Источник — явный флаг формы
   (`context.artifact_kind` → metadata), иначе ключевые слова описания. Решение
   пишется в metadata + событием `artifact_kind_resolved` в activity — не остаётся
   догадкой модели.
2. **Выбор гейтов**: при `artifact_kind != "web-service"` конвейер НЕ вызывает
   `deploy_web_application`, HTTP `smoke_run`, `visual_review`/screenshot; вместо
   них — новый гейт `validate_binary_artifact`.
3. **Новый QA-инструмент `validate_binary_artifact`** (`qa_engineer_handlers.py`):
   файл на месте; формат по магическому заголовку (APK → `PK\x03\x04`, ELF → `\x7fELF`);
   для APK — package/minSdk/targetSdk и подпись через aapt2 (путь из `.env`,
   `AAPT2_BIN`; при отсутствии — громкая ошибка `set AAPT2_BIN in .env`).
   Результат PASS/FAIL + структурированный отчёт в activity.
4. **Ни одного нового тихого fail-open**: недоступный анализатор →
   `SKIPPED fail-open: <причина>` в activity — по образцу `qa_gate`
   (l.345/357/389) и `security_gate` (l.603).

## Impact

- `it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py` — разрешение
  artifact_kind, ветвление гейтов, `_run_binary_artifact_gate`.
- `qa-engineer-mcp-server/mcp_std_server/handlers/qa_engineer_handlers.py` —
  инструмент `validate_binary_artifact`.
- `it-lead-mcp-server/web-ui/backend/main.py` + `frontend/.../AddTaskForm.jsx` —
  флаг формы (по образцу `deploy_after_implementation`).
- `it-lead-mcp-server/tests/` — новый каталог pytest (сейчас не существует);
  `README.md`, `DEPLOY.md` — `AAPT2_BIN` в том же диффе.
