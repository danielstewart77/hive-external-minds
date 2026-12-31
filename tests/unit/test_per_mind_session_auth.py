"""What the gateway shows this mind, and the session routes it guards.

hive-comms presents, on every call it makes here, a value made from this mind's
one key (feature 834, story 902): the mind works out the same value from the key
it holds and compares. Nothing else is stored on this host: no second secret
file, no MIND_SESSION_TOKEN.
"""

import sys
import importlib
import os
import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import mind_key
import runtime_config

from tests.conftest import answer_listing

MIND_KEY = "ada-one-key-for-tests-0001"  # secret-guard: allow
OTHER_KEY = "bob-one-key-for-tests-0002"  # secret-guard: allow

RUNTIME = """\
name: ada
mind_id: 565e5a66-d20c-4266-872a-3268c4c894fc
harness: claude_cli
provider: anthropic
default_model: sonnet
gateway_url: http://ada:8420
surfaces:
  - telegram
"""


@pytest.fixture()
def mind_dir(tmp_path, monkeypatch):
    directory = tmp_path / "minds" / "ada"
    directory.mkdir(parents=True)
    (directory / "runtime.yaml").write_text(RUNTIME)
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
    monkeypatch.delenv("MIND_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("MIND_KEY_FILE", raising=False)
    monkeypatch.setenv("MIND_KEY", MIND_KEY)
    return directory


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw, "path": "/sessions"})


# ---------------------------------------------------------------------------
# B13 — what the gateway shows a mind is made from the mind's one key
# ---------------------------------------------------------------------------
class TestWhatTheGatewayShowsIsMadeFromTheKey:
    def test_the_value_is_made_from_the_minds_key_and_is_not_the_key(self, mind_dir):
        import hashlib

        value = runtime_config.session_token("ada")
        assert value == mind_key.gateway_credential(MIND_KEY)
        assert MIND_KEY not in value
        assert value != hashlib.sha256(MIND_KEY.encode()).hexdigest()
        assert value != mind_key.gateway_credential(OTHER_KEY)

    def test_the_value_made_from_this_minds_key_is_accepted_and_another_minds_is_not(
        self, mind_dir, server
    ):
        mine = {"Authorization": f"Bearer {mind_key.gateway_credential(MIND_KEY)}"}
        other = {"Authorization": f"Bearer {mind_key.gateway_credential(OTHER_KEY)}"}
        assert server._authorize_session(_request(mine)) is None
        denied = server._authorize_session(_request(other))
        assert denied is not None and denied.status_code == 401

    def test_after_the_key_is_replaced_the_old_value_is_refused(
        self, mind_dir, server, tmp_path, monkeypatch
    ):
        key_file = tmp_path / "key"
        key_file.write_text(MIND_KEY + "\n")
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.setenv("MIND_KEY_FILE", str(key_file))
        old = {"Authorization": f"Bearer {mind_key.gateway_credential(MIND_KEY)}"}
        assert server._authorize_session(_request(old)) is None

        placed = tmp_path / "key.new"
        placed.write_text(OTHER_KEY + "\n")
        os.replace(placed, key_file)

        denied = server._authorize_session(_request(old))
        assert denied is not None and denied.status_code == 401
        new = {"Authorization": f"Bearer {mind_key.gateway_credential(OTHER_KEY)}"}
        assert server._authorize_session(_request(new)) is None

    def test_no_file_is_made_and_an_env_value_is_not_read(self, mind_dir, monkeypatch):
        monkeypatch.setenv("MIND_SESSION_TOKEN", "injected-by-an-old-install")
        runtime_config.session_token("ada")
        assert not (mind_dir / "session_token").exists()
        assert runtime_config.session_token("ada") == mind_key.gateway_credential(MIND_KEY)

    def test_an_old_file_is_deleted_when_the_mind_runs_on_its_key_and_never_read(self, mind_dir):
        old = mind_dir / "session_token"
        old.write_text("the-old-second-secret\n")
        assert runtime_config.session_token("ada") != "the-old-second-secret"
        assert runtime_config.retire_session_token_file("ada") is True
        assert not old.exists()

    def test_a_mind_with_no_key_leaves_the_old_file_and_has_no_value(self, mind_dir, monkeypatch):
        monkeypatch.delenv("MIND_KEY")
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
        old = mind_dir / "session_token"
        old.write_text("the-old-second-secret\n")
        assert runtime_config.retire_session_token_file("ada") is False
        assert old.exists()
        assert runtime_config.session_token("ada") == ""


class TestTheTokenIsNotServed:
    def test_the_runtime_view_does_not_carry_it(self, mind_dir):
        token = runtime_config.session_token("ada")
        view = runtime_config.public_runtime("ada")
        assert "session_token" not in view
        assert token not in str(view)

    def test_the_registration_payload_carries_no_secret(self, mind_dir):
        payload = runtime_config.registration_payload("ada")
        assert "session_token" not in payload
        assert MIND_KEY not in str(payload)
        assert mind_key.gateway_credential(MIND_KEY) not in str(payload)


# ---------------------------------------------------------------------------
# The server that enforces it
# ---------------------------------------------------------------------------
@pytest.fixture()
def server(mind_dir, monkeypatch, tmp_path):
    monkeypatch.setenv("MIND_ID", "565e5a66-d20c-4266-872a-3268c4c894fc")
    monkeypatch.setenv("MIND_NAME", "ada")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("MIND_KEY", MIND_KEY)
    with patch.dict("sys.modules", {"minds.ada.implementation": MagicMock()}):
        with patch("mind_server._setup_config_dir"):
            import mind_server
            importlib.reload(mind_server)
            # The default harness's adapter, stubbed for this route's tests.
            mind_server.impl = sys.modules["minds.ada.implementation"]
            mind_server._ADAPTERS[mind_server._DEFAULT_HARNESS] = mind_server.impl
            yield mind_server


@pytest.fixture()
def client(server):
    return TestClient(server.app, raise_server_exceptions=False)


@pytest.fixture()
def token(mind_dir):
    return runtime_config.session_token("ada")


# ---------------------------------------------------------------------------
# R6 / R7 / R8 — what the guard admits
# ---------------------------------------------------------------------------
class TestTheSessionGuard:
    def test_the_right_token_is_admitted(self, server, token):
        headers = {"Authorization": f"Bearer {token}"}
        assert server._authorize_session(_request(headers)) is None

    def test_no_credential_is_refused(self, server, token):
        denied = server._authorize_session(_request())
        assert isinstance(denied, JSONResponse)
        assert denied.status_code == 401

    def test_the_wrong_credential_is_refused(self, server, token):
        headers = {"Authorization": "Bearer not-this-mind's-token"}
        denied = server._authorize_session(_request(headers))
        assert denied is not None
        assert denied.status_code == 401

    def test_the_minds_own_key_also_opens_a_session_route(self, server, token):
        headers = {"Authorization": f"Bearer {MIND_KEY}"}
        assert server._authorize_session(_request(headers)) is None

    def test_a_non_credential_subprotocol_is_the_one_echoed_back(self, server):
        """Whatever is echoed lands in the response headers and the proxy's
        logs, so a client offering its credential alongside a plain protocol
        gets the plain one back."""
        request = _request({"Sec-WebSocket-Protocol": "bearer.sekrit, hive.terminal"})
        assert server._negotiated_protocol(request) == "hive.terminal"

    def test_a_client_offering_only_its_credential_still_gets_a_handshake(
        self, server
    ):
        """A usable terminal beats a tidy log."""
        request = _request({"Sec-WebSocket-Protocol": "bearer.sekrit"})
        assert server._negotiated_protocol(request) == "bearer.sekrit"

    def test_a_client_offering_nothing_negotiates_nothing(self, server):
        assert server._negotiated_protocol(_request()) is None

    def test_a_subprotocol_credential_is_admitted(self, server, token):
        """A browser attaching directly cannot set a header."""
        headers = {"Sec-WebSocket-Protocol": f"bearer.{token}"}
        assert server._authorize_session(_request(headers)) is None

    def test_a_bare_subprotocol_credential_is_admitted(self, server, token):
        """The other minds in the hive accept the bare form; a console that
        works against one must work against all of them."""
        headers = {"Sec-WebSocket-Protocol": token}
        assert server._authorize_session(_request(headers)) is None

    def test_a_mind_with_no_key_refuses_rather_than_opens(self, server, monkeypatch):
        """Serving open here would answer every caller on the LAN."""
        monkeypatch.delenv("MIND_KEY")
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
        denied = server._authorize_session(_request())
        assert denied is not None
        assert denied.status_code == 503

    def test_a_non_ascii_credential_is_refused_rather_than_raising(
        self, server, token
    ):
        """On `str`, compare_digest raises TypeError — a 500 where a 401
        belongs, and on the WS handshake the gateway reads that as
        \"this mind has no terminal route\"."""
        denied = server._authorize_session(
            _request({"Authorization": "Bearer \u00fc\u00e9"})
        )
        assert denied is not None
        assert denied.status_code == 401


class TestTheGuardOnRealRoutes:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("get", "/sessions"),
            ("post", "/sessions"),
            ("post", "/sessions/abc/message"),
            ("post", "/sessions/abc/interrupt"),
            ("post", "/sessions/abc/release"),
            ("post", "/sessions/abc/rotate-pty"),
            ("delete", "/sessions/abc"),
        ],
    )
    def test_every_session_route_refuses_an_unauthenticated_caller(
        self, client, token, method, path
    ):
        assert getattr(client, method)(path).status_code == 401

    def test_a_host_header_cannot_move_a_route_out_of_the_guard_s_view(
        self, client, token
    ):
        """Starlette builds `request.url` from the Host header, so a Host
        carrying a \"/\" or \"#\" used to hide the path from the guard while
        the router still matched it."""
        for host in ("mind.test/", "mind.test#", "mind.test?x"):
            response = client.get("/sessions", headers={"Host": host})
            assert response.status_code == 401, host

    def test_the_listing_answers_the_mind_s_own_token(self, client, token):
        response = client.get(
            "/sessions", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200

    def test_a_terminal_attach_without_a_credential_is_refused(self, client, token):
        """401, not the 403 a pre-accept close would send — which is also what
        a mind with no terminal route at all answers."""
        from starlette.testclient import WebSocketDenialResponse

        with pytest.raises(WebSocketDenialResponse) as refused:
            with client.websocket_connect(
                "/sessions/abc/attach-pty?resume_sid=conv-1&model=sonnet"
            ):
                pass
        assert refused.value.status_code == 401

    def test_a_terminal_attach_with_the_token_is_admitted(self, client, token):
        """Admitted past the guard — the spawn beyond it is stubbed, so what
        this proves is that the credential is not what stops it."""
        from starlette.testclient import WebSocketDenialResponse

        with pytest.raises(Exception) as stopped:
            with client.websocket_connect(
                "/sessions/abc/attach-pty?resume_sid=conv-1&model=sonnet",
                headers={"Authorization": f"Bearer {token}"},
            ) as socket:
                socket.receive_bytes()
        # Narrow: a bare `except Exception: pass` here passes even against a
        # guard that refuses every caller, which is the opposite of the claim
        # in this test's name.
        assert not isinstance(stopped.value, WebSocketDenialResponse), (
            "the mind's own token was refused by the guard"
        )


# ---------------------------------------------------------------------------
# R10 — the config surface is separate in both directions
# ---------------------------------------------------------------------------
class TestTheConfigSurfaceIsSeparate:
    def test_the_session_token_is_the_gateways_delivery_and_unlocks_the_config_routes(
        self, client, token, monkeypatch
    ):
        # Feature 834: the gateway's credential is accepted on config routes.
        answer_listing(monkeypatch, [{"id": "opus", "context_window": 200_000}])
        response = client.patch(
            "/runtime",
            json={"default_model": "opus"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200

    def test_the_minds_own_key_still_writes_the_config(self, client, token, monkeypatch):
        answer_listing(monkeypatch, [{"id": "opus", "context_window": 200_000}])
        response = client.patch(
            "/runtime",
            json={"default_model": "opus"},
            headers={"Authorization": f"Bearer {MIND_KEY}"},
        )
        assert response.status_code == 200

    def test_the_session_token_opens_the_configuration_read_and_nothing_else_does(
        self, client, token
    ):
        opened = client.get("/runtime", headers={"Authorization": f"Bearer {token}"})
        assert opened.status_code == 200
        assert client.get("/runtime").status_code == 401
        other = client.get("/runtime", headers={"Authorization": "Bearer a-persons-key"})
        assert other.status_code == 401


# ---------------------------------------------------------------------------
# R9 — refusing a terminal attach says which kind of no it is
# ---------------------------------------------------------------------------
class TestRefusingAWebsocket:
    async def test_a_denial_response_is_preferred(self, server):
        sent = []

        class Socket:
            async def send_denial_response(self, response):
                sent.append(response)

        denial = JSONResponse({"error": "unauthorized"}, status_code=401)
        await server._refuse_session_websocket(Socket(), denial)
        assert sent == [denial]

    async def test_a_server_without_the_extension_falls_back_to_a_close(self, server):
        closed = {}

        class Socket:
            async def send_denial_response(self, response):
                raise RuntimeError("extension unsupported")

            async def close(self, code, reason):
                closed.update(code=code, reason=reason)

        await server._refuse_session_websocket(
            Socket(), JSONResponse({}, status_code=401)
        )
        assert closed["code"] == 4401
