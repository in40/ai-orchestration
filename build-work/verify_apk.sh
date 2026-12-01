#!/usr/bin/env bash
# Local verification of the built APK: zip integrity + aapt2 badging + apksigner verify
set -uo pipefail
BT=/var/lib/mcp-buildtoolchain/android-sdk/build-tools/34.0.0
ROOT=/tmp/oc-builds/task-1796129250634
APK="$ROOT/app-debug.apk"

echo "== zip integrity =="
python3 "$ROOT/build-work/check_zip.py" "$APK"

echo
echo "== aapt2 dump badging =="
"$BT/aapt2" dump badging "$APK"

echo
echo "== apksigner verify =="
"$BT/apksigner" verify --verbose "$APK" && echo "APKSIGNER_VERIFY_OK"
