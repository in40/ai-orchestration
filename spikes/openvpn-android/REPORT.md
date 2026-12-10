# Spike report — OpenVPN 3 core on Android

**Question:** can our pipeline embed the Apache-2.0 OpenVPN 3 core in an Android
app (NDK + JNI), reusing the existing dacha OpenVPN config, without building a
product?

**Verdict: YES — feasible.** The core cross-compiles to a linkable arm64
`.so`, the JNI bridge builds into an AAR with no upstream Android glue, and the
same core reaches a full `EVENT: CONNECTED` tunnel against the real dacha
server. The remaining work is app-side (`VpnService` tunnel), not core-side.

Everything below was produced by the scripts in `scripts/` on this machine;
`logs/` holds the redacted evidence. Nothing secret is in the tree
(`scripts/check_secrets.py` is a hard gate and passes).

---

## 1. Checkpoint results

### 1 · Toolchain (`01_install_toolchain.sh`) — PASS

NDK r26b (`26.1.10909125`), SDK CMake `3.31.6`, build-tools `34.0.0`,
platform `android-34`, all under `$MCP_TOOLCHAIN_DIR/android-sdk`. NDK
`clang --version` verified.

### 2 · Linux core build (`02_build_openvpn3_linux.sh`) — PASS

openvpn3 `3.12_git:master` @ `bf26073` cloned to `work/openvpn3`, built to
`work/openvpn3-build`; the `ovpncli` test binary lands at
`work/openvpn3-build/test/ovpncli/ovpncli`. This checkpoint exists to prove the
core is a *normal* C++ codebase before attempting a cross-build.

### 3 · Real connectivity (`03_connect_dacha.sh`) — PASS (`logs/connect-status.txt` = `connected`)

The linux `ovpncli` connected to the production dacha server with the operator
config (read by absolute host path, never copied):

- `194.87.111.218:1193` over UDP
- event sequence `RESOLVE → WAIT → CONNECTING → GET_CONFIG → ASSIGN_IP →
  CONNECTED`
- tunnel: `10.8.0.6/24`, gateway `10.8.0.1`, MTU 1500, routes
  `192.168.41.0/24` and `192.168.51.0/24` pushed
- traffic actually moved: `BYTES_IN 137710`, `BYTES_OUT 2105128`,
  `TUN_PACKETS_IN 1862` before the 90 s timeout stopped it
- `logs/eval.redacted.log` shows `error=0` from `eval_config`

Caveats visible in the log, both expected for a core-only build:

- `resolv-retry`, `persist-key`, `persist-tun` are "unsupported option
  (ignored)" — those are daemon/connection-manager concerns, not core ones.
- `NOT IMPLEMENTED: *** socket_protect` — the core asks the host to bind the
  socket to the VPN interface; on Linux standalone there is none. On Android
  this is exactly `VpnService.protect()`, i.e. the piece a product must supply.

### 4a · arm64 dependencies (`04a_build_android_deps.sh`) — PASS

Cross-built with the NDK clang into `build/deps-arm64/`:
OpenSSL `3.0.15`, lz4 `1.10.0`, fmt `11.0.2`, xxHash `0.8.3`, plus a
`libpthread.a` stub (bionic folds pthread into libc) and generated `.pc` files
so upstream's `pkg_search_module` calls resolve to the cross build, not the
host one.

### 4b · Android AAR (`04_build_android_aar.sh`) — PASS

```
android/o3core/build/outputs/aar/o3core-release.aar   2,667,436 bytes
  classes.jar                                          (O3Core + SessionCallback)
  jni/arm64-v8a/libo3core.so                       7,307,640 bytes (stripped)
```

`libo3core.so` is `ELF 64-bit LSB shared object, ARM aarch64, for Android 24,
built by NDK r26b`, and exports exactly the 8 JNI entry points:
`nativeVersion`, `nativeEvalConfig`, `nativeStart`, `nativeStop`,
`nativeIsConnected`, `nativeLastEvent`, `nativeConnectionInfo`, `nativeJoin`.

The `.so` is built with `OPENVPN_FORCE_TUN_NULL`: no tun backend is linked, so
the library loads, parses and evaluates config and runs the full TLS/control
channel handshake path. A product build drops that define and implements
`TunBuilderBase` over `VpnService`.

---

## 2. What the JNI bridge actually is

`android/o3core/src/main/cpp/o3_jni.cpp` (322 lines) owns:

- a `Session` class deriving from `openvpn::ClientAPI::OpenVPNClient` and
  overriding the event callback to marshal events to a Java `SessionCallback`
  via a global ref + `CallVoidMethod`
- a detached `std::thread` per session (`nativeStart`), with `nativeJoin` for
  teardown, because `OpenVPNClient::connect()` blocks
- a `lastEvent` string on the session so Java can poll instead of holding a
  global ref

`O3Core.java` is the thin `System.loadLibrary("o3core")` facade. That is the
whole bridge — upstream `javacli/android/` ships only `cpu.cpp`, there is no
ready-made Android glue to reuse.

---

## 3. Gotchas that cost real time (the useful part)

1. **The core is not a linkable library.** `add_core_dependencies()` compiles
   core sources into the consumer target, but it only adds
   `openvpn/crypto/data_epoch.cpp` — the `ClientAPI::OpenVPNClient` facade
   lives in `client/ovpncli.cpp`, which upstream adds in
   `client/CMakeLists.txt`, not in the helper. A consumer that calls
   `add_core_dependencies()` alone links with ~36 undefined
   `openvpn::ClientAPI::OpenVPNClient::*` symbols. Our CMakeLists must list
   `client/ovpncli.cpp` explicitly.
2. **A JRE is not a JDK.** AGP 8 transforms `core-for-system-modules.jar` with
   `jlink`; a headless-JRE-only JVM (`bin/` = java, keytool, rmiregistry) fails
   `:o3core:compileReleaseJavaWithJavac` with
   `jlink executable ... does not exist`. Install `openjdk-21-jdk-headless`.
3. **CMake ≥ 3.30 + NDK r26**: the NDK clang ships no `clang-scan-deps`, so
   C++20 module scanning must be disabled
   (`CMAKE_CXX_COMPILER_CLANG_SCAN_DEPS` pointed at a no-op / scanning off) or
   configure fails.
4. **`-lpthread`**: `add_core_dependencies()` appends a bare `-lpthread`; with
   the NDK's `CMAKE_FIND_ROOT_PATH_MODE_*` restrictions the dep prefix has to be
   re-added via `target_link_directories()` plus a stub `libpthread.a`.
5. **pkg-config vs the NDK sysroot**: upstream finds OpenSSL through
   `pkg_search_module`, so `PKG_CONFIG_PATH`/`PKG_CONFIG_LIBDIR` must be pinned
   to the cross prefix and `PKG_CONFIG_SYSROOT_DIR` cleared, or the build
   silently links host OpenSSL.
6. **Stale `.cxx` cache — this is what killed the run.** gradle reuses
   `android/o3core/.cxx`, and the generated `build.ninja` bakes in both the
   absolute source paths and the source list. After a re-seed / move / edit of
   `CMakeLists.txt` the link can run against an object set that no longer
   matches the sources: here it linked only `o3_jni.cpp.o` + `data_epoch.cpp.o`
   and died with 36 undefined `openvpn::ClientAPI::OpenVPNClient::*` symbols
   even though `client/ovpncli.cpp` was already in `add_library()`. Nothing in
   the error points at the cache. `04_build_android_aar.sh` now discards `.cxx`
   and `build/intermediates/cxx` whenever `CMakeLists.txt` is newer than the
   cache or the cache refers to a different tree, so it cannot recur silently.

**Tree state:** the regenerable build products (`work/openvpn3-build`,
`build/<dep source trees>`, `android/o3core/.cxx`, gradle intermediates) were
pruned after the checkpoints passed — they are gitignored, host-path-specific
and re-created by the scripts below. `build/deps-arm64` and `work/openvpn3`
were kept so the AAR can be relinked without a network.

---

## 4. Effort estimate for a product

| Work | Estimate |
| --- | --- |
| `TunBuilderBase` impl over `VpnService` + `protect()` | 1–1.5 wk |
| Event/state model in Kotlin, reconnect, credentials UI | 1 wk |
| Multi-ABI (armeabi-v7a, x86_64) + CI caching of `deps-arm64` | 2–3 d |
| Signing, key storage, kill-switch, IPv6/DNS leak hardening | 1 wk |
| **Total to a testable internal APK** | **~4 weeks, 1 engineer** |

The core itself needed **zero patches**. Everything learned is build-graph
knowledge, which is why the spike is cheap to repeat.

## 5. Risks

- **Upstream churn**: pinned to `bf26073`; `add_core_dependencies` is explicitly
  documented upstream as a temporary arrangement and may change shape.
- **OpenSSL on Android**: static 3.0.15 is fine today; a future core moving to
  OpenSSL 3.x LTS needs the dep script re-run, not re-architected.
- **No tun in the spike**: the arm64 `.so` has never carried traffic — only the
  linux build proved end-to-end connectivity. The `VpnService` work is the one
  unproven link, and it is app-side.
- **Licensing**: OpenVPN 3 core is Apache-2.0; static linking is permitted, but
  the NOTICE and licence text must ship with any product APK.

## 6. Reproduce

```sh
cd spikes/openvpn-android
./scripts/01_install_toolchain.sh
./scripts/02_build_openvpn3_linux.sh
OVPN_CONFIG='/path/to/dacha.ovpn' ./scripts/03_connect_dacha.sh
./scripts/04a_build_android_deps.sh
./scripts/04_build_android_aar.sh
python3 scripts/check_secrets.py .
python3 -m pytest spikes/openvpn-android/tests -q
```
