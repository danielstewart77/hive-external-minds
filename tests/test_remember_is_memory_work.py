"""The remember skill asks for its classification as memory work (hive feature 1119).

Memory work is served ahead of every other request waiting for the local model
server. The script under test is the tracked file, run for real against a
local HTTP server standing in for the tools service and the memory store.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REMEMBER = Path(__file__).resolve().parents[1] / "specs" / "skills" / "remember" / "remember.sh"


def test_remember_asks_for_its_classification_as_memory_work(tmp_path):
    asked = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.startswith("/ollama/structured"):
                asked.append(json.loads(raw))
            data = json.dumps({"data_class": "current-state", "reason": "r",
                               "action": "discard"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        specs = tmp_path / "project" / "specs" / "data-classes"
        specs.mkdir(parents=True)
        (specs / "current-state.md").write_text("---\nname: current-state\n---\nfacts\n")
        url = f"http://127.0.0.1:{server.server_port}"
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path),
               "HIVE_PROJECT_DIR": str(tmp_path / "project"), "MIND_ID": "m1",
               "MIND_KEY": "a-test-key", "HIVE_TOOLS_URL": url, "LUCENT_URL_SELF": url,
               "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
        subprocess.run(["bash", str(REMEMBER)], input="the hive runs on one host",
                       text=True, env=env, timeout=30, capture_output=True)
    finally:
        server.shutdown()
        server.server_close()

    (body,) = asked
    assert body["memory_work"] is True
