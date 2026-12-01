import json
import urllib.request

def call(name, args):
    body = json.dumps({"jsonrpc": "2.0", "id": "t", "method": "tools/call",
                       "params": {"name": name, "arguments": args}}).encode()
    req = urllib.request.Request("http://127.0.0.1:3061/mcp", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())

r = call("get_task_history", {"task_id": "task-1796101430011"})
res = r["result"]["result"]
print("status:", res.get("current_status"), "| updated:", res.get("updated_at"))
for h in res.get("status_history", []):
    print(h.get("datetime"), "|", h.get("status"), "|", str(h.get("reason"))[:120])
for a in res.get("activity", [])[-25:]:
    print("ACT:", json.dumps(a, ensure_ascii=False)[:200])
