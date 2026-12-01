## ADDED Requirements

### Requirement: Корень каталога артефактов берётся из .env
Корень публичных артефактов SHALL браться из `ARTIFACTS_DIR` (дефолт
`/var/www/artifacts`) и НЕ SHALL быть зашит в код. web-ui backend SHALL монтировать
его как `StaticFiles` по `/artifacts` по образцу `/shots`, каталог SHALL
создаваться на старте сервиса.

#### Scenario: Путь переопределён через .env
- **WHEN** в `.env` задан `ARTIFACTS_DIR=/srv/artifacts` и сервис перезапущен
- **THEN** файл из `/srv/artifacts/<task_id>/app-release.apk` отдаётся по
  `GET /artifacts/<task_id>/app-release.apk` со статусом 200, `/var/www/artifacts`
  не используется
- **AND** при старте на пустом хосте несуществующий каталог создан и монтирование
  не прервало запуск

### Requirement: Публикация binary-артефакта из results-дерева
Для `metadata.artifact_kind = "binary"` конвейер SHALL после успешного QA-гейта
взять собранный файл из results-дерева `<RESULTS_LOCAL>/results/<task_id>/` (apk,
aab, ipa, exe, bin, jar, whl, deb, rpm, iso, img, zip), скопировать в
`<ARTIFACTS_DIR>/<task_id>/<имя>` и записать в metadata блок `artifact` с полями
`name`, `url` (= `/artifacts/<task_id>/<имя>`), `sha256`, `size` (байты).

#### Scenario: Фикстура публикуется, метаданные сходятся
- **WHEN** в results-дереве задачи лежит фикстура `app-release.apk` известного
  содержания и длины
- **THEN** файл существует по `<ARTIFACTS_DIR>/<task_id>/app-release.apk` и
  `GET artifact["url"]` отдаёт те же байты
- **AND** `artifact["url"] == "/artifacts/<task_id>/app-release.apk"`,
  `artifact["sha256"] == hashlib.sha256(<байты фикстуры>).hexdigest()`,
  `artifact["size"]` равен длине этих байтов

#### Scenario: Бинарного файла в дереве нет
- **WHEN** для `artifact_kind=binary` в results-дереве нет файла с расширением из
  списка
- **THEN** задача НЕ помечена `done`, ей проставлен `needs_revision` с причиной
  «binary artifact not found in the results tree», в activity — `artifact_publish_failed`

### Requirement: Для binary deploy-стадии не вызываются
Для `metadata.artifact_kind = "binary"` конвейер SHALL пропустить
`_deploy_multifile`, `_deployment_healthy`, `_capture_screenshot`, `_visual_gate` и
`_run_client_acceptance` — ни при каких флагах (`deploy_after_implementation`,
`requires_client`, `devops` в `workflow_sequence`).

#### Scenario: Ни одного вызова deploy-стадии
- **WHEN** задача с `artifact_kind=binary` и `deploy_after_implementation: true`
  проходит конвейер с записывающими заглушками на `_deploy_multifile`,
  `_deployment_healthy` и `_visual_gate`
- **THEN** все три заглушки не вызваны ни разу, и в activity нет событий `deploy`,
  `deploy_done`, `deploy_health`, `screenshot`, `visual_gate`

### Requirement: Событие artifact_published вместо deploy_done
При успешной публикации binary-артефакта конвейер SHALL записать в activity
`artifact_published` (агент `it-lead`, detail: имя файла, размер, префикс хеша) и
НЕ SHALL писать `deploy_done`.

#### Scenario: Activity отражает публикацию
- **WHEN** binary-артефакт опубликован
- **THEN** в activity есть `artifact_published` с detail вида
  `app-release.apk · 18374653 B · sha256 <16 hex>…`
- **AND** события `deploy_done` нет, статус задачи — `done`

### Requirement: Удаление задачи чистит её артефакты
Удаление задачи SHALL удалять каталог `<ARTIFACTS_DIR>/<task_id>` — как вложения
`data/task-files/<task_id>` — и SHALL отклонять `task_id` с `..`, `/`, `\`, `\x00`.

#### Scenario: Очистка при удалении
- **WHEN** задача с опубликованным артефактом удалена через
  `POST /api/tasks/{task_id}/delete` с `confirm == task_id`
- **THEN** `<ARTIFACTS_DIR>/<task_id>` отсутствует и
  `GET /artifacts/<task_id>/app-release.apk` отдаёт 404
- **AND** при `task_id` с `..` backend отвечает 400 и ничего не удаляет

### Requirement: Блок «Артефакт» в диалоге задачи
`get_task_history` SHALL возвращать блок `artifact` из metadata, web-ui backend
SHALL пробрасывать его в `formatted_history`, диалог истории задачи SHALL показывать
блок «Артефакт» со ссылкой на скачивание, `sha256` и размером, а
`artifact_published` SHALL подсвечиваться в activity как успешное.

#### Scenario: Запросчик скачивает APK одним тапом
- **WHEN** открыт диалог истории задачи, у которой в metadata есть `artifact`
- **THEN** показан блок «Артефакт» с кнопкой скачивания на `artifact.url`,
  `SHA-256` с полными 64 символами и размером в человекочитаемом виде, а
  `artifact_published` в activity окрашено как успешное
- **AND** у веб-задачи без `artifact` блок не отрендерен, `Render` (скриншоты) — как раньше
