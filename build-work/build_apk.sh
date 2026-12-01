#!/usr/bin/env bash
# Real-toolchain build of the android_hello_world fixture -> app-debug.apk
set -euo pipefail

export MCP_TOOLCHAIN_DIR=/var/lib/mcp-buildtoolchain
export ANDROID_HOME=/var/lib/mcp-buildtoolchain/android-sdk
export ANDROID_SDK_ROOT="$ANDROID_HOME"
export GRADLE_USER_HOME=/var/lib/mcp-buildtoolchain/gradle-home
export PATH="$ANDROID_HOME/build-tools/34.0.0:$PATH"

ROOT=/tmp/oc-builds/task-1796129250634
PROJ="$ROOT/build-work/android_hello_world"

"$MCP_TOOLCHAIN_DIR/gradle/8.7/bin/gradle" -p "$PROJ" --no-daemon assembleDebug

APK="$PROJ/app/build/outputs/apk/debug/app-debug.apk"
test -f "$APK"
cp "$APK" "$ROOT/app-debug.apk"
echo "APK_COPIED $ROOT/app-debug.apk"
