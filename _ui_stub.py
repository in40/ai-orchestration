"""Throwaway visual-check server (deleted after the screenshot self-check):
serves the built SPA and answers the API calls the bell makes with canned
payloads - no postgres, no IT Lead service."""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

DIST = sys.argv[1]
PORT = int(sys.argv[2])

ENV_PROPOSAL = {
    "task_id": "task-1796306285155", "title": "flux2 image studio",
    "id": "env_proposal-2f1c9a7b3d40", "type": "env_proposal",
    "product": "flux2-image-studio",
    "text": "Продукту «flux2-image-studio» для запуска нужны переменные",
    "lines": [
        "FLUX2_BASE_URL=http://10.0.0.5:8081 (источник: платформа .env: адрес "
        "провайдера LLM_PROVIDER_URL (*_BASE_URL на порт 8081))",
        "SHOTS_DIR=/var/www/shots (источник: код продукта: main.py:11)",
        "нужно значение FLUX2_API_KEY, источник: код продукта: main.py:7 "
        "(дефолт отсутствует), впишите в .env вручную",
    ],
    "values": {"FLUX2_BASE_URL": "http://10.0.0.5:8081",
               "SHOTS_DIR": "/var/www/shots"},
    "options": ["применить всё", "применить, но <VAR>=другое", "отклонить"],
    "created_at": 1796306285.0,
}

ANY = {"env_proposals": [ENV_PROPOSAL], "success": True}
LISTS = {"/api/tasks": [], "/api/planner/agents": [], "/api/agents": [],
         "/api/deployments": []}
OBJECTS = {"/api/retro/latest": {"digest": None},
           "/api/retro/proposals": {"proposals": []},
           "/api/selffix": {"items": []},
           "/api/pipeline/alerts": {"alerts": []},
           "/api/clarifications/pending": {
               "success": True, "clarifications": [], "notifications": [],
               "env_proposals": [ENV_PROPOSAL]}}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            if path in LISTS:
                payload = LISTS[path]
            elif path in OBJECTS:
                payload = OBJECTS[path]
            else:
                payload = ANY
            self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return
        if path in ("/", ""):
            path = "/index.html"
        full = os.path.join(DIST, path.lstrip("/"))
        if not os.path.isfile(full):
            self._send(b'{"error":"not found"}')
            return
        ctype = ("text/html" if full.endswith(".html")
                 else "application/javascript" if full.endswith(".js")
                 else "text/css" if full.endswith(".css") else "application/octet-stream")
        with open(full, "rb") as f:
            self._send(f.read(), ctype)


HTTPServer(("127.0.0.1", PORT), H).serve_forever()
