"""An edge mind's configuration routes take the gateway's credential and the
mind's own key, and no one else's (feature 834, requirements 23, 25, 26; B6).

The mind's real `_authorize_admin` runs through real routes. A stand-in gateway
listens on COMMS_URL only to prove it is never called.
"""
import importlib
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("MIND_ID", "ada")
os.environ.setdefault("MIND_NAME", "example")
os.environ.setdefault("CLAUDE_CONFIG_DIR", tempfile.mkdtemp(prefix="config-guard-test-"))

import mind_key  # noqa: E402

OWN = "ada-own-key-for-tests"  # secret-guard: allow
GATEWAY = mind_key.gateway_credential(OWN)
PERSON, OPERATOR = "a-persons-key-for-tests", "an-operator-minds-key-for-tests"  # secret-guard: allow

#: Every config route the guard covers, as (method, path).
ROUTES = [("GET", "/host"), ("GET", "/models"), ("GET", "/runtime/settings"),
          ("GET", "/skills"), ("GET", "/files/workspace"), ("GET", "/symbols/roots"),
          ("GET", "/surface-token"), ("GET", "/github-token"), ("GET", "/runtime"),
          ("PUT", "/files/workspace/content"), ("PUT", "/surface-token"),
          ("PUT", "/github-token"), ("PATCH", "/runtime"), ("PATCH", "/runtime/settings"),
          ("POST", "/skills/x/install"), ("DELETE", "/skills/x"), ("GET", "/symbols")]


class Gateway(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        Gateway.calls.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"owned": true}')

    do_GET = do_POST

    def log_message(self, *args):
        pass


@pytest.fixture()
def client(monkeypatch, tmp_path):
    server = HTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Gateway.calls = []
    monkeypatch.setenv("MIND_ID", "ada")
    monkeypatch.setenv("MIND_NAME", "ada")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("MIND_KEY", OWN)
    monkeypatch.delenv("MIND_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("COMMS_URL", f"http://127.0.0.1:{server.server_port}")
    with patch.dict("sys.modules", {"minds.ada.implementation": MagicMock()}):
        with patch("mind_server._setup_config_dir"):
            import mind_server

            importlib.reload(mind_server)
            mind_server.impl = sys.modules["minds.ada.implementation"]
            mind_server._ADAPTERS[mind_server._DEFAULT_HARNESS] = mind_server.impl
            try:
                yield TestClient(mind_server.app, raise_server_exceptions=False), monkeypatch
            finally:
                server.shutdown()


def _status(client, key, method="GET", path="/host"):
    http, _ = client
    return http.request(method, path, headers={"Authorization": f"Bearer {key}"}).status_code


@pytest.mark.parametrize("method,path", ROUTES)
def test_a_persons_or_operators_key_sent_straight_to_the_mind_is_401_and_nobody_is_asked(
    client, method, path
):
    assert _status(client, PERSON, method, path) == 401
    assert _status(client, OPERATOR, method, path) == 401
    assert client[0].request(method, path).status_code == 401
    assert Gateway.calls == []


@pytest.mark.parametrize("method,path", ROUTES)
def test_the_gateways_credential_and_the_minds_own_key_are_taken(client, method, path):
    assert _status(client, GATEWAY, method, path) not in (401, 503)
    assert _status(client, OWN, method, path) not in (401, 503)
    assert Gateway.calls == []


def test_a_keyless_mind_has_no_gateway_credential_and_refuses_everyone(client):
    _, monkeypatch = client
    monkeypatch.delenv("MIND_KEY")
    monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("MIND_KEY_FILE", raising=False)

    assert _status(client, GATEWAY) == 503
    assert _status(client, PERSON) == 503
    assert Gateway.calls == []


def test_a_key_replaced_in_the_minds_key_file_is_the_key_it_accepts_on_the_next_request(client, tmp_path):
    """Requirement 21: the mind reads its key file at each request, so a
    replaced key opens it and the old one stops, with no restart. Placed the
    way a person places it: written beside, renamed over."""
    _, monkeypatch = client
    monkeypatch.delenv("MIND_KEY")
    key_file = tmp_path / "key"
    new = "ada-replaced-key-for-tests"  # secret-guard: allow
    monkeypatch.setenv("MIND_KEY_FILE", str(key_file))

    def place(text):
        temporary = tmp_path / ".key.tmp"
        temporary.write_text(text + "\n")
        os.replace(temporary, key_file)

    place(OWN)
    assert _status(client, OWN) == 200
    place(new)

    assert _status(client, new) == 200
    assert _status(client, OWN) == 401
    # What the gateway shows follows the key: the old value stops, the new works.
    assert _status(client, mind_key.gateway_credential(new)) == 200
    assert _status(client, GATEWAY) == 401
    # A half-written or garbled file never replaces the key in use.
    place("garbled value")
    assert _status(client, new) == 200
