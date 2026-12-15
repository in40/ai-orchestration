"""B1-a acceptance test — two runs, both before the merge (per the verdict):

  run 1: branch WITHOUT B1-a (plain handle_message_sync on the loop) -> RED
  run 2: branch WITH B1-a (asyncio.to_thread)                       -> GREEN

A long synchronous handler must not freeze the HTTP layer: while it sleeps,
GET /health must answer immediately. This is exactly what the liveness
watchdog misread as a hang and killed live builds (task-aichat-v3-001).
"""
import json
import os
import sys
import threading
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp_std_server.transports.streamable_http import StreamableHttpTransport  # noqa: E402

PORT = 4397
URL = f"http://127.0.0.1:{PORT}"


class StubRpc:
    """parse_message/handle_message_sync stand-ins; the sync handler sleeps."""

    def parse_message(self, raw):
        return json.loads(raw)

    def handle_message_sync(self, message):
        time.sleep(2.0)
        class Resp:  # the transport serializes via .to_json()
            def to_json(_):
                return json.dumps({"jsonrpc": "2.0", "id": 1,
                                   "result": {"ok": True}})
        return Resp()


def test_health_alive_during_long_sync_call():
    t = StreamableHttpTransport(StubRpc(), host="127.0.0.1", port=PORT)
    t.start(lambda msg: None)
    for _ in range(50):  # wait for uvicorn
        try:
            requests.get(URL + "/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        raise AssertionError("transport did not come up")

    call_done = []

    def long_call():
        try:
            r = requests.post(URL + "/mcp", timeout=10, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "sleepy", "arguments": {}}})
            call_done.append(r.status_code)
        except Exception as e:
            call_done.append(repr(e))

    th = threading.Thread(target=long_call)
    th.start()
    time.sleep(0.4)  # the sync handler is now mid-sleep
    t0 = time.time()
    try:
        r = requests.get(URL + "/health", timeout=1.0)
        elapsed = time.time() - t0
        ok = r.status_code == 200 and elapsed < 1.0
    except Exception:
        ok = False
    th.join(timeout=10)
    # the long call's own result must survive intact (not just "loop alive")
    assert ok, "event loop was blocked by the sync handler — B1-a missing"
    assert call_done and call_done[0] == 200, f"long call result lost: {call_done}"
