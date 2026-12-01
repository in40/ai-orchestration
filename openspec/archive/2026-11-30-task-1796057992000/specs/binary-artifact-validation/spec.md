# binary-artifact-validation — дельта

## ADDED Requirements

### Requirement: QA-инструмент validate_binary_artifact

QA-сервер (`qa-engineer-mcp-server`) ДОЛЖЕН предоставлять инструмент
`validate_binary_artifact(task_id, git_url, subtype)`, проверяющий: (а) файл
артефакта присутствует в дереве результата; (б) формат соответствует магическому
заголовку — APK: `PK\x03\x04` и `AndroidManifest.xml` в zip; CLI: `\x7fELF`.
Результат — `passed: true|false` плюс структурированный отчёт (checks[], report{}),
который IT-Lead ДОЛЖЕН писать в activity событием `binary_gate`.
#### Scenario: Корректный APK
- **WHEN** в дереве задачи лежит APK с валидным zip-заголовком и AndroidManifest.xml
- **THEN** инструмент возвращает `passed=true`, в `report` — package, min_sdk, target_sdk, signed
#### Scenario: Битый магический заголовок
- **WHEN** файл с расширением .apk не начинается с `PK\x03\x04`
- **THEN** `passed=false` с ошибкой `bad magic header` в `errors`
#### Scenario: Файл артефакта отсутствует
- **WHEN** в дереве результата нет файла ожидаемого типа
- **THEN** `passed=false` с ошибкой `artifact file not found`

### Requirement: APK-анализ через AAPT2_BIN из .env

Для подтипа android-apk инструмент ДОЛЖЕН читать package/minSdk/targetSdk и признак
подписи вызовом анализатора, путь к которому берётся из переменной окружения
`AAPT2_BIN` (задаётся в `.env`). При незаданном или неисполняемом `AAPT2_BIN`
инструмент ДОЛЖЕН падать громко с текстом ошибки, содержащим `set AAPT2_BIN in .env`,
без молчаливого пропуска проверки.
#### Scenario: Успешный разбор замоканным aapt2
- **WHEN** `AAPT2_BIN` указывает на исполняемый анализатор, вернувший badging с `package=`, `sdkVersion=`, `targetSdkVersion=`
- **THEN** `report.package/min_sdk/target_sdk` заполнены значениями из вывода анализатора
#### Scenario: AAPT2_BIN не задан
- **WHEN** переменная `AAPT2_BIN` отсутствует в окружении
- **THEN** вызов завершается ошибкой `AAPT2_BIN is not set or not executable - set AAPT2_BIN in .env`
- **AND** IT-Lead фиксирует в activity `binary_gate` с detail `SKIPPED fail-open: <эта ошибка>`, не PASS
