#!/bin/sh
# Checkpoint 2 -- clone the official OpenVPN 3 core and build the LINUX variant.
#
#   ./02_build_openvpn3_linux.sh
#
# Produces $OVPN3_BUILD/test/ovpncli/ovpncli (the CLI wrapper around the core
# API).  Note: `openvpn3 session-start` belongs to the separate openvpn3-linux
# D-Bus project; openvpn3 core's equivalent is `ovpncli`, which is what this
# spike uses (see REPORT.md).
#
# Build-time-only apt dependencies -- they are NOT part of the product:
#   cmake g++ ninja-build pkg-config git iproute2 libasio-dev libcap-dev
#   libfmt-dev liblz4-dev libjsoncpp-dev libssl-dev libxxhash-dev
#   libnl-genl-3-dev   (needed by test/ovpnserv when BUILD_TESTING=ON)
set -eu

. "$(dirname "$0")/env.sh"

OVPN3_REPO=${OVPN3_REPO:-https://github.com/OpenVPN/openvpn3.git}
# Upstream has no release/3.x branch (see REPORT.md); master is the live line.
OVPN3_REF=${OVPN3_REF:-master}

missing=0
for pkg in $OVPN3_BUILD_DEPS; do
    dpkg -s "$pkg" >/dev/null 2>&1 || { echo "MISSING build dep: $pkg"; missing=1; }
done
if [ "$missing" = 1 ]; then
    echo "Install them with:"
    echo "  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $OVPN3_BUILD_DEPS"
    exit 1
fi

mkdir -p "$WORK_DIR"
if [ ! -d "$OVPN3_SRC/.git" ]; then
    echo "== cloning $OVPN3_REPO ($OVPN3_REF) =="
    git clone --depth 1 --branch "$OVPN3_REF" "$OVPN3_REPO" "$OVPN3_SRC"
fi
cd "$OVPN3_SRC"
echo "== openvpn3 core revision =="
git log -1 --format='%H %ci%n%s'

echo "== configuring =="
cmake -S "$OVPN3_SRC" -B "$OVPN3_BUILD" -GNinja \
      -DCMAKE_BUILD_TYPE=RelWithDebInfo \
      -DUSE_WERROR=OFF \
      -DBUILD_TESTING=ON
echo "== building =="
cmake --build "$OVPN3_BUILD" --parallel "$(nproc)"

echo "== artefacts =="
ls -l "$OVPN3_CLI"
"$OVPN3_CLI" --version 2>&1 | head -3 || true

echo "== unit tests (ctest) =="
(cd "$OVPN3_BUILD" && ctest --output-on-failure -j "$(nproc)" 2>&1 | tail -15) || \
    echo "WARNING: some unit tests failed (see above)"

echo "OK: linux openvpn3 core built at $OVPN3_BUILD"
