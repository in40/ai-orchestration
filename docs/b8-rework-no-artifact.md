# B8: rework/resume-путь не публикует бинарный артефакт (обнаружено боем 15.12)

**Суть.** Завершение rework (`it-lead-mcp-server/it_lead_mcp_server/utils/task_assignment.py:~4711-4734`: selffix → product_sync → docs → done) не вызывает `_finalize_binary_artifact` — для `artifact_kind` binary/android-apk задача доходит до `done` без `artifact_url`, без события `artifact_published`, минуя P8 HEAD-пробу.

**Доказательство.** task-aichat-v3-001: done «Rework deliverable: QA passed (no deploy expected)», PR #4 открыт, `app-debug.apk` был собран в workspace, но не опубликован; `artifact_url` в metadata отсутствовал. Нарушен P8-инвариант «done ⇒ артефакт отдаётся по URL».

**Корень.** Публикация и P8-проба живут только в `_finalize_binary_artifact` (первичный путь); rework-ветка и resume из неё её минуют.

**Предлагаемое решение.** В rework-завершении перед `_update_task_status(done)`: если metadata даёт binary-вид — вызывать `_finalize_binary_artifact(task_id, metadata, ...)` (он умеет publish + HEAD-пробу + notify и возвращает True для остановки done).

**Приёмка.** Rework android-apk задачи ⇒ `artifact_url` в metadata + HEAD 200 + событие `artifact_published`; тест с мок-публикацией на rework-ветке.

**Ремедиация v3-001 (выполнена 15.12).** Workspace с APK был очищен до публикации; APK пересобран из head PR#4 (4fa8c99), опубликован конвейерным публикатором, в metadata проставлен `artifact_url`, в activity записано `artifact_published_manual` с честным происхождением.

**Приоритет.** Выше B4 (детерминированно ломает P8-инвариант на каждом rework бинарной задачи — тихий done без deliverable), ниже B1 (смержен).
