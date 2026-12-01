# Design

## Контракт гейтов

Обе проверки — чистые функции в новом модуле
`it-lead-mcp-server/it_lead_mcp_server/utils/acceptance_gates.py` (`os`,
`subprocess`, `tempfile`, `shutil` + `git`; без БД и сети). Тесты бьют по ним
напрямую, как `tests/test_selffix_gate.py` бьёт по `self_fix._verify_strict` и
подменяет модульный глобал `RESULTS_LOCAL`.

```python
RESULTS_LOCAL = "/tmp/mcp-vibe-coding-git/repo"   # как task_lifecycle.py:19
SKIP_TOP = {".git", "openspec"}                   # зеркало-владелец, см. 2142
def enabled(flag, env=None) -> bool               # os.environ.get(flag, "1") != "0"
def tree_files(root) -> set[str]                  # relpaths рекурсивно
def mirror_files(mirror_url, timeout=180) -> set[str] | None
    # git clone --no-checkout --depth 1 + git ls-tree -r --name-only HEAD
    # None = клон недоступен; пустой set = зеркало без коммитов
def changed_existing_files(mirror_url, results_dir) -> tuple[bool, list[str], str]
    # побайтово: существовавший файл изменён ИЛИ отсутствует в results (удаление)
def artifact_present(task_id, git_url=None, root=None) -> bool
    # bool(git_url) or tree_files(join(root or RESULTS_LOCAL, "results", task_id))
```

Ключевое: `_build_via_opencode(..., base_tree=mirror)` (1856) кладёт в
`results/<task>/` **всё** дерево продукта, поэтому «затронут» = отличается по
содержимому, а не просто присутствует по пути: иначе пересечение путей тривиально
непусто и гейт ничего не ловит.

## Точки врезки в task_assignment.py

1. **Гейт продукта — явно, до синка зеркала.** Метод
   `_acceptance_block_product(self, task_id, metadata, git_url) -> Optional[str]`:
   флаг `PRODUCT_NOOP_GATE`; `pid = self._pid_from(metadata or {})` (2079) — нет
   `pid` ⇒ `None`; `mirror = self._product_mirror(metadata)` (1546) — `None`,
   пустое зеркало или `mirror_files(...) is None` ⇒ `None` + событие
   `product_noop_skip` (fail-open, конвенция коммита `2d6213b`); иначе
   `changed_existing_files(mirror, join(RESULTS_LOCAL, "results", task_id))`, при
   `touched is False` — вернуть причину. Вызов в `_execute_multifile_plan` в
   **обоих** местах перед `self._sync_product_mirror(task_id, metadata)` (2027 и
   2040):
   ```python
   blocked = self._acceptance_block_product(task_id, metadata, git_url)
   if blocked:
       self._log_activity(task_id, "product_noop", agent="it-lead", detail=...)
       self._update_task_status(task_id, "needs_revision", "product files untouched")
       return
   ```
   Порядок критичен: `_sync_product_mirror` пушит новое дерево в зеркало.
2. **Гейт артефакта — в единой точке.** В `_update_task_status` (3232), после
   guard'а `cancelled`: если `status == "done"` и не `force` и
   `enabled("ARTIFACT_GATE")` и не `artifact_present(task_id,
   (task.get("metadata") or {}).get("git_url"))` ⇒ переписать на `needs_revision` /
   `no artifact`, залогировать `no_artifact`, вернуть `False`. Один choke point
   закрывает все переходы; операторские (`force=True`, напр. 4569) не блокирует.
3. **Легаси-обходные пути.** Прямые `UPDATE task_registry SET status='done'`
   (3751–3764 и 3909–3925 — путь workflow-поллера, он и закрыл task-1796049405138
   за 0 секунд после пустого `generate_test_suite`) заменяются на
   `self._update_task_status(task_id, "done", <тот же reason>)`: метод сам дописывает
   `status_history` (3260–3272) и зовёт `update_task_status_only`.

## Флаги окружения

`.env` (источник — `start_it_lead_server.sh:24-27`), по умолчанию включены,
отключение `=0`, стиль `OPENCODE_BUILD` (1836):

```
PRODUCT_NOOP_GATE=1   # product-задача не может стать done, не тронув файл продукта
ARTIFACT_GATE=1       # done невозможен без git_url/results-дерева
```

Читаются в момент вызова, а не на импорте — иначе тесты не переключить.

## Тестируемость и деплой

`tests/test_acceptance_gates.py`, офлайн: зеркало — `git init` + commit в
`tempfile.mkdtemp()`, results-дерево — как `_tree()` в `test_selffix_gate.py`,
`acceptance_gates.RESULTS_LOCAL` подменён на tmp; клей класса — unbound-вызов на
заглушке (`TaskAssignmentManager._acceptance_block_product(stub, ...)`), конструктор
не инстанцируется (поднимает БД в `__init__`, 31+). Только Python + stdlib, новых
зависимостей нет, `requirements.txt` не меняется — годится python-only образ;
`web-ui`/`team-management-ui` не трогаем; внешний бинарь один — `git`, конвейер уже
использует его в `_sync_product_mirror`.
