# UI-дизайн: блок «Артефакт» в диалоге истории задачи
Только новый блок в Task History Dialog (`TaskManagement.jsx`), остальной диалог
не меняется. MUI 5, типографика темы по умолчанию (system font stack:
`-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`).

## Макет сверху вниз
1. `<Typography variant="subtitle1" sx={{ mt: 3 }}>Артефакт</Typography>` — отступ
   как у заголовка «Team Activity».
2. `<Paper variant="outlined" sx={{ p: 2, borderRadius: 1, bgcolor: "#fafafa",
   borderColor: "#e0e0e0" }}>`:
   - `<Button variant="contained" color="primary" href={artifact.url} download
     startIcon={<DownloadIcon/>}>Download app-release.apk</Button>` — фон `#1976d2`,
     текст `#ffffff`, radius 4px;
   - справа размер `17,5 МБ (18 374 653 Б)` — `variant="body2"`, цвет `#616161`.
3. Под кнопкой (`mt: 1.5`): подпись `SHA-256` (`variant="caption"`, `#616161`) + значение моноширинно (`ui-monospace, SFMono-Regular, Menlo, Consolas`, 12px, `wordBreak: "break-all"`, `#212121`) + иконка `ContentCopy` (`#1976d2`, tooltip «Скопировать» → «Скопировано» на 1.5 с).
4. `<Chip size="small" variant="outlined" label="binary" />` — бордер `#9e9e9e`, текст `#424242`.

## Состояния
- Пустое: `artifact` нет в ответе `/api/tasks/{id}/history` — блок не рендерится, ниже как раньше `Render`/activity. Загрузка: общий спиннер диалога истории.
- Ошибка (404 — артефакты удалены): под кнопкой `variant="caption" color="error"` (`#d32f2f`) «Файл недоступен: артефакты задачи удалены».
- Activity: `artifact_published` в списке успешных событий (бордер слева `#2e7d32`).

Изображения: не требуются — только иконки `@mui/icons-material` (Download, ContentCopy) и CSS; генерация и файлы заказчика не используются.
