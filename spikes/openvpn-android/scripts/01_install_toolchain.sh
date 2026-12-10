#!/bin/sh
# Checkpoint 1 -- toolchain: deliver NDK r26 + CMake through sdkmanager and
# prove the NDK clang works.
#
#   ./01_install_toolchain.sh
#
# Idempotent: already-installed packages are skipped by sdkmanager.
set -eu

. "$(dirname "$0")/env.sh"

# Host JDK must be a full JDK: AGP's JdkImageTransform shells out to jlink and
# compileReleaseJavaWithJavac needs javac. A JRE-only install passes the whole
# native build and then fails with "jlink executable ... does not exist".
echo "== host JDK =="
for tool in javac jlink; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "FATAL: $tool not found -- this looks like a JRE-only JDK." >&2
        echo "       Install a full JDK (e.g. apt-get install openjdk-21-jdk-headless)." >&2
        exit 1
    fi
done
javac -version

SDKMANAGER="$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager"
if [ ! -x "$SDKMANAGER" ]; then
    echo "FATAL: sdkmanager not found at $SDKMANAGER" >&2
    echo "       Set ANDROID_HOME or MCP_TOOLCHAIN_DIR to the Android SDK." >&2
    exit 1
fi

echo "== sdkmanager --version =="
"$SDKMANAGER" --version

echo "== installing ndk;$NDK_VERSION cmake;$ANDROID_CMAKE_VERSION =="
# Licences were accepted during the base build environment install
# ($ANDROID_HOME/licenses); --sdk_root keeps packages out of the repo.
yes | "$SDKMANAGER" --sdk_root="$ANDROID_HOME" \
    "ndk;$NDK_VERSION" \
    "cmake;$ANDROID_CMAKE_VERSION" \
    "platform-tools" \
    "platforms;$ANDROID_PLATFORM" \
    "build-tools;$ANDROID_BUILD_TOOLS" >/dev/null

echo "== NDK clang =="
CLANG="$NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64/bin/clang++"
if [ ! -x "$CLANG" ]; then
    echo "FATAL: NDK clang++ not found at $CLANG" >&2
    exit 1
fi
"$CLANG" --version

echo "== SDK cmake =="
"$ANDROID_CMAKE_HOME/bin/cmake" --version | head -1
echo "== SDK ninja =="
"$ANDROID_CMAKE_HOME/bin/ninja" --version

echo "== ABI sanity check: compile a throwaway arm64 object =="
TMP=$(mktemp -d)
printf 'int spike_probe(void) { return 42; }\n' > "$TMP/probe.cpp"
"$CLANG" --target=aarch64-linux-android24 -c "$TMP/probe.cpp" -o "$TMP/probe.o"
file "$TMP/probe.o"
rm -rf "$TMP"

echo "OK: toolchain ready (NDK $NDK_VERSION, CMake $ANDROID_CMAKE_VERSION)"
