# Бриф: интеграция WorksPad MAM SDK (контур ИФТ) + Langflow-флоу в ai-chat-android

Источник: параллельная сессия «прототип ИФТ» (`ses_d9bb7feb8ffe…`). Все материалы лежат на проде в `/root/qwen/base/data/prototypes/ift-workspad/` (копия рабочего каталога прототипа: код стенда, AAR, гайд PDF, разборы). Прототип проверен end-to-end 16.12 на эмуляторе (разбор §13 SDK_ANALYSIS.md).

## Что делаем

1. **Туннель в контур ИФТ через WorksPad MAM SDK** — аутентификация, прокси, статусы, ошибки.
2. **Чат ходит в Langflow-флоу вместо прямого доступа к LLM** — POST `/api/v1/run/{flow_id}`, через туннель при запущенном прокси.
3. (Фаза 3, опционально) **Голосовой ввод** через готовый STT-эндпоинт.

## Ключевые факты реализации (из прототипа, всё проверено боем)

### WorksPad MAM SDK
- AAR: `data/prototypes/ift-workspad/mam-test-app/app/libs/workspad-mam-sdk.aar` (v1.0.7.182), гайд PDF и поставка — рядом в `data/prototypes/ift-workspad/`.
- Зависимости по гайду §2.8: Ktor 2.3.12 (тянет AAR), Dagger 2.52 или Hilt 2.56, Room 2.6.1 runtime, DataStore-preferences 1.1.1, androidx.webkit 1.12.1, commons-io 2.18.0. Полный список — `mam-test-app/app/build.gradle.kts`.
- Инициализация: `WorksPadMamClient.getInstance(applicationContext)`.
- **serverUrl — сервер WorksPad, НЕ наш бэкенд**: `https://wpadpx-ift.vtb.ru` (проверка живости: `GET /auth/api/v1` → 403 = ок).
- Аутентификация: `authenticate(Credentials(login, password, serverUrl, clientId))`; `clientId` = applicationId + `.ios.mamsdk` (конвенция ВТБ, §5 гайда); `checkIsUserAuthorized()`; слушатель `AuthListener.onAuthResult`. Токены SDK хранит сам (DataStore).
- **Brute-force защита сервера: 3 неудачных логина → блок 1 мин. Автоматических повторов аутентификации в UI быть не должно.** `CredentialsSecurityException` → запросить логин/пароль заново.
- Прокси: `startProxy(proxyHost="127.0.0.1", proxyPort=7001)` + `ProxyListener` (onStartProxy/onSuccessProxyStop/onProxyError — sealed, 9 типов, §7 SDK_ANALYSIS); `stopProxy()`, `isProxyRunning()`.
- HTTP через туннель: `getOkHttpClientBuilder()` / `getKtorOkHttpClient()` — **валидны только при запущенном прокси**.
- **MDM-агент WorksPad обязателен** (на устройстве WorksPad MDM 1.2.51, work profile): без него прокси не стартует; `MdmDataProvider.getAppInstallationId()`; при зависании MDM — подсказка «обновите/перезагрузите MDM» (графиня вендора: 1.2.30 висит на сплеше).
- Root-детект: `isRooted` + BusyBox-проверка (образец в прототипе).

### TLS (критично)
- Доверять системному truststore; на устройстве должен быть **Russian Trusted Root CA** (ставится MDM-профилем; PEM есть в прототипе `res/raw/russian_trusted_root_ca.pem`). **accept-any TLS запрещён** (требование безопасности ВТБ, §12.2).
- Тест-бенч `langflow-ui.chcp-if.test.vtb.ru`: ingress отдаёт фейковый K8s-сертификат (SAN=ingress.local) → пин конкретного сертификата (`res/raw/langflow_ui_fake.pem`) + hostname-исключение **только для этого хоста** (паттерн прототипа `LANGFLOW_PIN_HOST`). В проде чинить сертификат на ingress, пин снять.

### Langflow-флоу вместо прямого LLM
- Контракт: `POST {base}/api/v1/run/{flow_id}`, тело `{"input_value": "<текст>", "input_type": "text", "output_type": "text", "stream": false}`.
- **API-ключ Langflow читается только из заголовка `x-api-key`**; SDK перехватывает `Authorization` (свой Bearer), поэтому в прототипе ключ дублируется в query `?x_api_key=` — наследовать этот паттерн.
- Внешний бенч (разработан параллельной платформой, живой): base `https://langflow2.sorokinonline.com`, flow_id `756454a0-d5c6-4473-a675-584c34e44d9f` (LLM через Tyk qwen). Внутренний контур: `https://langflow-ui.chcp-if.test.vtb.ru/api/v1/run/<flow_id>` (через туннель, 200 ✓).
- Маршрутизация запроса: **прокси запущен → через `getOkHttpClientBuilder()` (туннель); иначе напрямую**. В лог/UI обязательно видно, каким путём пошёл запрос (без тихой деградации).
- URL флоу и ключ — поля настроек приложения (в прототипе `langflow_url`/`langflow_key`, SharedPreferences; пароль не персистим). **Ключи в репозиторий не коммитить.**
- Ошибка флоу (не 2xx/таймаут) — явная ошибка в чате. Тихого фолбэка на прямой LLM нет (прямой доступ убирается как основной путь).

### STT (фаза 3, опционально — эндпоинт уже жив)
- `POST https://langflow2.sorokinonline.com/stt/v1/audio/transcriptions`, multipart: `file`, `model=small`, `language=ru`, `response_format=json`; Bearer-ключ выдаётся оператором (в репо не светить); клиентские поля качества `beam_size=5`, `vad_filter=true`; при 503 — ретрай с backoff (у сервиса 503 вместо 429). `GET /stt/healthz`.
- Реализация на стороне платформы: faster-whisper small int8, 2 воркера (репо деплоя 8eea6a6). GigaAM заблокирован юридически (gated веса).

## Приёмка

1. Экран настроек: serverUrl (предзаполнен `https://wpadpx-ift.vtb.ru`), clientId, login, password (не сохраняется), langflow_url, langflow_key; сохранение кроме пароля.
2. Кнопки auth-статуса и прокси (старт/стоп/статус) с callbacks SDK; ошибки ProxyError типизированы в UI, не проглатываются.
3. Отправка сообщения чата → запрос в флоу по контракту выше; ответ появляется в чате; в логе виден путь (туннель/напрямую).
4. Прямой вызов LLM из кода чата отсутствует (grep-тест: эндпоинт провайдера LLM не используется в chat-пути).
5. Таймауты как в прототипе (connect 60s / read 120s); при недоступности флоу — понятная ошибка, состояние чата не сломано.
6. Сборка debug APK, установка на устройство с MDM — сценарий: auth → start proxy → вопрос → ответ из флоу.

## Артефакты-источники (путь на проде: `/root/qwen/base/data/prototypes/ift-workspad/`)
- `data/prototypes/ift-workspad/SDK_ANALYSIS.md` — полный разбор SDK (§1–13), чек-лист интеграции §10, рабочий сценарий §13.
- `data/prototypes/ift-workspad/mam-test-app/` — эталонный код (MainActivity.kt: auth, proxy, langflow-клиент, TLS-пин; build.gradle.kts: зависимости).
- `data/prototypes/ift-workspad/SPEECH_TZ_LANGFLOW.md`, `tz_langflow_chat.log` — ТЗ STT и ответы платформы.
- Гайд вендора: `WorksPad_MAM_SDK_Android_Руководство_для_разработчиков_версия_1.pdf`.
