#!/bin/sh
# Shared environment for the OpenVPN-3 Android spike scripts.
# Nothing here is secret: every value is a path or a public toolchain version.
#
# Override from the outside, e.g.:
#   ANDROID_HOME=/opt/android-sdk ./01_install_toolchain.sh

SPIKE_ROOT=$(cd "$(dirname "$0")/.." && pwd)
export SPIKE_ROOT

# --- Android SDK / NDK -------------------------------------------------------
# MCP_TOOLCHAIN_DIR is the build-toolchain location used by the pipeline
# (see .env / .env.example). ANDROID_HOME may already point at the SDK inside it.
: "${MCP_TOOLCHAIN_DIR:=/var/lib/mcp-buildtoolchain}"
export MCP_TOOLCHAIN_DIR

if [ -z "${ANDROID_HOME:-}" ] || [ ! -d "${ANDROID_HOME}/cmdline-tools" ]; then
    ANDROID_HOME="$MCP_TOOLCHAIN_DIR/android-sdk"
fi
export ANDROID_HOME
export ANDROID_SDK_ROOT="$ANDROID_HOME"

# NDK r26 (r26b == 26.1.10909125) and the SDK-bundled CMake, as installed by
# 01_install_toolchain.sh.
: "${NDK_VERSION:=26.1.10909125}"
: "${ANDROID_CMAKE_VERSION:=3.31.6}"
: "${ANDROID_BUILD_TOOLS:=34.0.0}"
: "${ANDROID_PLATFORM:=android-34}"
export NDK_VERSION ANDROID_CMAKE_VERSION ANDROID_BUILD_TOOLS ANDROID_PLATFORM

export NDK_HOME="$ANDROID_HOME/ndk/$NDK_VERSION"
export ANDROID_CMAKE_HOME="$ANDROID_HOME/cmake/$ANDROID_CMAKE_VERSION"
export PATH="$ANDROID_CMAKE_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$PATH"

# --- Spike paths -------------------------------------------------------------
: "${WORK_DIR:=$SPIKE_ROOT/work}"
: "${BUILD_DIR:=$SPIKE_ROOT/build}"
: "${LOG_DIR:=$SPIKE_ROOT/logs}"
export WORK_DIR BUILD_DIR LOG_DIR

# --- Spike target ------------------------------------------------------------
# The client config lives on the build host only and contains a private key.
# It is referenced by path and never copied into the repository.
: "${OVPN_CONFIG:=/tmp/opencode/uploads/84ab75ca-b317-4b4c-bd8c-b6d402e7060d/dacha (1).ovpn}"
export OVPN_CONFIG

# Where the spike's own build products go (git-ignored).
export OVPN3_SRC="$WORK_DIR/openvpn3"
export OVPN3_BUILD="$WORK_DIR/openvpn3-build"
export OVPN3_CLI="$OVPN3_BUILD/test/ovpncli/ovpncli"

# --- Build-only apt dependencies (NOT part of the product) -------------------
# cmake g++ ninja-build pkg-config git curl iproute2
# libasio-dev libcap-dev libfmt-dev liblz4-dev libjsoncpp-dev libssl-dev
# libxxhash-dev libnl-genl-3-dev
OVPN3_BUILD_DEPS="libasio-dev libcap-dev libfmt-dev liblz4-dev libjsoncpp-dev \
libssl-dev libxxhash-dev libnl-genl-3-dev ninja-build iproute2"
export OVPN3_BUILD_DEPS
