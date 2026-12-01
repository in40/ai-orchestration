# DEPLOY: build toolchain, emulator flag, end-to-end fixture

# Build toolchain

The build environment is declared in the repo, not installed by hand:

- `build-environment.json` — recipe: `name`, `components`
  (`android-sdk`, `platform-34`, `build-tools`, `platform-tools`),
  `toolchain_dir`, `licenses_accepted`, `emulator_enabled`.
- `.env` (see `.env.example`) — host configuration:
  - `BUILD_TOOLCHAIN_DIR` — toolchain root. **Must not be under `/tmp`**:
    tmpfiles cleanup has already eaten a toolchain clone there. Use a
    persistent path, e.g. `/var/lib/mcp-buildtoolchain`.
  - `ANDROID_PLATFORM` / `ANDROID_BUILD_TOOLS` / `ANDROID_PLATFORM_TOOLS` —
    cached component versions.
  - `ACCEPT_ANDROID_LICENSES` — licenses are accepted **explicitly here and
    in the recipe only**; the installer refuses to run without it.
- `deploy/install_build_toolchain.sh` — the installer. Functions: `load_env`
  (reads `.env`), `check_host` (rejects `/tmp` roots, checks cores/free
    space/write access, refuses `EMULATOR_ENABLED != false`), `accept_licenses`
  (explicit), `install_android_sdk` (cached layout under
  `BUILD_TOOLCHAIN_DIR/android-sdk`, `sdkmanager` when present), `write_marker`
  (`.build-environment-installed.json`).
- Idempotency: the marker records name+components+toolchain_dir; a repeat run
  prints "nothing to do (no-op)" and exits. The Python mirror is
  `build_environment.install_recipe()` (same marker contract).

# Emulator disabled

The emulator (KVM) is **not** used in gates. This is an explicit flag, not
tribal knowledge:

- `build_environment/constants.py`: `EMULATOR_ENABLED = False` with a comment
  — build hosts have a two-core minimum (`REQUIRED_HOST_CORES = 2`) and no
  guaranteed `/dev/kvm`.
- `.env`: `EMULATOR_ENABLED=false`; the install script dies if it is anything
  else.
- A recipe with `emulator_enabled: true` goes to `needs_revision` with
  `EMULATOR_DISABLED_REASON` instead of silently degrading.

# End-to-end fixture

`fixtures/android_hello_world` is a minimal Android project (no business
logic). The task "build the APK of this example" is `run_build_task()`:

1. `check_host_requirements` — host feasibility (needs_revision on failure);
2. `install_recipe` — idempotent toolchain install (mocked in tests);
3. `build_hello_apk` — deterministic signed fake-APK from the fixture
   (zip container + META-INF signature entries, no real SDK needed offline);
4. `validate_binary_artifact` — zip/APK check + sha256 match → PASS.

Result: `artifact_url` (file URI of the APK), `sha256` equal to the digest
computed on the server, and the activity log. `deploy_web_application` is
never called — it is forbidden in `ActivityLog` and absent from the activity.

# Negative case

A task requiring a toolchain the host does not provide (e.g. component
`flutter-sdk`, or `emulator_enabled: true`) returns
`status="needs_revision"` with a human-readable reason, e.g.
`host does not provide required toolchain components: flutter-sdk` —
no silent degradation, no partial install.

# Tests

```bash
python -m pytest it-lead-mcp-server/tests -q
```

Covers: recipe parsing/validation, installer idempotency (subprocess mocked,
no real SDK download), host refusal paths (space, write access, unknown
component, emulator), deterministic APK build + validation, the end-to-end
fixture run and the negative case.
