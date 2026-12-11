"""opencode runner: HTTP transport to `opencode serve`, CLI subprocess fallback.

Transport choice (per call):
  1. OPENCODE_SERVE_URL + OPENCODE_SERVE_PASSWORD set and server healthy -> HTTP
  2. otherwise (or on HTTP failure with OPENCODE_FALLBACK=1, default) -> `opencode run` CLI
Sessions are bound to the workdir via session `location.directory`; a session
whose stored location differs from the requested workdir is recreated (heals
sessions poisoned by the pre-PWD-fix era).
"""
import json as _json
import os
import shutil
import subprocess
import time

import requests

_health = {"ok": None, "ts": 0.0}


def _serve_cfg():
    url = (os.environ.get("OPENCODE_SERVE_URL") or "").rstrip("/")
    pw = os.environ.get("OPENCODE_SERVE_PASSWORD") or ""
    return (url, pw) if url and pw else (None, None)


def _serve_up(timeout=3):
    cfg = _serve_cfg()
    if not cfg[0]:
        return None
    now = time.time()
    if _health["ok"] and now - _health["ts"] < 30:
        return cfg
    try:
        r = requests.get(cfg[0] + "/api/info", auth=("opencode", cfg[1]), timeout=timeout)
        _health.update(ok=(r.status_code == 200), ts=now)
    except Exception:
        _health.update(ok=False, ts=now)
    return cfg if _health["ok"] else None


def abort_session(sid: str) -> bool:
    """Delete (abort) a running serve session; the poll loops then error out
    and the caller unwinds. Used by operator-initiated task cancellation."""
    url, pw = _serve_cfg()
    try:
        r = requests.delete(url + f"/api/session/{sid}",
                            auth=("opencode", pw), timeout=15)
        return r.status_code < 400
    except Exception:
        return False


def session_progress(sid: str):
    """(steps_count, last_step) of a serve session; (None, '') if unreachable.

    steps_count is how many tool calls the agent has made, last_step a short
    description of the newest one. This is what lets a caller tell a slow build
    from a wedged one without touching the workspace; (None, '') means 'no
    serve' (CLI fallback) and the caller falls back to file mtimes.
    """
    url, pw = _serve_cfg()
    if not url:
        return None, ""
    try:
        msgs = requests.get(url + f"/api/session/{sid}/message",
                            auth=("opencode", pw),
                            timeout=15).json().get("data", [])
    except Exception:
        return None, ""
    steps, last = 0, ""
    for m in msgs:
        for c in (m.get("content") or []):
            if c.get("type") != "tool":
                continue
            steps += 1
            inp = c.get("input") or {}
            arg = str(inp.get("path") or inp.get("command")
                     or inp.get("description") or "")[:60]
            name = str(c.get("tool") or c.get("name") or "?")
            last = f"{name}: {arg}".strip(": ")
    return steps, last[:120]


# A reasoning turn can end with no text part at all (the reasoning ate the output
# budget) or with a failed provider outcome, while the serve session stays alive
# and holds every step of the work done so far. Returning an error in those cases
# sends the caller into the CLI fallback: a blind full restart with no step
# streaming. So retry inside the same session first.
FOLLOWUP_NO_TEXT = ("Твой последний ход не завершился текстовым отчётом. "
                    "Продолжай с текущего состояния. Рассуждения не должны "
                    "съедать вывод: если работа закончена — НЕ вызывай "
                    "инструменты, а сразу верни финальный текстовый отчёт "
                    "(JSON-контракт задачи).")
MAX_TEXT_RETRIES = 4


def _content_parts(msg):
    """Content-part types of an assistant message, e.g. ['reasoning']."""
    return [c.get("type") or "?" for c in ((msg or {}).get("content") or [])]


def _msg_count(url, auth, sid):
    """Current message count of a session, or -1 when it cannot be read."""
    try:
        return len(requests.get(url + f"/api/session/{sid}/message",
                                auth=auth, timeout=15).json().get("data", []))
    except Exception:
        return -1


def _poll_turn(url, auth, sid, pre_n, prompt_ts, deadline, timeout):
    """Poll one prompt turn of a live session until it goes idle.

    Returns (status, payload):
      ("text", text)       - the turn ended with a text report
      ("incomplete", info) - outcome != succeeded or no text part; the session
                             is alive and a follow-up prompt may rescue it
      ("error", err)       - the assistant message carries a provider error
      ("dead", err)        - transport death: session gone or poll timeout
    """
    last_n, stalled = -1, 0
    while time.time() < deadline:
        time.sleep(5)
        try:
            msgs = requests.get(url + f"/api/session/{sid}/message",
                                auth=auth, timeout=15).json().get("data", [])
        except Exception:
            continue
        # stall guard: session vanished from active list and no new messages
        if len(msgs) == last_n:
            stalled += 1
            if stalled >= 24:  # ~2 min without progress
                try:
                    act = requests.get(url + "/api/session/active", auth=auth,
                                       timeout=10).json().get("data", {})
                    if sid not in act:
                        return "dead", "session died (not active, no new messages)"
                except Exception:
                    pass
        else:
            stalled = 0
        last_n = len(msgs)
        fresh = [m for m in msgs if (m.get("time") or {}).get("created", 0) >= prompt_ts]
        if len(msgs) <= pre_n and not fresh:
            continue
        idles = [m for m in fresh if m.get("type") == "idle"]
        if not idles:
            continue
        outcome = idles[-1].get("outcome")
        asst = [m for m in fresh if m.get("type") == "assistant"]
        if outcome != "succeeded" or not asst:
            return "incomplete", {"outcome": outcome or "unknown",
                                  "parts": _content_parts(asst[-1] if asst else None),
                                  "n": len(msgs)}
        last = asst[-1]
        if last.get("error"):
            return "error", "agent error: " + _json.dumps(last["error"])[:200]
        text = "\n".join(c.get("text", "") for c in last.get("content", [])
                         if c.get("type") == "text").strip()
        if not text:
            return "incomplete", {"outcome": "succeeded",
                                  "parts": _content_parts(last), "n": len(msgs)}
        return "text", text
    return "dead", f"serve timeout after {timeout}s"


def _via_serve(agent, workdir, prompt, session, timeout, model, variant=None):
    """Returns (text, err, transport_dead). transport_dead is True only when the
    HTTP transport itself died (serve unreachable, session gone, poll timeout)
    - the only case the caller may answer with a blind CLI restart.

    variant: named options set of the model in opencode.json (e.g. "low"/"high"
    for hallogen/qwen3.8-next). Mechanism (verified against opencode v2.4.5):
    the serve session-create body carries model.variant; opencode then merges
    the variant's fields into every provider request of that session. The
    variant payload MUST be flat ({"reasoningEffort": "low"}) - @ai-sdk/
    openai-compatible maps a flat reasoningEffort to the top-level
    reasoning_effort body parameter, which the halogen server honours
    (reasoning_effort=none -> 0 reasoning tokens). A nested
    {"settings": {"reasoningEffort": ...}} payload is forwarded as an opaque
    "settings" key and silently dropped by halogen. An existing session keeps
    its variant across re-creates, so resume_build need not repeat it."""
    url, pw = _serve_cfg()
    auth = ("opencode", pw)
    prov, _, mid = (model or os.environ.get("OPENCODE_MODEL",
                    "hallogen/qwen3.8-next")).partition("/")
    sid = session if (session or "").startswith("ses") else \
        "ses-" + "".join(c for c in (session or str(int(time.time()))) if c.isalnum())[:40]
    workdir = os.path.abspath(str(workdir))
    hdr = {"Content-Type": "application/json"}
    model_obj = {"id": mid, "providerID": prov}
    if variant:
        model_obj["variant"] = variant
    body = {"id": sid, "title": agent, "agent": agent,
            "model": model_obj,
            "location": {"directory": workdir}}
    try:
        r = requests.post(url + "/api/session", auth=auth, headers=hdr,
                          timeout=15, data=_json.dumps(body))
        if r.status_code >= 400:
            g = requests.get(url + f"/api/session/{sid}", auth=auth, timeout=10)
            if g.status_code != 200:
                return None, f"session create rc={r.status_code}: {r.text[:150]}", True
            # heal sessions bound to a different directory
            loc = ((g.json().get("data") or {}).get("location") or {}).get("directory")
            if loc and os.path.abspath(loc) != workdir:
                requests.delete(url + f"/api/session/{sid}", auth=auth, timeout=10)
                r = requests.post(url + "/api/session", auth=auth, headers=hdr,
                                  timeout=15, data=_json.dumps(body))
                if r.status_code >= 400:
                    return None, f"session recreate rc={r.status_code}", True
        pre_n = _msg_count(url, auth, sid)
        deadline = time.time() + timeout
        pending = prompt          # text to post at the start of this round
        turn_ts = 0.0             # created-ms floor for "messages of this turn"
        retries = 0
        lost = None               # last "turn ended without a text report"
        while time.time() < deadline:
            if pending is not None:
                turn_ts = time.time() * 1000 - 2000
                r = requests.post(url + f"/api/session/{sid}/prompt", auth=auth,
                                  headers=hdr, timeout=30,
                                  data=_json.dumps({"text": pending}))
                if r.status_code >= 400:
                    return None, f"prompt rc={r.status_code}: {r.text[:150]}", True
                pending = None
            status, payload = _poll_turn(url, auth, sid, pre_n, turn_ts,
                                         deadline, timeout)
            if status == "text":
                return payload, None, False
            if status == "error":
                return None, payload, False
            if status == "dead" and lost is None:
                return None, payload, True
            if status == "incomplete":
                if lost is None:
                    # observability: which parts did the model actually emit
                    # (parts=['reasoning'] = output budget eaten,
                    #  parts=['tool-call'] = it stopped on a tool call)
                    print(f"⚠️ opencode {agent} {sid}: turn ended with no text "
                          f"report (outcome={payload['outcome']}, "
                          f"parts={payload['parts']})", flush=True)
                lost = payload
                if retries >= MAX_TEXT_RETRIES:
                    break
                if _msg_count(url, auth, sid) > payload["n"]:
                    # the agent resumed work on its own: wait it out rather than
                    # making it redo the same steps
                    continue
                retries += 1
                print(f"⚠️ opencode {agent} {sid}: follow-up {retries}/"
                      f"{MAX_TEXT_RETRIES} in the same session", flush=True)
                pending = FOLLOWUP_NO_TEXT
                continue
            break                 # dead after an incomplete turn: report that
        if lost is not None:
            return None, (f"agent finished without a text report "
                          f"(outcome={lost['outcome']}, parts={lost['parts']}, "
                          f"follow-ups={retries})"), False
        return None, f"serve timeout after {timeout}s", True
    except Exception as e:
        return None, f"serve error: {str(e)[:200]}", True


def _via_cli(agent, workdir, prompt, session, timeout, model):
    binary = shutil.which("opencode") or "/root/.opencode/bin/opencode"
    if not os.path.exists(binary):
        return False, "", "opencode binary not found"
    cmd = [binary, "run", "--agent", agent,
           "--model", model or os.environ.get("OPENCODE_MODEL", "hallogen/qwen3.8-next"),
           "--auto", "--format", "json"]
    if session:
        cmd += ["--session", session]
    cmd.append(prompt)
    try:
        env = os.environ.copy()
        env["PWD"] = str(workdir)  # opencode CLI resolves project from $PWD, not getcwd
        p = subprocess.run(cmd, cwd=str(workdir), capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, "", f"opencode {agent} timeout {timeout}s"
    except Exception as e:
        return False, "", f"opencode spawn failed: {e}"
    if p.returncode != 0:
        return False, "", f"opencode rc={p.returncode}: {(p.stderr or p.stdout or '')[-300:]}"
    text = ""
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = _json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "text" and ev.get("part", {}).get("text"):
            text = ev["part"]["text"]
    if not text.strip():
        return False, "", "opencode produced no text output"
    return True, text, ""


def opencode_agent(agent, workdir, prompt, session=None, timeout=420, model=None,
                   variant=None):
    """Run an opencode agent session in workdir. Returns (ok, text, err).
    The err field also records a CLI fallback: the CLI runs in its own child
    serve, so the main serve's SSE stream goes silent and the task looks dead
    in the UI while it is actually working.

    variant: reasoning-effort variant for the session ("low" first build,
    "high" rework - policy lives in vibe_coder.build_project). None leaves
    the session/agent default untouched. On the serve path it rides the
    session-create body (model.variant, see _via_serve); on the CLI fallback
    it rides the documented model#variant suffix (opencode.ai/docs/models)."""
    serve_note = ""
    if _serve_up():
        text, err, dead = _via_serve(agent, workdir, prompt, session, timeout,
                                     model, variant)
        if text is not None:
            return True, text, ""
        if not dead:
            # The serve session is alive and holds the work done so far (empty
            # text / failed outcome after the follow-up retries): restarting
            # through the CLI would throw all of that away.
            return False, "", f"serve: {err}"
        if os.environ.get("OPENCODE_FALLBACK", "1") == "0":
            return False, "", f"serve: {err}"
        # transport died -> CLI fallback below
        serve_note = f"cli-fallback (serve: {str(err)[:120]})"
    else:
        serve_note = "cli (serve not up)"
    cli_model = model or os.environ.get("OPENCODE_MODEL", "hallogen/qwen3.8-next")
    if variant and "#" not in cli_model:
        cli_model = f"{cli_model}#{variant}"
    ok, text, cerr = _via_cli(agent, workdir, prompt, session, timeout, cli_model)
    if serve_note:
        print(f"⚠️ opencode {serve_note} for agent {agent}", flush=True)
        cerr = f"{serve_note}{'; ' + cerr if cerr else ''}"
    return ok, text, cerr


def extract_json(text):
    """First {...} block in text -> dict, or None."""
    s, e = text.find("{"), text.rfind("}")
    if s == -1 or e <= s:
        return None
    try:
        return _json.loads(text[s:e + 1])
    except ValueError:
        return None
