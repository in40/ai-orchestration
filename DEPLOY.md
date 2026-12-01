# Deployment

## Android-тулчейн (gradle + Android SDK)

Сборка настоящих Android-приложений конвейером опирается на закреплённый
(pinned) тулчейн под `$MCP_TOOLCHAIN_DIR`. Установка — явным скриптом,
который на хосте запускает оператор; рантайм конвейера ничего не скачивает.

### Что нужно в окружении

Перед установкой и сборкой экспортируются переменные (см. `.env.example`):

| Переменная          | Назначение                                                        |
| ------------------- | ----------------------------------------------------------------- |
| `MCP_TOOLCHAIN_DIR` | корень тулчейна; все компоненты кладутся под него                  |
| `ANDROID_HOME`      | Android SDK; фолбэк — `$MCP_TOOLCHAIN_DIR/android-sdk`             |
| `GRADLE_USER_HOME`  | каталог кэшей gradle; фолбэк — `$MCP_TOOLCHAIN_DIR/gradle-home`    |

### Установка одной командой

```bash
export MCP_TOOLCHAIN_DIR=/var/lib/mcp-buildtoolchain
it-lead-mcp-server/deploy/install_build_toolchain.sh
```

или напрямую (из каталога `it-lead-mcp-server/`):

```bash
cd it-lead-mcp-server
MCP_TOOLCHAIN_DIR=/var/lib/mcp-buildtoolchain python3 -m build_environment.installer
```

Скрипт/модуль читают рецепт `build_environment/build-environment.json`
(версия и sha256 gradle закреплены в нём; путь к дистрибутиву —
`https://services.gradle.org/distributions/gradle-<version>-bin.zip`)
и скачивают только через urllib, без apt и systemctl.

### Что куда кладётся

```
$MCP_TOOLCHAIN_DIR/
├── gradle/<version>/        # распакованный дистрибутив gradle (bin/gradle)
│   └── .gradle-installed.json   # маркер установки (идемпотентность)
├── android-sdk/             # SDK: cmdline-tools, build-tools/*/aapt2+apksigner,
│                            # platforms/android-34, platform-tools —
│                            # пред-устанавливается оператором (лицензии приняты)
└── gradle-home/             # GRADLE_USER_HOME: кэши gradle, создаётся установщиком (и при сборке)
```

### Идемпотентность и переустановка

- Повторный запуск установщика — no-op: наличие
  `gradle/<version>/.gradle-installed.json` пропускает скачивание.
- Принудительная переустановка того же компонента:
  `BUILD_TOOLCHAIN_FORCE=1 deploy/install_build_toolchain.sh`
  (или `python -m build_environment.installer --force`).
- Смена версии в рецепте даёт новый каталог `gradle/<новая-версия>/` —
  старый не трогается.

### Проверка после установки

```bash
"$MCP_TOOLCHAIN_DIR"/gradle/*/bin/gradle --version        # версия Gradle 8.x
"$MCP_TOOLCHAIN_DIR"/android-sdk/build-tools/*/aapt2 version
# тесты пакета (без сети):
cd it-lead-mcp-server && python3 -m pytest tests -q
```

Сборка реального проекта: `build_environment.run_android_build_task(project_dir)`
(или `build_android_apk`) запускает `gradle assembleDebug` и возвращает путь к
APK из `app/build/outputs/apk/*/*.apk`; артефакт проходит `validate_apk`
(zip-целостность + `aapt2 dump badging`, подпись — `apksigner verify`, если есть).
