# it-lead-mcp-server: build-environment recipe + toolchain install

## Overview

«Команда сама подтянет всё необходимое» — как проверяемый факт, а не обещание.

Задача/продукт объявляет требование к окружению сборки декларацией
(`build-environment.json`) плюс скрипт установки (`deploy/install_build_toolchain.sh`).
Установка идемпотентна и кэшируется: корень тулчейна и версии берутся из `.env`
(`BUILD_TOOLCHAIN_DIR`, **не** `/tmp` — tmpfiles уже съедал клон тулчейна в `/tmp`),
лицензии принимаются только явно, повторный запуск — no-op.

Если требование невыполнимо на хосте (нет места/прав/железа, нужен эмулятор) —
задача честно уходит в `needs_revision` с причиной (`NeedsRevisionError`),
а не деградирует молча. Эмулятор (KVM) в гейтах выключен явной константой
`EMULATOR_ENABLED = False` (хосты: минимум 2 ядра, `/dev/kvm` не гарантирован).

Модули пакета `build_environment`: `recipe` (разбор декларации), `host`
(проверки хоста), `installer` (идемпотентная установка + marker), `artifact`
(sha256 + `validate_binary_artifact`), `android_project` (детерминированная
сборка подписанного fake-APK из фикстуры без SDK), `task_runner`
(сквозная задача `run_build_task`).

## Quickstart

```bash
cd it-lead-mcp-server
cp .env.example .env            # проверь BUILD_TOOLCHAIN_DIR (не /tmp!) и ACCEPT_ANDROID_LICENSES
bash deploy/install_build_toolchain.sh   # идемпотентно; повторный запуск = no-op
python -m pytest it-lead-mcp-server/tests -q
```

Подробности — в [DEPLOY.md](DEPLOY.md).

## Toolchain

- Декларация: `build-environment.json` (name, components, toolchain_dir,
  licenses_accepted, emulator_enabled).
- Скрипт: `deploy/install_build_toolchain.sh` — читает `.env`, отказывается
  ставить тулчейн под `/tmp`, требует `ACCEPT_ANDROID_LICENSES=true`,
  пишет marker `.build-environment-installed.json` в корне тулчейна.
- Python-механизм: `build_environment.install_recipe()` — та же идемпотентная
  контракт-логика (marker + кэш), скачивание — через `sdkmanager` на
  провижненном хосте; в тестах мокается.
- Сквозная фикстура: `fixtures/android_hello_world` (минимальный Android-проект,
  без бизнес-логики). Задача «собери APK этого примера» (`run_build_task`)
  возвращает `artifact_url` + `sha256`, `validate_binary_artifact` = PASS,
  `deploy_web_application` в activity отсутствует (и запрещён в `ActivityLog`).

## Tests

```bash
python -m pytest it-lead-mcp-server/tests -q
```

Покрыто: разбор/валидация recipe; идемпотентность установки (без реального
скачивания SDK — мок subprocess); отказ при невыполнимом требовании
(нет места / нет прав / неизвестный компонент / запрошен эмулятор) с внятной
причиной `needs_revision`; сквозной прогон фикстуры (подписанный APK, sha256
совпадает, validate PASS, deploy_web_application не вызывался); отрицательный
кейс с отсутствующим тулчейном.

## Visual assets

Изображения не генерировались: проект — headless-инструментарий (Python-пакет,
shell-скрипт, JSON-декларация, тесты), без UI и без запросов на иконки/логотипы.
