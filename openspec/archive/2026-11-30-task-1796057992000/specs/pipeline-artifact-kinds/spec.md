# pipeline-artifact-kinds — дельта

## ADDED Requirements

### Requirement: Детерминированное определение artifact_kind

Конвейер ДОЛЖЕН детерминированно (без LLM) определять `artifact_kind`:
`"web-service"` (по умолчанию) или `"binary"` с подтипом `android-apk` | `cli` |
`container-only`. Явный флаг формы (`metadata["artifact_kind"]`, приходит как
`context.artifact_kind`) ДОЛЖЕН иметь приоритет над ключевыми словами описания.
Решение ДОЛЖНО сохраняться в metadata задачи и фиксироваться событием
`artifact_kind_resolved` в activity (detail: kind, subtype, source = flag|keywords|default).
#### Scenario: Явный флаг из формы
- **WHEN** задача создана с `context.artifact_kind="binary"`, `artifact_subtype="android-apk"`
- **THEN** metadata содержит `artifact_kind="binary"`, `artifact_subtype="android-apk"`, `artifact_kind_source="flag"`
- **AND** в activity записано `artifact_kind_resolved` с detail `{"kind":"binary","subtype":"android-apk","source":"flag"}`
#### Scenario: Ключевые слова описания
- **WHEN** флаг не задан и описание содержит «нужен apk для андроида»
- **THEN** разрешены `artifact_kind="binary"`, `artifact_subtype="android-apk"`, `source="keywords"`, и это записано в activity
#### Scenario: Значение по умолчанию
- **WHEN** флаг не задан и ключевые слова бинарного артефакта в описании отсутствуют
- **THEN** `artifact_kind="web-service"`, в activity — `artifact_kind_resolved` с `source="default"`

### Requirement: Выбор набора гейтов по artifact_kind

При `artifact_kind != "web-service"` конвейер НЕ ДОЛЖЕН вызывать
`deploy_web_application`, HTTP-`smoke_run`, `visual_review`/screenshot по URL и
client-acceptance по URL; вместо них ДОЛЖЕН вызываться `validate_binary_artifact`.
При `artifact_kind == "web-service"` поведение ДОЛЖНО остаться прежним (регресс запрещён).
#### Scenario: Веб-путь без изменений
- **WHEN** задача имеет `artifact_kind="web-service"`
- **THEN** выполняются существующие гейты qa_gate → security_gate → deploy → screenshot/visual_review → client_acceptance в прежнем порядке
#### Scenario: Бинарный путь не трогает веб-гейты
- **WHEN** `artifact_kind="binary"`, подтип `android-apk`, сборка дала git-дерево
- **THEN** `deploy_web_application`, HTTP `smoke_run` и `visual_review` не вызваны (в activity — `web_gates_skipped: artifact_kind=binary`)
- **AND** вызван `validate_binary_artifact` с `subtype="android-apk"`
#### Scenario: FAIL бинарного гейта ведёт к доработке
- **WHEN** `validate_binary_artifact` вернул `passed=false`
- **THEN** статус задачи — `needs_revision` с отчётом гейта в detail

### Requirement: Запрет нового тихого fail-open

Недоступность бинарного анализатора ДОЛЖНА фиксироваться в activity как
`SKIPPED fail-open: <причина>` (по образцу qa_gate/security_gate) и НЕ ДОЛЖНА
записываться как PASS.
#### Scenario: QA-сервер недоступен
- **WHEN** qa-engineer не зарегистрирован в реестре на момент бинарного гейта
- **THEN** в activity записано `binary_gate` с detail `SKIPPED fail-open: QA Engineer not registered`
- **AND** задача не помечена успешно прошедшей гейт
