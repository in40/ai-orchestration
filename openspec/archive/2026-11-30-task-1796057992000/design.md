# Design

## 1. Разрешение artifact_kind (IT-Lead)
`TaskAssignmentManager._resolve_artifact_kind(task_description, metadata)` в
`it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py`, вызов из
`assign_and_forward_task` (l.2377) до LLM-плана. Без LLM:
- приоритет — явный `metadata["artifact_kind"]`/`["artifact_subtype"]` (из формы как
  `context.artifact_kind`; распаковка вложенных metadata — l.1201–1213);
- иначе регистронезависимые ключи описания (первое совпадение): `apk|андроид|android`
  → binary/android-apk; `cli|консольная утилита|command-line` → binary/cli;
  `container-only|только образ` → binary/container-only; иначе web-service;
- итог: `_merge_metadata({"artifact_kind","artifact_subtype","artifact_kind_source"})`
  + `_log_activity(task_id, "artifact_kind_resolved", agent="it-lead",
  detail=json.dumps({kind, subtype, source}))`.

## 2. Выбор набора гейтов
В multifile-потоке (блок l.1916–2037): `web-service` — путь не меняется (регресс
запрещён). `binary` — `_run_qa_gate` только с `validate_artifact` (целостность
дерева), HTTP-`smoke_run` не дёргается; весь блок `want_deploy` (l.1977–2037:
`_deploy_multifile`→`deploy_web_application`, `_deployment_healthy`,
`_capture_screenshot`, `_visual_gate`, `_run_client_acceptance`) пропускается с
activity `web_gates_skipped: artifact_kind=binary`. Вместо него —
`_run_binary_artifact_gate(task_id, git_url)`: тот же реестровый поиск qa-engineer
endpoint, что в `_run_qa_gate` (l.340–358), `tools/call validate_binary_artifact
{task_id, git_url, subtype}`; activity `binary_gate` = PASS / FAIL:<отчёт> /
`SKIPPED fail-open: <причина>` (шаблон l.345/357/389/603); FAIL →
`_update_task_status(…, "needs_revision", …)`.

## 3. QA-инструмент validate_binary_artifact
`qa-engineer-mcp-server/mcp_std_server/handlers/qa_engineer_handlers.py`:
регистрация в `_add_qa_tools`, ветка `_execute_tool` (l.110), реализация
`_validate_binary_artifact`:
- дерево — переиспользуем `_fetch_result_dir(task_id, git_url)` (l.131);
- файл на месте (`*.apk` / исполняемый cli); нет → `passed=false,
  errors=["artifact file not found"]`;
- магический заголовок (4 байта): APK → `PK\x03\x04` + `AndroidManifest.xml` в zip
  (stdlib `zipfile`); cli → `\x7fELF`;
- APK-анализ: `AAPT2_BIN = os.environ.get("AAPT2_BIN")`; не задан/не исполняется →
  `RuntimeError("AAPT2_BIN is not set or not executable - set AAPT2_BIN in .env")`
  (прецедент громкой ошибки — `results_repo_url()` l.20–27); иначе
  `aapt2 dump badging` → package/minSdkVersion/targetSdkVersion; подпись —
  `apkanalyzer apk validate` при заданном `APKANALYZER_BIN`, иначе наличие
  `META-INF/*.RSA|*.DSA|*.EC` в zip;
- возврат `{"passed", "checks": [...], "report": {package, min_sdk, target_sdk,
  signed, magic, file}}` — IT-Lead пишет JSON в detail события `binary_gate`.

## 4. Формы и проброс

`AddTaskForm.jsx`: MUI `FormControl`+`Select` «Тип артефакта» (+подтип), в
`fullTaskData.context` — `artifact_kind`, `artifact_subtype` (образец —
`deploy_after_implementation`, l.119). `web-ui/backend/main.py`: в сборке metadata
(l.529–546) — `"artifact_kind": context.get("artifact_kind", "web-service")` и subtype.

## 5. Тесты (`python -m pytest it-lead-mcp-server/tests -q`)
Каталог `it-lead-mcp-server/tests/` создаётся (сейчас нет): `conftest.py` (sys.path),
`test_artifact_kind.py` (таблица кейсов), `test_gate_selection.py` (менеджер с
замоканными `_deploy_multifile`/`_run_qa_gate`/`_visual_gate`/`_run_binary_artifact_gate`:
binary → веб-гейты не вызваны), `test_validate_binary_artifact.py` (поддельный APK:
`zipfile` + AndroidManifest.xml + `META-INF/CERT.RSA`; aapt2 — замоканный стаб с
badging-выводом; кейсы: успех / битый заголовок / AAPT2_BIN не задан → громкая
ошибка; fail-open виден в activity-моке).

## 6. Deploy-констрейнт
Только stdlib (`zipfile`, `subprocess`, `os`, `json`, `re`) — репозиторий python-only,
node-сборка не нужна; aapt2 в образ не кладётся, путь внешний через `AAPT2_BIN`
(документируется в DEPLOY.md).
