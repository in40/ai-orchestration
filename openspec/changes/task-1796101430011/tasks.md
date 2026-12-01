# Tasks
- [ ] 1.1 `it_lead_mcp_server/utils/artifact_publish.py`: `artifacts_root()`,
      `BINARY_EXTS`, `find_binary`, `publish`, `deploy_stages_skipped`, `MAX_ARTIFACT_BYTES`
- [ ] 1.2 `web-ui/backend/main.py`: `ARTIFACTS_DIR` из env + `os.makedirs` +
      `app.mount("/artifacts", StaticFiles(...))` + `_artifacts_dir(task_id)`
- [ ] 1.3 `web-ui/backend/main.py`: purge `_artifacts_dir(task_id)` в
      `delete_task_endpoint`; `"artifact"` в `formatted_history`
- [ ] 1.4 `handlers/extended_server_handlers.py`: `"artifact": md.get("artifact")`
      в результат `get_task_history` (рядом с `"screenshots"`, 1397)
- [ ] 1.5 `task_assignment.py`: метод `_publish_binary_artifact(self, task_id)`
- [ ] 1.6 `task_assignment.py`: ветка `deploy_stages_skipped(...)` в
      `_execute_multifile_plan` после security-gate и до `want_deploy`, ранний `return`
- [ ] 1.7 `task_lifecycle.py`: `ARTIFACTS_DIR + "/{task}"` в `DISK_PURGE`
- [ ] 1.8 `web-ui/frontend/vite.config.js`: прокси `/artifacts` → `localhost:8000`
- [ ] 1.9 `TaskManagement.jsx`: блок «Артефакт» в диалоге истории (перед `Render`);
      `artifact_published` в список успешных событий (986)
- [ ] 1.10 Доки: `.env.example`, `DEPLOY.md:64`, `deploy/provision.sh:183`,
      `deploy/install.sh:85`
- [ ] 2.1 `tests/test_binary_artifact.py`: публикация фикстуры — url+sha256+размер
      сходятся с `hashlib.sha256` от байтов
- [ ] 2.2 там же: `deploy_stages_skipped` true/false; шпионы на
      `_deploy_multifile`/`_deployment_healthy`/`_visual_gate` не вызваны для binary
- [ ] 2.3 там же: `_purge_disk` удаляет `<ARTIFACTS_DIR>/<task>` (env + reload модуля)
- [ ] 3.1 `python -m pytest it-lead-mcp-server/tests -q` — зелёно
- [ ] 3.2 `npx vite build` в `web-ui/frontend` — зелёно
- [ ] 3.3 Ручная проверка binary-задачи: `curl -I /artifacts/<task>/<file>` = 200,
      в activity `artifact_published` и нет `deploy_done`, в диалоге блок «Артефакт»
