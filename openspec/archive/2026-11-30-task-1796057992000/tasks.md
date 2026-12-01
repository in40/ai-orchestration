# Tasks

- [ ] 1.1 В `task_assignment.py` добавить `_resolve_artifact_kind(task_description, metadata)`: флаг из metadata > ключевые слова > default web-service; таблица ключей (apk/андроид/android; cli/консольная утилита/command-line; container-only/только образ).
- [ ] 1.2 Вызвать разрешение в `assign_and_forward_task` до LLM-плана; записать `_merge_metadata` + `_log_activity("artifact_kind_resolved", …)` с kind/subtype/source.
- [ ] 1.3 В multifile-блоке (l.1916–2037) ветка по artifact_kind: binary → не вызывать `_deploy_multifile`/`_deployment_healthy`/`_capture_screenshot`/`_visual_gate`/`_run_client_acceptance`, activity `web_gates_skipped`; web-service → путь не трогать.
- [ ] 1.4 Реализовать `_run_binary_artifact_gate(task_id, git_url)`: реестровый поиск qa-engineer (шаблон l.340–358), `tools/call validate_binary_artifact`, activity `binary_gate` = PASS / FAIL:<отчёт> / `SKIPPED fail-open: <причина>`; FAIL → needs_revision.
- [ ] 2.1 В `qa_engineer_handlers.py` зарегистрировать инструмент `validate_binary_artifact` в `_add_qa_tools` + ветка `_execute_tool`.
- [ ] 2.2 Реализовать `_validate_binary_artifact`: `_fetch_result_dir`, поиск файла, магические заголовки (`PK\x03\x04`+AndroidManifest.xml / `\x7fELF`), отчёт {passed, checks, report}.
- [ ] 2.3 APK: `AAPT2_BIN` из окружения, `aapt2 dump badging` → package/minSdk/targetSdk; подпись — APKANALYZER_BIN или META-INF/*.RSA в zip; при отсутствии AAPT2_BIN — ошибка `AAPT2_BIN is not set or not executable - set AAPT2_BIN in .env`.
- [ ] 3.1 `AddTaskForm.jsx`: селектор «Тип артефакта» + подтип; проброс в `context.artifact_kind`/`artifact_subtype`.
- [ ] 3.2 `web-ui/backend/main.py`: проброс `artifact_kind`/`artifact_subtype` из context в metadata (l.529–546).
- [ ] 4.1 Создать `it-lead-mcp-server/tests/` с `conftest.py` (sys.path).
- [ ] 4.2 `test_artifact_kind.py`: таблица кейсов (явный флаг, каждое ключевое слово, приоритет флага над словами, default).
- [ ] 4.3 `test_gate_selection.py`: на замоканных методах менеджера — binary не зовёт deploy/smoke(http)/visual, зовёт validate_binary_artifact; web-service зовёт прежние.
- [ ] 4.4 `test_validate_binary_artifact.py`: фикстуры — поддельный APK (zipfile + AndroidManifest.xml + META-INF/CERT.RSA), стаб aapt2; кейсы: успех / битый заголовок / AAPT2_BIN не задан → громкая ошибка; fail-open виден в activity-моке.
- [ ] 4.5 Прогнать `python -m pytest it-lead-mcp-server/tests -q` — зелёные; регресс существующих тестов не сломан.
- [ ] 5.1 `DEPLOY.md`: переменные `AAPT2_BIN` (и опц. `APKANALYZER_BIN`) в `.env`, подсказка по установке Android SDK build-tools.
- [ ] 5.2 `README.md` (корневой и `it-lead-mcp-server/README.md`): раздел artifact_kind и бинарного гейта в том же диффе.
