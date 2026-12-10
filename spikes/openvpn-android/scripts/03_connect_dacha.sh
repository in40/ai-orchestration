#!/bin/sh
# Checkpoint 3 -- the main criterion: prove TLS-handshake / full connect to the
# dacha VPN server from the build host using the locally built openvpn3 core.
#
#   sudo ./03_connect_dacha.sh            # full connect (needs /dev/net/tun)
#   ./03_connect_dacha.sh --eval-only     # config/profile evaluation only
#
# The client config is read *by path* from the build host and is NEVER copied
# into the repository.  All captured logs are passed through redact_log.py,
# and check_secrets.py is run over the tree afterwards as a hard gate.
#
# Note on the command name: `openvpn3 session-start` is the openvpn3-linux
# D-Bus front-end, not openvpn3 core.  The core equivalent -- and what this
# spike builds -- is `ovpncli <config-file>`.
set -eu

. "$(dirname "$0")/env.sh"

MODE=full
if [ "${1:-}" = "--eval-only" ]; then
    MODE=eval
fi

mkdir -p "$LOG_DIR"
REDACT="$SPIKE_ROOT/scripts/redact_log.py"

if [ ! -f "$OVPN_CONFIG" ]; then
    echo "FATAL: client config not found at \$OVPN_CONFIG=$OVPN_CONFIG" >&2
    echo "       It must exist on the build host; it is never stored in the repo." >&2
    exit 1
fi
if [ ! -x "$OVPN3_CLI" ]; then
    echo "FATAL: ovpncli not built yet -- run 02_build_openvpn3_linux.sh first" >&2
    echo "       (expected at $OVPN3_CLI)" >&2
    exit 1
fi

echo "== config (secrets redacted) =="
python3 "$REDACT" "$OVPN_CONFIG" \
    | grep -E '^(remote|proto|dev|verb|cipher|auth|tls-auth|key-direction|comp-lzo)' || true

if [ "$MODE" = eval ]; then
    echo "== evaluating profile only =="
    timeout 60 "$OVPN3_CLI" --eval "$OVPN_CONFIG" 2>&1 \
        | python3 "$REDACT" | tee "$LOG_DIR/eval.redacted.log"
    echo "OK: profile evaluated -> $LOG_DIR/eval.redacted.log"
    exit 0
fi

if [ ! -e /dev/net/tun ]; then
    echo "WARNING: /dev/net/tun is not available -- falling back to the null-TUN"
    echo "         build (the TLS handshake is still proven)."
    NULLCLI="$OVPN3_BUILD/test/ovpncli/ovpnclinull"
    [ -x "$NULLCLI" ] && OVPN3_CLI="$NULLCLI"
fi
if [ "$(id -u)" != "0" ]; then
    echo "WARNING: not root -- tun setup will likely fail; use sudo."
fi

RAW="$LOG_DIR/session.raw.log"
OUT="$LOG_DIR/session.redacted.log"
echo "== connecting (timeout ${CONNECT_TIMEOUT:-90}s) =="
set +e
timeout "${CONNECT_TIMEOUT:-90}" "$OVPN3_CLI" "$OVPN_CONFIG" >"$RAW" 2>&1
RC=$?
set -e
python3 "$REDACT" "$RAW" >"$OUT"
rm -f "$RAW"   # never keep the unredacted capture

echo "== result (rc=$RC) =="
grep -E 'EVENT: (RESOLVE|TCP_CONNECT|TLS_HANDSHAKE|KEY_EXPAND_STATE|OUTGOING_PKT|GET_CONFIG|CONNECTED|PUSH_REPLY|ERROR|DISCONNECTED)' "$OUT" | head -30 || true
grep -E 'ifconfig_ipv4|ifconfig_net_gateway|CORE_VERSION' "$OUT" | head -10 || true

if grep -q 'EVENT: CONNECTED' "$OUT"; then
    echo "RESULT: FULL CONNECT to dacha confirmed (EVENT: CONNECTED)"
    STATUS=connected
elif grep -qE 'EVENT: (TLS_HANDSHAKE|KEY_EXPAND_STATE|OUTGOING_PKT)' "$OUT"; then
    echo "RESULT: TLS handshake reached, connect did not complete"
    STATUS=tls-handshake
elif grep -qE 'EVENT: (TCP_CONNECT|RESOLVE)' "$OUT"; then
    echo "RESULT: transport attempt only -- no TLS handshake"
    STATUS=transport
else
    echo "RESULT: no usable events -- see redacted log"
    STATUS=failed
fi
echo "$STATUS" > "$LOG_DIR/connect-status.txt"
echo "log: $OUT"

python3 "$SPIKE_ROOT/scripts/check_secrets.py" "$SPIKE_ROOT" || {
    echo "FATAL: secret-shaped content found in the spike tree" >&2
    exit 1
}
echo "OK: checkpoint 3 status = $STATUS"
