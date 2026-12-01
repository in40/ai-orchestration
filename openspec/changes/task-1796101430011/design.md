# Design

## Контракт metadata
Решение даёт одно поле — `metadata.artifact_kind`, читаемое существующим хелпером с допуском к вложенности (`_md_value`, `task_assignment.py:903-909`). Блок пишется одним `_merge_metadata` (jsonb-конкатенация, `:856`):
`{"artifact": {"name": "app-release.apk", "url": "/artifacts/<task_id>/app-release.apk", "sha256": "<64 hex>", "size": 18374653, "kind": "binary"}}`.
`url` — относительный путь того же вида, что `screenshots[].url` (`/shots/{task_id}/{stage}.png`, `:2233`), поэтому фронт работает и через vite-прокси, и через внешний домен.

## Новый модуль it_lead_mcp_server/utils/artifact_publish.py
Чистые функции без БД и сети — тесты не поднимают `TaskAssignmentManager` (образец: `tests/test_selffix_gate.py` подменяет `sf.RESULTS_LOCAL`).
- `artifacts_root()` → `os.environ.get("ARTIFACTS_DIR", "/var/www/artifacts")`.
- `BINARY_EXTS = {".apk",".aab",".ipa",".exe",".bin",".jar",".whl",".deb",".rpm",".iso",".img",".zip"}`; `find_binary(tree)` — самый большой файл с таким расширением (`os.walk`, симлинки пропускаем) или `None`.
- `publish(tree, task_id, root=None)` → `{"name","url","sha256","size"}`: `shutil.copy2` в `<root>/<task_id>/<name>`, `sha256` потоково по уже скопированному файлу (хеш того, что реально отдаётся), `size` — `os.path.getsize` после копирования; `MAX_ARTIFACT_BYTES = 500*1024*1024` — как у вложений (`main.py:1012`).
- `deploy_stages_skipped(md)` → `'"artifact_kind": "binary"' in json.dumps(md or {}).lower()` — та же техника, что у `_md_flag`.

## web-ui/backend/main.py
По образцу `/shots` (70, 111-112): `ARTIFACTS_DIR = os.environ.get("ARTIFACTS_DIR", "/var/www/artifacts")`, `os.makedirs(ARTIFACTS_DIR, exist_ok=True)`, `app.mount("/artifacts", StaticFiles(directory=ARTIFACTS_DIR), name="artifacts")`.
`_artifacts_dir(task_id)` — валидация `task_id` копия с `_task_files_dir` (400 на `..`, `/`, `\`, `\x00`). В `delete_task_endpoint` (971-981) рядом с `shutil.rmtree(_task_files_dir(task_id))` — тот же `rmtree` для `_artifacts_dir(task_id)`. В `formatted_history` (1787-1801) — `"artifact": history_result.get("artifact")`.

## it_lead_mcp_server/utils/task_assignment.py
В `_execute_multifile_plan` (1739) — ветка после security-gate (1956-1976) и до `want_deploy` (1977): если `deploy_stages_skipped(metadata)`, то `art = self._publish_binary_artifact(task_id)`; при `None` — `needs_revision` с причиной «binary artifact not found in the results tree» и `return`; иначе `_finalize_selffix` → `_sync_product_mirror` → `_generate_docs` → `_update_task_status(task_id, "done", f"Binary artifact published: {art['name']} ({art['size']} bytes)")` и `return`.
Ранний `return` до `want_deploy` значит: `_deploy_multifile`, `_deployment_healthy`, `_capture_screenshot`, `_visual_gate`, `_run_client_acceptance` для binary не вызываются ни при каких флагах.
`_publish_binary_artifact(self, task_id)`: источник — `os.path.join(RESULTS_LOCAL, "results", task_id)`, `RESULTS_LOCAL = "/tmp/mcp-vibe-coding-git/repo"` (`task_lifecycle.py:19`, он же в `:2110`, `:4167`); нет дерева — self-heal `git pull` по образцу `_adopt_existing_results` (4163-4191); далее `artifact_publish.publish`, на успех `_merge_metadata({"artifact": art})` + `_log_activity(task_id, "artifact_published", agent="it-lead", detail=f"{name} · {size} B · sha256 {sha[:16]}…")`, на провал — `artifact_publish_failed` и `None`.

## Отдача и очистка
`task_lifecycle.py:21` — в `DISK_PURGE` добавить `os.environ.get("ARTIFACTS_DIR", "/var/www/artifacts") + "/{task}"` (`_purge_disk` каталоги уже умеет, `_purge_results` уже убирает `results/<task>` из git).
`vite.config.js` — в `server.proxy` рядом с `'/shots'`: `'/artifacts': { target: 'http://localhost:8000', changeOrigin: true }`; фронт в бою — vite dev (`systemd/mcp-web-ui-frontend.service`), наружный nginx не трогаем.
`deploy/provision.sh:183` — `ARTIFACTS_DIR=/var/www/artifacts` в генерируемый `.env`; `deploy/install.sh:85` — `mkdir -p ${ARTIFACTS_DIR:-/var/www/artifacts}` рядом с `${SHOTS_DIR:-/var/www/shots}`.

## Тесты и деплой-ограничение
`tests/test_binary_artifact.py` в стиле `test_selffix_gate.py`: публикация фикстуры (url+sha256+размер против `hashlib.sha256` от байтов), `deploy_stages_skipped`, шпионы на deploy-стадиях, очистка через `task_lifecycle._purge_disk` после `importlib.reload` с подменённым env.
Образы платформы — python-only (stdlib + fastapi/httpx), node в конвейер не добавляем: `npx vite build` — только проверка сборки фронта. Новых сервисов, systemd-юнитов и mount-ов nginx нет: `/artifacts` живёт внутри существующего `mcp-web-ui-backend.service`.
