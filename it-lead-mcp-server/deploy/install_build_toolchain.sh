#!/usr/bin/env bash
# install_build_toolchain.sh — install the pinned Android build toolchain
# (gradle) into $MCP_TOOLCHAIN_DIR. Thin wrapper around
# `python -m build_environment.installer`. Idempotent: re-running is a no-op
# unless BUILD_TOOLCHAIN_FORCE=1. No apt, no systemctl, no interactive prompts.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

main() {
    local python_bin="${PYTHON_BIN:-python3}"

    if [ -z "${MCP_TOOLCHAIN_DIR:-}" ]; then
        echo "ERROR: MCP_TOOLCHAIN_DIR is not set (see .env.example)" >&2
        return 2
    fi

    # Recipe path and toolchain dir come from the environment.
    local recipe="${BUILD_ENV_RECIPE:-build_environment/build-environment.json}"
    local extra_args=()
    if [ "${BUILD_TOOLCHAIN_FORCE:-0}" = "1" ]; then
        extra_args+=("--force")
    fi

    cd "$PROJECT_DIR"
    "$python_bin" -m build_environment.installer \
        --recipe "$recipe" \
        --toolchain-dir "$MCP_TOOLCHAIN_DIR" \
        "${extra_args[@]}" "$@"
}

main "$@"
