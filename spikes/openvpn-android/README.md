# Spike: OpenVPN 3 core → Android (NDK/JNI + VpnService)

Cheap feasibility spike: can our pipeline embed the Apache-2.0 **OpenVPN 3 core**
in an Android app, without shipping a product? Nothing here is a product
artifact — it is build/wrapper code plus a report.

**The client config with the private key is never in this repo.** It is read by
absolute host path only (`$OVPN_CONFIG`, default
`/tmp/opencode/uploads/84ab75ca-b317-4b4c-bd8c-b6d402e7060d/dacha (1).ovpn`),
every captured log is piped through `scripts/redact_log.py`, the unredacted
capture is deleted, and `scripts/check_secrets.py` is a hard gate.

## Layout

- `scripts/env.sh` — shared paths/versions; honours `ANDROID_HOME` / `MCP_TOOLCHAIN_DIR`
- `scripts/01_install_toolchain.sh` — sdkmanager → NDK r26 + CMake; verifies NDK `clang --version`
- `scripts/02_build_openvpn3_linux.sh` — clone + build the **linux** core (`ovpncli`) + ctest
- `scripts/03_connect_dacha.sh` — the connectivity check against the dacha server (redacted log)
- `scripts/04a_build_android_deps.sh` — cross-build openssl/lz4/fmt/xxhash for arm64
- `scripts/04_build_android_aar.sh` — `gradle :o3core:assembleRelease` → arm64 AAR
- `scripts/redact_log.py` — strips PEM keys / base64 blobs / credential args from logs
- `scripts/check_secrets.py` — security gate: fails if key material is in the tree
- `android/` — gradle library module (`o3core`) with the JNI bridge
- `REPORT.md` — results, effort estimate, risks

## Run

```sh
cd spikes/openvpn-android/scripts
./01_install_toolchain.sh
./02_build_openvpn3_linux.sh
sudo ./03_connect_dacha.sh            # or: ./03_connect_dacha.sh --eval-only
./04a_build_android_deps.sh
./04_build_android_aar.sh
```

Requirements: Linux build host with `cmake`, `g++` (C++20), `ninja`, `git`,
`curl`, `python3`, JDK 17+ (a full JDK: `javac` and `jlink` must exist, a
JRE-only install breaks the gradle step) + gradle ≥ 8.7, and the Android SDK. Build-only apt
packages (not product deps):

```sh
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  libasio-dev libcap-dev libfmt-dev liblz4-dev libjsoncpp-dev libssl-dev \
  libxxhash-dev libnl-genl-3-dev ninja-build iproute2
```

Tests (stdlib only):

```sh
python -m pytest spikes/openvpn-android/tests -q
python spikes/openvpn-android/scripts/check_secrets.py
```

## Notes on the upstream

- Upstream `OpenVPN/openvpn3` has **no `release/3.x` branch**; `master` is the
  live line (see REPORT.md).
- `openvpn3 session-start` is the separate **openvpn3-linux** D-Bus front-end.
  The core's own CLI is `ovpncli [options] <config-file>`, which is what this
  spike builds and uses.
- The core is not a linkable static library: `add_core_dependencies()`
  recompiles the core sources into each consumer target, so the Android `.so`
  compiles them too. It does **not** add `client/ovpncli.cpp` (the
  `OpenVPNClient` facade) — a consumer must list that itself or the link fails
  with ~36 undefined `openvpn::ClientAPI::OpenVPNClient::*` symbols.
- `javacli/android/` upstream is only `cpu.cpp` — there is **no** ready-made
  Android JNI bridge or AAR build; the bridge in `android/` is spike-owned.

## Visual assets

No images were generated for this spike, per the requestor's explicit decision
("no generated artwork"). The deliverable is build scripts, a gradle module and
a markdown report — there is no UI to iconise, so CSS/SVG/emoji were not needed
either. No `generate_image` call was made and no external image is hotlinked.
