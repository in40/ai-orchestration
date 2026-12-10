package org.openvpn.o3core;

/**
 * Java surface of the spike's JNI bridge to the OpenVPN 3 core.
 *
 * <p>Spike scope only: version, offline profile evaluation and a NULL-tun
 * session with an event callback.  No VpnService, no credential prompts.
 */
public final class O3Core {

    static {
        System.loadLibrary("o3core");
    }

    private O3Core() {
    }

    /** e.g. "OpenVPN 3 core 3.12_git:master". */
    public static native String version();

    /** Parse an inline .ovpn profile; returns "OK" or "ERROR: ...". */
    public static native String evalConfig(String ovpnText);

    /** Start a NULL-tun session on a background thread. */
    public static native boolean start(String ovpnText, SessionCallback callback);

    public static native void stop();

    /** Block until the session thread has finished. */
    public static native void join();

    public static native boolean isConnected();

    /** Name of the last event seen, or "" if none. */
    public static native String lastEvent();

    /** Last connection info as "key=value\n" text (vpnIp4, gw4, tunName...). */
    public static native String connectionInfo();
}
