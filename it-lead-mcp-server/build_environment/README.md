# build_environment

Pinned Android build toolchain for the it-lead MCP pipeline. Stdlib only —
no third-party runtime dependencies. All paths derive from the recipe and
the environment; nothing is hardcoded to a host.

## Modules

| Module                  | Purpose |
| ----------------------- | ------- |
| `recipe.py`             | Parses/validates `build-environment.json` (gradle version + sha256 required), resolves `toolchain_dir` from `MCP_TOOLCHAIN_DIR` or the JSON, expands `${VAR}` env placeholders. Exports: `RecipeError`, `Component`, `Recipe`, `load_recipe`, `DEFAULT_RECIPE_FILENAME`. |
| `installer.py`          | Operator-run installer (`python -m build_environment.installer`): downloads the pinned gradle `-bin.zip` via urllib, verifies sha256 **before** unpacking, installs to `<toolchain_dir>/gradle/<version>/`, idempotent via the `.gradle-installed.json` marker. No apt/systemctl. Exports: `InstallerError`, `GRADLE_MARKER`, `sha256_file`, `verify_sha256`, `download_file`, `install_gradle`, `install_build_environment`, `main`. |
| `android_project.py`    | Real build: runs `<toolchain>/gradle/<v>/bin/gradle assembleDebug` with `ANDROID_HOME` (env, fallback `<toolchain>/android-sdk`) and `GRADLE_USER_HOME=<toolchain>/gradle-home` (created), then finds the APK via `app/build/outputs/apk/*/*.apk`. `build_hello_apk`/`create_fake_apk` stay fake for tests (no network/SDK). Exports: `AndroidBuildError`, `create_fake_apk`, `build_hello_apk`, `gradle_executable`, `android_home`, `find_apk`, `build_android_apk`. |
| `artifact.py`           | APK validation: zip integrity (`zipfile.testzip`) + mandatory `aapt2 dump badging` (aapt2 from `<sdk>/build-tools/*/aapt2`; missing tool or unreadable badging = explicit failure, never silent PASS) + `apksigner verify` when present. Exports: `ApkValidationError`, `find_build_tool`, `verify_apk_signature`, `validate_apk`. |
| `task_runner.py`        | Pipeline entry point: builds a real or fake APK, validates it, returns a structured dict without touching the network. Exports: `TaskRunnerError`, `run_android_build_task`. |

## Environment variables

See `.env.example` (repo root and `it-lead-mcp-server/`):

- `MCP_TOOLCHAIN_DIR` — toolchain root; recipe `toolchain_dir` resolves from it.
- `ANDROID_HOME` — SDK dir used by gradle and the validator (fallback `<toolchain>/android-sdk`).
- `GRADLE_USER_HOME` — gradle cache dir (fallback `<toolchain>/gradle-home`, created by the installer or on first build).

## Install / run

```bash
cd it-lead-mcp-server
MCP_TOOLCHAIN_DIR=/var/lib/mcp-buildtoolchain python3 -m build_environment.installer
# idempotent: rerun is a no-op; --force reinstalls
```

Layout and host deployment: see `../DEPLOY.md` («Android-тулчейн»).

## Tests

```bash
python3 -m pytest it-lead-mcp-server/tests -q
```

Tests run fully offline: installer downloads are monkeypatched with locally
generated zips, the gradle build is mocked, and APK fixtures are synthetic
(`create_fake_apk`-style zips). The fake `build_hello_apk` exists precisely so
unit tests never require the real SDK or network.

## Visual assets

No images were generated for this package: it is a headless Python toolchain
library (installer/validator/task runner) with no UI, icons, or logos — CSS/SVG
and imagery are not applicable here.

## References

- Gradle distribution checksums (source of the pinned gradle 8.7 sha256
  `544c35d6bd849ae8a5ed0bcea39ba677dc40f49df7d1835561582da2009b961d`):
  https://gradle.org/release-checksums/ and
  https://services.gradle.org/distributions/gradle-8.7-bin.zip.sha256
