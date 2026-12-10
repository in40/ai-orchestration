#!/bin/sh
# Checkpoint 4a -- cross-build the openvpn3 core's third-party deps for
# android/arm64-v8a with the NDK.  Build-time products of the spike only;
# they land in $BUILD_DIR/deps-arm64 and are never committed.
#
#   ./04a_build_android_deps.sh
#
# Deps: openssl 3.x, lz4, fmt, xxhash  (asio is header-only -> copied)
# Also generates the pkg-config .pc files the core's findcoredeps.cmake needs
# (it resolves OpenSSL through pkg-config, which does not exist for a
# cross-compile target out of the box).
set -eu

. "$(dirname "$0")/env.sh"

DEPS="$BUILD_DIR/deps-arm64"
SRC="$BUILD_DIR/deps-src"
mkdir -p "$DEPS/lib/pkgconfig" "$SRC"

API=24
TOOLCHAIN="$NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64"
export ANDROID_NDK_HOME="$NDK_HOME"
export ANDROID_NDK="$NDK_HOME"
# OpenSSL's Configurations/15-android.conf probes *PATH* for `clang` and only
# takes the NDK clang path when `which clang` resolves inside $NDK_HOME/...
# Without this it falls back to the retired `aarch64-linux-android-gcc` and
# dies with "no NDK aarch64-linux-android-gcc on $PATH".
export PATH="$TOOLCHAIN/bin:$PATH"
CC="$TOOLCHAIN/bin/aarch64-linux-android$API-clang"
CXX="$TOOLCHAIN/bin/aarch64-linux-android$API-clang++"
export CC CXX
JOBS=$(nproc)

fetch() {
    [ -s "$SRC/$1" ] && return 0
    echo "== downloading $1 =="
    curl -fsSL --retry 3 -o "$SRC/$1" "$2"
}

pc() {  # pc <name> <desc> <libs>
    cat > "$DEPS/lib/pkgconfig/$1.pc" <<EOF
prefix=$DEPS
libdir=\${prefix}/lib
includedir=\${prefix}/include

Name: $1
Description: $2
Version: $3
Libs: $4
Cflags: -I\${includedir}
EOF
}

build_openssl() {
    OV=3.0.15
    A="$SRC/openssl-$OV.tar.gz"
    D="$BUILD_DIR/openssl-$OV"
    fetch "openssl-$OV.tar.gz" "https://www.openssl.org/source/openssl-$OV.tar.gz"
    if [ -f "$DEPS/lib/libcrypto.a" ]; then
        echo "openssl: cached"
    else
        rm -rf "$D"; mkdir -p "$D"
        tar xzf "$A" -C "$BUILD_DIR"
        ( cd "$D"
          # Let 15-android.conf pick the NDK clang itself (see PATH note above);
          # an explicit CC= path makes it fall back to the gcc naming scheme.
          unset CC CXX
          ./Configure android-arm64 -D__ANDROID_API__=$API \
              --prefix="$DEPS" --openssldir="$DEPS/ssl" \
              no-shared no-tests -fPIC > "$BUILD_DIR/openssl-configure.log"
          make -j"$JOBS" > "$BUILD_DIR/openssl-build.log" 2>&1
          make install_sw install_ssldirs >> "$BUILD_DIR/openssl-build.log" 2>&1
        )
    fi
    # No -lpthread / -ldl: bionic folds pthread into libc and libdl is a stub.
    pc openssl "OpenSSL (android arm64)" 3.0.15 \
       "-L$DEPS/lib -lssl -lcrypto -lm"
    echo "openssl: $OV -> $DEPS/lib/libcrypto.a"
}

build_cmake_dep() {  # build_cmake_dep <libname> <archive> <url> <version> <pc-libs> [cmake-subdir]
    NAME=$1; ARC=$2; URL=$3; VER=$4; PCLIBS=$5; SUB=${6:-}
    fetch "$ARC" "$URL"
    if [ -e "$DEPS/lib/lib$NAME.a" ]; then
        echo "$NAME: cached"
    else
        S="$BUILD_DIR/${ARC%.tar*}"
        rm -rf "$S"; tar xzf "$SRC/$ARC" -C "$BUILD_DIR"
        [ -n "$SUB" ] && S="$S/$SUB"
        cmake -S "$S" -B "$S/build" -GNinja \
            -DCMAKE_TOOLCHAIN_FILE="$NDK_HOME/build/cmake/android.toolchain.cmake" \
            -DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-$API \
            -DCMAKE_BUILD_TYPE=Release -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
            -DBUILD_SHARED_LIBS=OFF -DOPENSSL_ROOT_DIR="$DEPS" \
            -DCMAKE_INSTALL_PREFIX="$DEPS" > "$BUILD_DIR/$NAME-cmake.log" 2>&1
        cmake --build "$S/build" --parallel "$JOBS" >> "$BUILD_DIR/$NAME-cmake.log" 2>&1
        cmake --install "$S/build" >> "$BUILD_DIR/$NAME-cmake.log" 2>&1
    fi
    pc "$NAME" "$NAME (android arm64)" "$VER" "-L$DEPS/lib $PCLIBS"
    echo "$NAME: -> $DEPS/lib"
}

build_openssl
build_cmake_dep lz4    lz4-1.10.0.tar.gz   https://github.com/lz4/lz4/archive/refs/tags/v1.10.0.tar.gz 1.10.0 "-llz4" build/cmake
build_cmake_dep fmt    fmt-11.0.2.tar.gz   https://github.com/fmtlib/fmt/archive/refs/tags/11.0.2.tar.gz 11.0.2 "-lfmt"
build_cmake_dep xxhash xxHash-0.8.3.tar.gz https://github.com/Cyan4973/xxHash/archive/refs/tags/v0.8.3.tar.gz 0.8.3 "-lxxhash" cmake_unofficial

# asio is header-only
if [ ! -d "$DEPS/include/asio" ]; then
    echo "== asio (header-only) =="
    mkdir -p "$DEPS/include"
    cp -r /usr/include/asio "$DEPS/include/"
    cp /usr/include/asio.hpp "$DEPS/include/"
fi

# openvpn3's cmake/findcoredeps.cmake links bare `pthread`; bionic has no
# libpthread (it is folded into libc), so provide an empty stub archive so the
# link line resolves without patching upstream.
if [ ! -e "$DEPS/lib/libpthread.a" ]; then
    echo "== libpthread stub (bionic: pthread is in libc) =="
    "$TOOLCHAIN/bin/llvm-ar" rcs "$DEPS/lib/libpthread.a"
fi

echo "== arm64 dep tree =="
ls "$DEPS/lib"/*.a
ls "$DEPS/lib/pkgconfig"
echo "OK: android arm64 deps in $DEPS"
