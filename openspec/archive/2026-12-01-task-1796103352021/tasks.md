# Tasks

- [ ] 1.1 Создать `it-lead-mcp-server/it_lead_mcp_server/utils/acceptance_gates.py`: `RESULTS_LOCAL`, `SKIP_TOP`, `enabled()`, `tree_files()`, `mirror_files()`, `changed_existing_files()`, `artifact_present()` — только stdlib + `git`, без БД и сети.
- [ ] 1.2 В `task_assignment.py` добавить `_acceptance_block_product(self, task_id, metadata, git_url) -> Optional[str]` по контракту из design.md (нет `product_id` → `None`; пустое/недоступное зеркало → `None` + событие `product_noop_skip`).
- [ ] 1.3 Врезать вызов 1.2 в `_execute_multifile_plan` перед `self._sync_product_mirror(task_id, metadata)` в обеих ветках (deploy-ветка ~2027 и обычная ~2040): при причине — `_log_activity(..., "product_noop", ...)` c объяснением в `detail`, `_update_task_status(task_id, "needs_revision", "product files untouched")`, `return`.
- [ ] 1.4 В `_update_task_status` (3232) добавить гейт артефакта для `status == "done"` и `force=False`: нет `git_url`/results-дерева → запись `needs_revision` с причиной `no artifact` + событие `no_artifact`, возврат `False`.
- [ ] 1.5 Заменить прямые `UPDATE task_registry SET status='done'` в workflow-поллере (3751–3764, 3909–3925) на `self._update_task_status(task_id, "done", <тот же reason>)`, убрать ручную сборку `status_history` в этих ветках.
- [ ] 1.6 Добавить `PRODUCT_NOOP_GATE=1` и `ARTIFACT_GATE=1` с комментарием в `.env.example` и в блок конфигурации `it-lead-mcp-server/start_it_lead_server.sh`.
- [ ] 2.1 Создать `it-lead-mcp-server/tests/test_acceptance_gates.py`: фикстуры — локальный git-репозиторий-зеркало в `tempfile.mkdtemp()` и results-дерево `results/<tid>/`, подмена `acceptance_gates.RESULTS_LOCAL`.
- [ ] 2.2 Тест: правка существующего файла продукта → `changed_existing_files` даёт `touched=True`, `_acceptance_block_product` → `None` (done разрешён).
- [ ] 2.3 Тест: только новый пакет (существующие файлы идентичны) → `touched=False`, блок возвращает `product files untouched`, заглушка ставит `needs_revision` и пишет событие `product_noop`.
- [ ] 2.4 Тест: задача без `product_id` (metadata без product_id, артефакт есть) → гейт возвращает `None`, статус `done` проходит, событий `product_noop`/`no_artifact` нет.
- [ ] 2.5 Тест: пустой результат инструмента (ни `git_url`, ни `results/<tid>/`) → `artifact_present` False → `_update_task_status(..., "done")` не пишет `done`, пишет `needs_revision` с причиной `no artifact`.
- [ ] 2.6 Тест: `PRODUCT_NOOP_GATE=0` и `ARTIFACT_GATE=0` → обе проверки молча пропускают (done проходит).
- [ ] 2.7 Тест: зеркало недоступно (`mirror_files` → `None`) и зеркало без коммитов → fail-open, done проходит, в activity `product_noop_skip`.
- [ ] 3.1 Прогнать `it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests -q` — все зелёные (в т.ч. существующий `test_selffix_gate.py`).
- [ ] 3.2 Ручная проверка на примере: прогнать product-задачу, которая добавляет только новый пакет, — в activity `product_noop`, статус `needs_revision` с причиной `product files untouched`; повторить с правкой существующего файла → `done`.
