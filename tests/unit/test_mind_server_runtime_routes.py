"""GET/PATCH /runtime and boot-time broker self-registration.

The console configures every mind the same way — over HTTP against these
routes — whether the mind runs in this stack or on someone else's laptop.
"""

import sys
import importlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.conftest import answer_listing, session_auth

import runtime_config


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
def mind_files(tmp_path, monkeypatch):
    mind_dir = tmp_path / "minds" / "ada"
    mind_dir.mkdir(parents=True)
    (mind_dir / "runtime.yaml").write_text(RUNTIME)
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
    return mind_dir / "runtime.yaml"


@pytest.fixture()
def server(mind_files, monkeypatch, tmp_path):
    monkeypatch.setenv("MIND_ID", "565e5a66-d20c-4266-872a-3268c4c894fc")
    monkeypatch.setenv("MIND_NAME", "ada")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("MIND_KEY", "s3cret")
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


class TestGetRuntime:
    def test_reports_the_configuration(self, client):
        body = client.get(
            "/runtime", headers={"Authorization": "Bearer s3cret"}
        ).json()["configuration"]
        assert body["default_model"] == "sonnet"
        assert body["harness"] == "claude_cli"
        assert body["provider"] == "anthropic"

    def test_an_unauthenticated_read_is_refused(self, client):
        """This read served open under a comment claiming it was guarded, so
        every field the allowlist admits was readable from the LAN."""
        assert client.get("/runtime").status_code == 401

    def test_the_admin_credential_reads_it(self, client):
        response = client.get(
            "/runtime", headers={"Authorization": "Bearer s3cret"}
        )
        assert response.status_code == 200
        assert "configuration" in response.json()


class TestPatchRuntime:
    def test_writes_the_provider_the_console_chose(self, client, mind_files, monkeypatch):
        """The route, not just the writer underneath it.

        The console picks a provider and a model together, and a route that
        accepted the provider and dropped it would leave this mind pointed at
        an upstream that does not host its model — with the reply still saying
        saved.
        """
        answer_listing(monkeypatch, [{"id": "qwen35-131k", "context_window": 131_072}])
        response = client.patch(
            "/runtime",
            json={"default_model": "qwen35-131k", "provider": "ollama"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        written = mind_files.read_text()
        assert "provider: ollama" in written
        assert "default_model: qwen35-131k" in written

    def test_writes_the_model_to_disk(self, client, mind_files, monkeypatch):
        answer_listing(monkeypatch, [{"id": "opus", "context_window": 200_000}])
        response = client.patch(
            "/runtime",
            json={"default_model": "opus"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        assert response.json()["configuration"]["default_model"] == "opus"
        assert "default_model: opus" in mind_files.read_text()

    def test_a_model_whose_window_cannot_be_read_writes_nothing(
        self, client, mind_files, monkeypatch
    ):
        """A window the proxy did not give is refused, never written as zero.

        Zero is no window rather than a small one, and the previous model's
        figure left beside the new model is a threshold sized for room the
        conversation does not have. Either way the next conversation rotates
        at the wrong point, so the save is refused whole.
        """
        answer_listing(monkeypatch, [{"id": "opus"}])
        before = mind_files.read_text()

        response = client.patch(
            "/runtime",
            json={"default_model": "opus"},
            headers={"Authorization": "Bearer s3cret"},
        )

        assert response.status_code == 502
        assert mind_files.read_text() == before

    def test_rejects_a_missing_token(self, client, mind_files):
        response = client.patch("/runtime", json={"default_model": "opus"})
        assert response.status_code == 401
        assert "default_model: sonnet" in mind_files.read_text()

    def test_rejects_a_wrong_token(self, client, mind_files):
        response = client.patch(
            "/runtime",
            json={"default_model": "opus"},
            headers={"Authorization": "Bearer wrong"},
        )
        assert response.status_code == 401
        assert "default_model: sonnet" in mind_files.read_text()

    def test_refuses_rather_than_opens_when_no_token_is_configured(
        self, client, mind_files, monkeypatch
    ):
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
        response = client.patch("/runtime", json={"default_model": "opus"})
        assert response.status_code == 503
        assert "default_model: sonnet" in mind_files.read_text()

    def test_rejects_a_bad_model_name(self, client, mind_files):
        response = client.patch(
            "/runtime",
            json={"default_model": "opus; rm -rf /"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 400
        assert "default_model: sonnet" in mind_files.read_text()

    def test_writes_the_voice_and_its_engine_without_a_model(
        self, client, mind_files
    ):
        """The route, not just the writer underneath it.

        An edge mind used to refuse every body that named no model, so the
        console's Save voice could not land on a bare-metal or Windows mind at
        all — the panel reported success for a write the mind had rejected.
        """
        response = client.patch(
            "/runtime",
            json={"voice_engine": "chatterbox", "voice": "_dramitac_mono_voice_ref.wav"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        written = mind_files.read_text()
        assert "voice_engine: chatterbox" in written
        assert "voice: _dramitac_mono_voice_ref.wav" in written
        # The model it already had is untouched, and no window was invented
        # for a model nobody changed.
        assert "default_model: sonnet" in written
        assert "model_context_window" not in written

    def test_rejects_a_provider_with_no_model(self, client, mind_files):
        """The two travel together even though each field is optional.

        A provider alone leaves the mind on an upstream that does not host
        its model, which is the state this route's one-write rule exists to
        prevent.
        """
        response = client.patch(
            "/runtime",
            json={"provider": "ollama"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 400
        assert "provider: anthropic" in mind_files.read_text()

    def test_rejects_an_empty_model(self, client):
        response = client.patch(
            "/runtime", json={}, headers={"Authorization": "Bearer s3cret"}
        )
        assert response.status_code == 400


class TestBrokerSelfRegistration:
    async def test_posts_runtime_yaml_to_the_broker(self, server, monkeypatch):
        monkeypatch.setenv("COMMS_URL", "http://comms:8426")
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-own")
        posted = {}

        class _Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, json, headers, timeout, **kwargs):
                posted.update(url=url, payload=json, headers=headers)
                return _Response()

        with patch("aiohttp.ClientSession", _Session):
            await server._register_with_broker()

        assert posted["url"] == "http://comms:8426/broker/minds"
        assert posted["headers"]["Authorization"] == "Bearer skippys-own"
        # Nothing secret rides in it (``test_per_mind_session_auth.py``).
        payload = posted["payload"]
        assert payload == {
            "mind_id": "565e5a66-d20c-4266-872a-3268c4c894fc",
            "name": "ada",
            "gateway_url": "http://ada:8420",
            "model": "sonnet",
            "harness": "claude_cli",
        }

    async def test_a_refused_key_is_logged_once_and_not_retried(
        self, server, monkeypatch, caplog
    ):
        monkeypatch.setenv("COMMS_URL", "http://comms:8426")
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-own")
        monkeypatch.setenv("COMMS_ADMIN_BEARER_TOKEN", "an-admin-value")
        sent = []

        class _Response:
            status = 401

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, json, headers, timeout, **kwargs):
                sent.append(headers["Authorization"])
                return _Response()

        with caplog.at_level("WARNING"), patch("aiohttp.ClientSession", _Session):
            outcome = await server._register_with_broker()

        assert outcome == "rejected"
        assert sent == ["Bearer skippys-own"]
        refused = [r for r in caplog.records if "this mind's key was refused" in r.getMessage()]
        assert len(refused) == 1
        assert "/broker/minds" in refused[0].getMessage()

    async def test_registers_an_edited_model_after_a_restart(self, server, monkeypatch):
        monkeypatch.setenv("COMMS_URL", "http://comms:8426")
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-own")
        runtime_config.update_runtime_fields("ada", {"default_model": "opus"})
        posted = {}

        class _Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, json, headers, timeout, **kwargs):
                posted.update(payload=json)
                return _Response()

        with patch("aiohttp.ClientSession", _Session):
            await server._register_with_broker()

        assert posted["payload"]["model"] == "opus"

    async def test_unreachable_broker_does_not_stop_the_mind(self, server, monkeypatch):
        monkeypatch.setenv("COMMS_URL", "http://comms:8426")
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-own")

        class _Session:
            async def __aenter__(self):
                raise OSError("connection refused")

            async def __aexit__(self, *exc):
                return False

        with patch("aiohttp.ClientSession", _Session):
            await server._register_with_broker()  # no raise

    async def test_no_comms_configured_is_a_no_op(self, server, monkeypatch):
        monkeypatch.delenv("COMMS_URL", raising=False)
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-own")
        with patch("aiohttp.ClientSession", side_effect=AssertionError("should not connect")):
            await server._register_with_broker()


class TestSpawnRequiresAModel:
    def test_create_session_refuses_a_body_with_no_model(self, client):
        response = client.post(
            "/sessions",
            json={"session_id": "s1", "resume_sid": "c1"},
            headers=session_auth(),
        )
        assert response.status_code == 400
        assert "model" in response.json()["error"]


class _StatusResponse:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _session_returning(statuses):
    """An aiohttp.ClientSession stand-in answering from a status script.

    A status of None raises OSError instead — an unreachable broker. The
    last entry repeats once the script runs out.
    """
    script = list(statuses)
    last = script[-1] if script else 200

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, json, headers, timeout, **kwargs):
            status = script.pop(0) if script else last
            if status is None:
                raise OSError("connection refused")
            return _StatusResponse(status)

    return _Session


class TestRegistrationLoop:
    """One test per shipped requirement; the loop is the boot-race fix."""

    @pytest.fixture(autouse=True)
    def _comms_env(self, monkeypatch):
        monkeypatch.setenv("COMMS_URL", "http://comms:8426")
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-own")

    async def test_registers_once_the_broker_comes_up_without_a_restart(self, server):
        """Req 1: boot wires the loop in; attempts fail while comms is down
        and succeed the moment it returns — waiting retry delays, not a
        restart, in between."""
        import asyncio
        from unittest.mock import AsyncMock

        # The race fix is dead code unless startup actually schedules the
        # loop — deleting the ensure_future line must fail this test.
        scheduled = AsyncMock()
        with patch.object(server, "_registration_loop", scheduled), \
                patch.object(server, "_fetch_secrets_on_startup", AsyncMock()):
            with TestClient(server.app):
                pass
        assert scheduled.called, "startup never starts the registration loop"

        outcomes = []
        sleeps = []
        real = server._register_with_broker

        async def recording_register():
            outcome = await real()
            outcomes.append(outcome)
            return outcome

        async def recording_sleep(seconds):
            sleeps.append(seconds)
            if "registered" in outcomes:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([None, None, 200])), \
                patch.object(server, "_register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await server._registration_loop(sleep=recording_sleep)

        assert outcomes == ["retry", "retry", "registered"]
        # Retry waits between the failures, heartbeat wait after the success
        # — a loop that ignores outcomes sleeps the wrong sequence.
        assert sleeps == [1.0, 2.0, 300.0]

    async def test_retry_delays_grow_and_never_exceed_sixty_seconds(self, server):
        """Req 2: backoff doubles per failure and caps at 60s."""
        import asyncio

        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 9:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([None])):
            with pytest.raises(asyncio.CancelledError):
                await server._registration_loop(sleep=fake_sleep)

        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]

    async def test_a_rejected_registration_keeps_retrying_slowly(
        self, server, caplog
    ):
        """This registration is the only channel by which the gateway learns
        the credential this mind now demands back, so a loop that gave up on a
        4xx would leave the mind refusing every gateway call until somebody
        restarted it. It retries at the heartbeat cadence — slow, and loud
        every time — which is also the only thing that heals a comms bearer
        rotated while the mind was up."""
        import asyncio
        import logging

        caplog.set_level(logging.ERROR)
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([401])):
            with pytest.raises(asyncio.CancelledError):
                await server._registration_loop(sleep=fake_sleep)

        assert sleeps == [300.0, 300.0, 300.0], "a rejection must not back off fast"
        rejected = [r for r in caplog.records if "mind.register.rejected" in r.message]
        assert len(rejected) == 3

    async def test_a_broker_server_error_is_retried(self, server):
        """Req 4: a 5xx is the broker's problem, not the payload's."""
        import asyncio

        outcomes = []
        real = server._register_with_broker

        async def recording_register():
            outcome = await real()
            outcomes.append(outcome)
            return outcome

        sleeps = []

        async def recording_sleep(seconds):
            sleeps.append(seconds)
            if "registered" in outcomes:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([503, 200])), \
                patch.object(server, "_register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await server._registration_loop(sleep=recording_sleep)

        assert outcomes == ["retry", "registered"]
        assert sleeps == [1.0, 300.0]

    async def test_the_heartbeat_reregisters_after_five_minutes(self, server):
        """Req 5: success is followed by another registration a heartbeat later."""
        import asyncio

        registrations = 0
        sleeps = []
        real = server._register_with_broker

        async def recording_register():
            nonlocal registrations
            outcome = await real()
            if outcome == "registered":
                registrations += 1
            return outcome

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if registrations >= 2:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([200])), \
                patch.object(server, "_register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await server._registration_loop(sleep=fake_sleep)

        assert registrations == 2
        assert sleeps[0] == 300.0


def _mind_server():
    """The module the `server` fixture has already imported and configured."""
    return sys.modules["mind_server"]


class TestCommsCredential:
    """Which value this mind presents to the gateway.

    Registration, the carry-forward a terminal is owed and the two terminal
    feeds were admin-only on the gateway, so every mind held a credential
    that opened every other mind's conversations. The gateway now takes a
    mind's own.
    """

    def test_a_mind_presents_its_one_key(self, server, monkeypatch):
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
        monkeypatch.setenv("MIND_KEY", "skippys-own")

        assert _mind_server().comms_credential() == "skippys-own"

    def test_the_old_name_is_read_when_there_is_no_one_key(self, server, monkeypatch):
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "skippys-old")

        assert _mind_server().comms_credential() == "skippys-old"

    def test_a_mind_holding_neither_presents_nothing(self, server, monkeypatch):
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.setenv("COMMS_ADMIN_BEARER_TOKEN", "an-admin-value")

        assert _mind_server().comms_credential() == ""
