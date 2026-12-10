#!/bin/sh
# Checkpoint 4b -- build the arm64 AAR with gradle.
#
#   ./04_build_android_aar.sh
#
# Requires: 01 (NDK+CMake), 02 (openvpn3 source clone), 04a (arm64 deps),
# and a gradle >= 8.7 with a JDK (the shared toolchain dir provides both).
set -eu

. "$(dirname "$0")/env.sh"

DEPS="$BUILD_DIR/deps-arm64"
ANDROID_DIR="$SPIKE_ROOT/android"

if [ ! -d "$OVPN3_SRC" ]; then
    echo "FATAL: $OVPN3_SRC missing -- run 02_build_openvpn3_linux.sh" >&2
    exit 1
fi
if [ ! -f "$DEPS/lib/libcrypto.a" ]; then
    echo "FATAL: arm64 deps missing -- run 04a_build_android_deps.sh" >&2
    exit 1
fi

GRADLE=${GRADLE:-}
if [ -z "$GRADLE" ]; then
    for cand in "$MCP_TOOLCHAIN_DIR/gradle/8.7/bin/gradle" "$(command -v gradle || true)"; do
        [ -x "$cand" ] && GRADLE="$cand" && break
    done
fi
if [ -z "$GRADLE" ]; then
    echo "FATAL: gradle not found (set GRADLE=/path/to/gradle)" >&2
    exit 1
fi

echo "== gradle =="
"$GRADLE" --version | sed -n '1,6p'

# A stale CMake configure cache is silently wrong: build.ninja bakes in both the
# absolute source paths and the source list, so after a re-seed / move / edit of
# CMakeLists.txt gradle can link an object set that no longer matches the
# sources -- which shows up as undefined symbols for a file you know you added.
# Drop the cache whenever it predates CMakeLists.txt or refers to another tree.
CXX_CACHE="$ANDROID_DIR/o3core/.cxx"
CML="$ANDROID_DIR/o3core/src/main/cpp/CMakeLists.txt"
if [ -d "$CXX_CACHE" ]; then
    if [ "$CML" -nt "$CXX_CACHE" ] || ! grep -rq "$ANDROID_DIR" "$CXX_CACHE" 2>/dev/null; then
        echo "== discarding stale CMake configure cache ($CXX_CACHE) =="
        rm -rf "$CXX_CACHE" "$ANDROID_DIR/o3core/build/intermediates/cxx"
    fi
fi

cd "$ANDROID_DIR"
# ANDROID_HOME + ANDROID_NDK_HOME are picked up from the environment; no
# local.properties is written so nothing host-specific lands in the repo.
export ANDROID_HOME ANDROID_NDK_HOME="$NDK_HOME"

set +e
"$GRADLE" --no-daemon --console=plain \
    -Popenvpn3CoreDir="$OVPN3_SRC" \
    -PopensslArm64Dir="$DEPS" \
    :o3core:assembleRelease 2>&1 | tee "$LOG_DIR/gradle.log" | tail -40
RC=${PIPESTATUS:-$?}
set -e

AAR=$(find "$ANDROID_DIR/o3core/build/outputs/aar" -name '*.aar' 2>/dev/null | head -1)
if [ -n "$AAR" ]; then
    echo "== AAR =="
    ls -l "$AAR"
    unzip -l "$AAR" | grep -E '\.so|\.class' || true
    echo "== .so arch =="
    TMP=$(mktemp -d)
    unzip -o -q "$AAR" -d "$TMP" 'jni/*' 2>/dev/null || true
    file "$TMP/jni"/*/* 2>/dev/null || echo "(no jni libs)"
    rm -rf "$TMP"
    echo "OK: checkpoint 4 AAR built: $AAR"
else
    echo "RESULT: AAR NOT built (rc=$RC) -- see $LOG_DIR/gradle.log"
    exit 1
fi
