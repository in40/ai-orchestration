# UI-дизайн: селектор типа артефакта в форме создания задачи

Изменение только в `it-lead-mcp-server/web-ui/frontend/src/components/enhanced/AddTaskForm.jsx`
(MUI, тёмная тема приложения).

## Блоки сверху вниз (внутри существующей формы)

1. Task Title, Description, Priority — без изменений.
2. **Новый блок «Тип артефакта»** — сразу под рядом Priority: `FormControl fullWidth`
   + `InputLabel` + `Select` (тот же стиль, что у селектора Priority):
   `web-service` — «Веб-сервис (default)»; `binary` — «Бинарный артефакт (APK / CLI / образ)».
3. **Условный блок «Подтип»** (виден только при `binary`): `Select` — `android-apk`
   («Android APK»), `cli` («CLI-бинарник»), `container-only` («Только образ контейнера»);
   `FormHelperText`: «Веб-гейты (deploy, HTTP smoke, visual review) будут пропущены;
   вместо них — проверка файла».
4. Остальные секции (теги, deploy checkbox, acceptance criteria) — без изменений.

## Палитра (тёмная тема web-ui)

Фон карточки `#242424`, фон страницы `#1a1a1a`, акцент `#646cff` (hover `#535bf2`),
текст `#ffffff`, вторичный `rgba(255,255,255,0.6)`, граница поля
`rgba(255,255,255,0.23)`, фокус `#646cff`, ошибка `#d32f2f`.

## Типографика

System font stack приложения: `-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto,
sans-serif`; label 0.875rem, helper 0.75rem.

## Состояния

- Empty/loading: селектор инициализирован значением `web-service` (дефолт — регресса нет).
- Ошибка: `binary` без подтипа → красный FormHelperText `#d32f2f` «Укажите подтип
  артефакта», submit заблокирован.
- После отправки: в activity-ленте задачи видно событие `artifact_kind_resolved`
  (текстовая строка, новый компонент не нужен).

Изображения: не требуются (стандартные MUI-контролы; генерация и файлы заказчика не нужны).
