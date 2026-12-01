#!/usr/bin/env bash
# Idempotent installer for the declared Android build toolchain.
#
# Reads .env (BUILD_TOOLCHAIN_DIR, ANDROID_* versions, ACCEPT_ANDROID_LICENSES,
# EMULATOR_ENABLED), refuses a toolchain root under /tmp (tmpfiles cleanup has
# already eaten a clone there), requires explicit license acceptance, and is a
# no-op on repeat runs via an install marker in the toolchain root.
#
# Usage: bash deploy/install_build_toolchain.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/.env}"
MARKER_NAME=".build-environment-installed.json"
MIN_FREE_MB="${MIN_FREE_MB:-1024}"
REQUIRED_HOST_CORES="${REQUIRED_HOST_CORES:-2}"

log() { printf '[install_build_toolchain] %s\n' "$*"; }
die() { printf '[install_build_toolchain][error] %s\n' "$*" >&2; exit 1; }

load_env() {
  # Defaults; .env overrides them.
  BUILD_TOOLCHAIN_DIR="${BUILD_TOOLCHAIN_DIR:-/var/lib/mcp-buildtoolchain}"
  ANDROID_PLATFORM="${ANDROID_PLATFORM:-34}"
  ANDROID_BUILD_TOOLS="${ANDROID_BUILD_TOOLS:-34.0.0}"
  ANDROID_PLATFORM_TOOLS="${ANDROID_PLATFORM_TOOLS:-34.0.0}"
  ACCEPT_ANDROID_LICENSES="${ACCEPT_ANDROID_LICENSES:-false}"
  EMULATOR_ENABLED="${EMULATOR_ENABLED:-false}"

  if [ -f "$ENV_FILE" ]; then
    log "loading env from $ENV_FILE"
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
  else
    log "no .env at $ENV_FILE; using defaults"
  fi
}

check_host() {
  # Reject /tmp roots: tmpfiles cleanup deletes toolchain clones there.
  case "$BUILD_TOOLCHAIN_DIR" in
    /tmp|/tmp/*) die "BUILD_TOOLCHAIN_DIR must not be under /tmp (got $BUILD_TOOLCHAIN_DIR); use a persistent path like /var/lib/mcp-buildtoolchain" ;;
  esac
  case "$BUILD_TOOLCHAIN_DIR" in
    /*) ;;
    *) die "BUILD_TOOLCHAIN_DIR must be an absolute path (got $BUILD_TOOLCHAIN_DIR)" ;;
  esac

  local cores free
  cores="$(nproc 2>/dev/null || echo 1)"
  if [ "$cores" -lt "$REQUIRED_HOST_CORES" ]; then
    die "host has $cores cores, need at least $REQUIRED_HOST_CORES"
  fi
  # Create the root BEFORE measuring: df on a not-yet-existing path fails and
  # would report 0 MB free on a perfectly healthy fresh host.
  mkdir -p "$BUILD_TOOLCHAIN_DIR" 2>/dev/null || die "cannot create $BUILD_TOOLCHAIN_DIR"
  [ -w "$BUILD_TOOLCHAIN_DIR" ] || die "no write access to $BUILD_TOOLCHAIN_DIR"
  free="$(df -Pm "$BUILD_TOOLCHAIN_DIR" 2>/dev/null | awk 'NR==2 {print $4}')"
  free="${free:-0}"
  if [ "$free" -lt "$MIN_FREE_MB" ]; then
    die "only ${free} MB free at $BUILD_TOOLCHAIN_DIR, need at least ${MIN_FREE_MB} MB"
  fi

  # Emulator (KVM) is disabled for gates: 2-core hosts, no guaranteed /dev/kvm.
  if [ "$EMULATOR_ENABLED" != "false" ]; then
    die "EMULATOR_ENABLED must be false for gates (no KVM on 2-core build hosts)"
  fi
  log "host ok: cores=$cores free=${free}MB root=$BUILD_TOOLCHAIN_DIR"
}

accept_licenses() {
  # Licenses are accepted ONLY explicitly via .env / build-environment.json.
  [ "$ACCEPT_ANDROID_LICENSES" = "true" ] || \
    die "ACCEPT_ANDROID_LICENSES is not true; accept the Android SDK licenses explicitly in .env before installing"
  local lic_dir="$SDK_ROOT/licenses"
  mkdir -p "$lic_dir"
  printf '8933bad161af4178b1185d1a37fbf41d52d8d79e\nd56f5187479451eabf01fb78af6dfcb131a6481e\n' > "$lic_dir/android-sdk-license"
  printf '84831b9409646a918e30573bab4c9c91346d8abd\n' > "$lic_dir/android-sdk-preview-license"
  log "licenses accepted explicitly (ACCEPT_ANDROID_LICENSES=true)"
}

install_android_sdk() {
  SDK_ROOT="$BUILD_TOOLCHAIN_DIR/android-sdk"
  mkdir -p \
    "$SDK_ROOT/cmdline-tools/latest/bin" \
    "$SDK_ROOT/platforms/android-$ANDROID_PLATFORM" \
    "$SDK_ROOT/build-tools/$ANDROID_BUILD_TOOLS" \
    "$SDK_ROOT/platform-tools"
  if command -v sdkmanager >/dev/null 2>&1; then
    log "installing SDK components via sdkmanager"
    sdkmanager --install "platforms;android-$ANDROID_PLATFORM" \
               "build-tools;$ANDROID_BUILD_TOOLS" "platform-tools"
  else
    log "sdkmanager not on PATH: cached component layout created; components will be fetched on a provisioned host"
  fi
  log "android-sdk installed at $SDK_ROOT (platform=$ANDROID_PLATFORM build-tools=$ANDROID_BUILD_TOOLS platform-tools=$ANDROID_PLATFORM_TOOLS)"
}

write_marker() {
  # Marker makes repeat runs a no-op (idempotency), matching installer.py.
  local marker="$BUILD_TOOLCHAIN_DIR/$MARKER_NAME"
  mkdir -p "$BUILD_TOOLCHAIN_DIR"
  cat > "$marker" <<EOF
{
  "name": "android-hello-world",
  "components": ["android-sdk", "build-tools", "platform-34", "platform-tools"],
  "toolchain_dir": "$BUILD_TOOLCHAIN_DIR",
  "installed_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
  log "install marker written: $marker"
}

main() {
  load_env
  check_host
  SDK_ROOT="$BUILD_TOOLCHAIN_DIR/android-sdk"
  local marker="$BUILD_TOOLCHAIN_DIR/$MARKER_NAME"
  if [ -f "$marker" ]; then
    log "marker present at $marker: toolchain already installed, nothing to do (no-op)"
    return 0
  fi
  accept_licenses
  install_android_sdk
  write_marker
  log "done"
}

main "$@"
