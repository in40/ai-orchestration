# Android (arm64-v8a) build of a JNI shared library around the OpenVPN 3 core.
#
# The core is NOT shipped as a linkable static library: add_core_dependencies()
# compiles the core sources into the consuming target (upstream does this for
# ovpncli, ovpnserv, the unit tests, ... -- see cmake/findcoredeps.cmake).
# So this target pulls in the core sources the same way.
#
# Configured by gradle (android/o3core/build.gradle) with:
#   -DOPENVPN3_CORE_DIR=<openvpn3 source tree>
#   -DOPENSSL_ROOT_DIR=<arm64 dep prefix from scripts/04a_build_android_deps.sh>
cmake_minimum_required(VERSION 3.16...3.31)
project(o3core_jni CXX)

set(OPENVPN3_CORE_DIR "" CACHE PATH "openvpn3 source tree (git clone)")
set(OPENSSL_ROOT_DIR "" CACHE PATH "arm64 dep prefix with lib/ + include/ + lib/pkgconfig/")

if(NOT EXISTS "${OPENVPN3_CORE_DIR}/cmake/findcoredeps.cmake")
    message(FATAL_ERROR
        "OPENVPN3_CORE_DIR must point at an openvpn3 source tree "
        "(got '${OPENVPN3_CORE_DIR}'); run scripts/02_build_openvpn3_linux.sh first.")
endif()

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

# NDK r26's clang ships no clang-scan-deps, but CMake >= 3.30 enables C++20
# module dependency scanning for clang by default -> ninja fails with
# "CMAKE_CXX_COMPILER_CLANG_SCAN_DEPS-NOTFOUND". The core uses no modules.
set(CMAKE_CXX_SCAN_FOR_MODULES OFF)

# The core's find_* modules and its add_core_dependencies() helper.
list(APPEND CMAKE_MODULE_PATH "${OPENVPN3_CORE_DIR}/cmake")

# Cross-built arm64 dependencies (openssl, lz4, fmt, xxhash, asio headers).
# findcoredeps.cmake resolves OpenSSL through pkg-config, so point pkg-config
# at the generated .pc files and keep host /usr/lib out of the search path.
if(OPENSSL_ROOT_DIR)
    list(APPEND CMAKE_PREFIX_PATH "${OPENSSL_ROOT_DIR}")
    # The NDK toolchain sets CMAKE_FIND_ROOT_PATH_MODE_INCLUDE=ONLY, so the
    # cross-built prefix is invisible to find_path()/find_package() unless it is
    # added to the find root as well.
    list(APPEND CMAKE_FIND_ROOT_PATH "${OPENSSL_ROOT_DIR}")
    set(ASIO_INCLUDE_DIR "${OPENSSL_ROOT_DIR}/include" CACHE PATH "asio headers" FORCE)
    set(ENV{PKG_CONFIG_PATH} "${OPENSSL_ROOT_DIR}/lib/pkgconfig")
    set(ENV{PKG_CONFIG_LIBDIR} "${OPENSSL_ROOT_DIR}/lib/pkgconfig")
    set(ENV{PKG_CONFIG_SYSROOT_DIR} "")
endif()

include(findcoredeps)

# client/ovpncli.cpp is the implementation of the OpenVPNClient facade; the
# rest of the core is header-only (plus data_epoch.cpp, which
# add_core_dependencies() adds for us).
add_library(o3core SHARED
        o3_jni.cpp
        "${OPENVPN3_CORE_DIR}/client/ovpncli.cpp")

# NULL tun: the spike does not implement a VpnService tunnel, so the core is
# built without any tun backend.  A product build would drop this define and
# implement TunBuilderBase instead (see REPORT.md).
target_compile_definitions(o3core PRIVATE
        -DOPENVPN_PLATFORM_ANDROID
        -DOPENVPN_FORCE_TUN_NULL)

add_core_dependencies(o3core)

# add_core_dependencies() appends a bare `-lpthread`; keep the dep prefix on the
# linker search path so it resolves to the libpthread stub archive (bionic has
# pthread inside libc). Without this the -L flag from pkg-config gets normalised
# away into full library paths and -lpthread is left unresolvable.
if(OPENSSL_ROOT_DIR)
    target_link_directories(o3core PRIVATE "${OPENSSL_ROOT_DIR}/lib")
endif()

find_library(log-lib log)
target_link_libraries(o3core ${log-lib} android)
