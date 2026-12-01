# Task acceptance gates

## Why

Конвейер умеет выставлять `done` задаче, которая ничего не изменила в продукте.
Проверено на `task-1796049405138`: `product_id` был указан, события
`product_source` (task_assignment.py:1852) в activity не появилось, а в
`results/<task>/` лёг **новый пакет** вместо правок существующих файлов продукта.
Задача закрылась за 0 секунд: роутинг выбрал `generate_test_suite`
(task_routing_rules.py:153, task_routing_engine.py:264), который ничего не
собирает и вернул пустой результат, а `done` записали прямые SQL-апдейты
workflow-поллера (task_assignment.py:3751, 3910), минуя гейты.

Дырявых места два:

1. Ни один гейт не сверяет дифф артефакта с **зеркалом продукта до задачи**.
2. `done` возможен без артефакта: ни `git_url`, ни дерева `results/<task>/`.

## What changes

- Новый модуль `it-lead-mcp-server/it_lead_mcp_server/utils/acceptance_gates.py`:
  чистые (без БД и сети) функции сравнения артефакта с зеркалом продукта.
- **Гейт 1 (product noop).** Для задачи с `product_id` перед переходом в `done`
  проверяется, что дифф артефакта затрагивает хотя бы один файл, существовавший
  в зеркале продукта до задачи (изменение содержимого или удаление). Если нет —
  `needs_revision` с причиной `product files untouched` и событие `product_noop`
  в activity (не тихий отказ: в `detail` — сколько файлов было в зеркале и что
  реально изменилось). Проверка идёт **до** `_sync_product_mirror`, иначе зеркало
  уже содержит новое дерево и сравнение тривиально проходит.
- **Гейт 2 (no artifact).** Нет `git_url` в metadata и нет непустого
  `results/<task>/` → `needs_revision` с причиной `no artifact` и событие
  `no_artifact`. Проверка стоит в единой точке `_update_task_status(..., "done")`,
  поэтому закрывает и легаси-переходы.
- Прямые SQL-записи `status='done'` в workflow-поллере (3751, 3910) переводятся на
  `_update_task_status`, обходных путей не остаётся.
- Оба гейта включены по умолчанию, отключаются флагами в `.env`:
  `PRODUCT_NOOP_GATE=0`, `ARTIFACT_GATE=0` (стиль `OPENCODE_BUILD`).
- Поведение задач **без** `product_id` не меняется: гейт 1 к ним не применяется.

## Impact

- `it-lead-mcp-server/it_lead_mcp_server/utils/acceptance_gates.py` — новый модуль;
  `task_assignment.py` — гейты в `_execute_multifile_plan` (перед
  `_sync_product_mirror`, 2027 и 2040), в `_update_task_status` (3232), перевод
  прямых `done`-записей 3751/3910.
- `.env.example` и `it-lead-mcp-server/start_it_lead_server.sh` — две переменные;
  `it-lead-mcp-server/tests/test_acceptance_gates.py` — тесты на оба гейта.
- UI не меняется: web-ui рендерит `ev.event` как Chip как есть (TaskManagement.jsx:991).
- Побочный эффект: product-задачи с нулевым диффом паркуются в `needs_revision`
  и попадают под авто-рекавери-свипер (task_assignment.py:222).
