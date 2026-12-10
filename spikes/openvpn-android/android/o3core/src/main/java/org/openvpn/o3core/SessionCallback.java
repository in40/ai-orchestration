package org.openvpn.o3core;

/**
 * Receives the OpenVPN 3 core event stream on the session thread.
 *
 * <p>Strings may contain server log text; redact before persisting anything
 * (see scripts/redact_log.py in the spike).
 */
public interface SessionCallback {
    /** @param name core event name, e.g. CONNECTED, DISCONNECTED, TLS_HANDSHAKE */
    void onEvent(String name, String info);

    /** @param name always "LOG" */
    void onLog(String name, String text);
}
