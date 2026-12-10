/*
 * Minimal JNI bridge from Java to the OpenVPN 3 core client API
 * (openvpn::ClientAPI::OpenVPNClient, client/ovpncli.hpp).
 *
 * Spike scope -- deliberately narrow:
 *   - prove the core cross-compiles and links into a single arm64 .so
 *   - evaluate an inline .ovpn profile (no network needed)
 *   - start/stop a session with a NULL tun, streaming events + log lines
 *     back to Java.  Real VpnService tunnel integration is out of scope for
 *     the spike (see REPORT.md effort estimate).
 *
 * No key material is ever returned: event/log text is passed through as-is and
 * the caller is responsible for redacting before persisting it
 * (scripts/redact_log.py).
 */
#include <jni.h>

#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <thread>

#define OPENVPN_LOG_GLOBAL  // global rather than thread-local log object pointer
#include <openvpn/log/logbasesimple.hpp>
#include <openvpn/common/version.hpp>

#include <client/ovpncli.hpp>

using namespace openvpn;

namespace {

std::string jstr(JNIEnv *env, jstring s)
{
    if (!s)
    {
        return {};
    }
    const char *c = env->GetStringUTFChars(s, nullptr);
    std::string ret = c ? c : "";
    if (c)
    {
        env->ReleaseStringUTFChars(s, c);
    }
    return ret;
}

jstring jstr(JNIEnv *env, const std::string &s)
{
    return env->NewStringUTF(s.c_str());
}

/**
 * Bridges one VPN session.  Runs OpenVPNClient::connect() on its own thread
 * and forwards events/log lines to a Java callback object.
 */
class Session : public ClientAPI::OpenVPNClient
{
  public:
    JavaVM *jvm = nullptr;
    jobject callback = nullptr;  // global ref -> org.openvpn.o3core.SessionCallback
    std::string lastEvent;
    std::atomic<bool> connected{false};

    void event(const ClientAPI::Event &ev) override
    {
        lastEvent = ev.name;
        if (ev.name == "CONNECTED")
        {
            connected = true;
        }
        else if (ev.name == "DISCONNECTED")
        {
            connected = false;
        }
        dispatch("onEvent", ev.name, ev.info);
    }

    void log(const ClientAPI::LogInfo &lg) override
    {
        dispatch("onLog", "LOG", lg.text);
    }

    bool pause_on_connection_timeout() override { return false; }

    void acc_event(const ClientAPI::AppCustomControlMessageEvent &) override {}

    // External PKI (smartcard / keystore-backed keys) is out of spike scope;
    // the dacha profile carries an inline key, so these are never called.
    void external_pki_cert_request(ClientAPI::ExternalPKICertRequest &req) override
    {
        req.error = true;
        req.errorText = "external PKI not implemented in spike";
    }

    void external_pki_sign_request(ClientAPI::ExternalPKISignRequest &req) override
    {
        req.error = true;
        req.errorText = "external PKI not implemented in spike";
    }

    // Called from the bridge helpers below (session thread / JNI caller thread).
    void dispatch(const char *method, const std::string &name, const std::string &info)
    {
        if (!jvm || !callback)
        {
            return;
        }
        JNIEnv *env = nullptr;
        bool attached = false;
        if (jvm->GetEnv(reinterpret_cast<void **>(&env), JNI_VERSION_1_6) != JNI_OK)
        {
            if (jvm->AttachCurrentThread(&env, nullptr) != JNI_OK)
            {
                return;
            }
            attached = true;
        }
        if (env)
        {
            jclass cls = env->GetObjectClass(callback);
            jmethodID mid = env->GetMethodID(
                cls, method, "(Ljava/lang/String;Ljava/lang/String;)V");
            if (mid)
            {
                env->CallVoidMethod(callback, mid,
                                    env->NewStringUTF(name.c_str()),
                                    env->NewStringUTF(info.c_str()));
                if (env->ExceptionCheck())
                {
                    env->ExceptionClear();
                }
            }
            env->DeleteLocalRef(cls);
        }
        if (attached)
        {
            jvm->DetachCurrentThread();
        }
    }
};

struct SessionHolder
{
    std::mutex mutex;
    std::shared_ptr<Session> session;
    std::thread thread;
};

SessionHolder g_holder;

ClientAPI::Config make_config(const std::string &profile)
{
    ClientAPI::Config cfg;
    cfg.content = profile;
    cfg.guiVersion = "o3core-spike 0.1";
    return cfg;
}

}  // namespace

extern "C" {

JNIEXPORT jstring JNICALL
Java_org_openvpn_o3core_O3Core_nativeVersion(JNIEnv *env, jclass)
{
    return jstr(env, std::string("OpenVPN 3 core ") + OPENVPN_VERSION);
}

/**
 * Parse an inline .ovpn profile and return "OK" or the error message.
 * Proves the config parser + crypto stack work on arm64 without any network.
 */
JNIEXPORT jstring JNICALL
Java_org_openvpn_o3core_O3Core_nativeEvalConfig(JNIEnv *env, jclass, jstring ovpnText)
{
    try
    {
        auto client = std::make_shared<Session>();
        ClientAPI::EvalConfig ev = client->eval_config(make_config(jstr(env, ovpnText)));
        if (ev.error)
        {
            return jstr(env, "ERROR: " + ev.message);
        }
        return jstr(env, "OK");
    }
    catch (const std::exception &e)
    {
        return jstr(env, std::string("EXCEPTION: ") + e.what());
    }
}

/**
 * Start a session on a background thread with a NULL tun (no VpnService).
 * Returns true if the session thread was launched.
 */
JNIEXPORT jboolean JNICALL
Java_org_openvpn_o3core_O3Core_nativeStart(JNIEnv *env, jclass,
                                           jstring ovpnText, jobject callback)
{
    std::string profile = jstr(env, ovpnText);

    std::lock_guard<std::mutex> lock(g_holder.mutex);
    if (g_holder.session)
    {
        g_holder.session->stop();
    }
    if (g_holder.thread.joinable())
    {
        g_holder.thread.join();
    }
    g_holder.session.reset();

    auto session = std::make_shared<Session>();
    if (env->GetJavaVM(&session->jvm) != JNI_OK)
    {
        return JNI_FALSE;
    }
    session->callback = env->NewGlobalRef(callback);

    ClientAPI::Config cfg = make_config(profile);
    g_holder.session = session;
    g_holder.thread = std::thread([session, cfg]() {
        try
        {
            if (session->eval_config(cfg).error)
            {
                session->dispatch("onEvent", "JNI_CONFIG_ERROR", "profile rejected");
                return;
            }
            ClientAPI::Status st = session->connect();
            session->dispatch("onEvent", st.error ? "JNI_ERROR" : "JNI_DONE", st.message);
        }
        catch (const std::exception &e)
        {
            session->dispatch("onEvent", "JNI_EXCEPTION", e.what());
        }
    });
    return JNI_TRUE;
}

JNIEXPORT void JNICALL
Java_org_openvpn_o3core_O3Core_nativeStop(JNIEnv *, jclass)
{
    std::lock_guard<std::mutex> lock(g_holder.mutex);
    if (g_holder.session)
    {
        g_holder.session->stop();
    }
}

JNIEXPORT jboolean JNICALL
Java_org_openvpn_o3core_O3Core_nativeIsConnected(JNIEnv *, jclass)
{
    std::lock_guard<std::mutex> lock(g_holder.mutex);
    if (!g_holder.session)
    {
        return JNI_FALSE;
    }
    return g_holder.session->connected ? JNI_TRUE : JNI_FALSE;
}

JNIEXPORT jstring JNICALL
Java_org_openvpn_o3core_O3Core_nativeLastEvent(JNIEnv *env, jclass)
{
    std::lock_guard<std::mutex> lock(g_holder.mutex);
    if (!g_holder.session)
    {
        return jstr(env, "");
    }
    return jstr(env, g_holder.session->lastEvent);
}

/**
 * Connection info of the last session as "key=value\n" text
 * (vpnIp4, gw4, tunName, serverHost, ...).  Empty if never connected.
 */
JNIEXPORT jstring JNICALL
Java_org_openvpn_o3core_O3Core_nativeConnectionInfo(JNIEnv *env, jclass)
{
    std::lock_guard<std::mutex> lock(g_holder.mutex);
    if (!g_holder.session)
    {
        return jstr(env, "");
    }
    ClientAPI::ConnectionInfo ci = g_holder.session->connection_info();
    if (!ci.defined)
    {
        return jstr(env, "");
    }
    std::string out;
    auto add = [&out](const char *k, const std::string &v) {
        out += k;
        out += '=';
        out += v;
        out += '\n';
    };
    add("user", ci.user);
    add("serverHost", ci.serverHost);
    add("serverPort", ci.serverPort);
    add("serverProto", ci.serverProto);
    add("serverIp", ci.serverIp);
    add("vpnIp4", ci.vpnIp4);
    add("vpnIp6", ci.vpnIp6);
    add("vpnMtu", ci.vpnMtu);
    add("gw4", ci.gw4);
    add("gw6", ci.gw6);
    add("tunName", ci.tunName);
    return jstr(env, out);
}

JNIEXPORT void JNICALL
Java_org_openvpn_o3core_O3Core_nativeJoin(JNIEnv *, jclass)
{
    std::lock_guard<std::mutex> lock(g_holder.mutex);
    if (g_holder.thread.joinable())
    {
        g_holder.thread.join();
    }
}
}
