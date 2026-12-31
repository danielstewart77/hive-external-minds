"""GET/PUT /surface-token — the console sets a bot token, and never reads one.

The console cannot write this itself: the token has to land where *this*
mind's surface looks for it, which is its own `.env` on an edge install and a
per-mind keyring key in the containerised stack, and neither is visible from
the console. So the mind writes, exactly as it does for `runtime.yaml`.
"""

import sys
import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import runtime_config
from hive_surfaces import token_store as surface_token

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

GOOD = "1234567890:AAEhsomethingthatlookslikeatokenXYZ123"
ADMIN = {"Authorization": "Bearer s3cret"}


@pytest.fixture()
def server(tmp_path, monkeypatch):
    mind_dir = tmp_path / "minds" / "ada"
    mind_dir.mkdir(parents=True)
    (mind_dir / "runtime.yaml").write_text(RUNTIME)
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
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


class TestSettingIt:
    def test_a_verified_token_is_stored_and_a_restart_is_owed(
        self, client, monkeypatch
    ) -> None:
        """The surface read its token at startup and keeps it until
        restarted, so a reply implying otherwise is a lie the operator acts
        on."""
        replace = AsyncMock(return_value=surface_token.TokenStatus(
            stored=True, accepted=True, bot_username="hivemind_ada_bot", where="env",
        ))
        monkeypatch.setattr(surface_token, "replace", replace)

        response = client.put("/surface-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 200
        body = response.json()
        assert body["saved"] is True
        assert body["bot_username"] == "hivemind_ada_bot"
        assert body["restart_required"] is True
        assert replace.await_args.args[0] == GOOD

    def test_a_refused_token_answers_400_rather_than_401(
        self, client, monkeypatch
    ) -> None:
        """The credential that reached this route was fine. A 401 would send
        the operator off to check the admin token they just used."""
        monkeypatch.setattr(surface_token, "replace", AsyncMock(
            side_effect=surface_token.TokenRefused("Unauthorized"),
        ))

        response = client.put("/surface-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 400
        assert response.json()["stored"] is False
        assert "Unauthorized" in response.json()["error"]

    def test_an_empty_body_is_refused_before_anything_is_attempted(
        self, client, monkeypatch
    ) -> None:
        replace = AsyncMock()
        monkeypatch.setattr(surface_token, "replace", replace)

        response = client.put("/surface-token", json={}, headers=ADMIN)

        assert response.status_code == 400
        replace.assert_not_awaited()

    def test_a_missing_admin_token_cannot_set_one(self, client, monkeypatch) -> None:
        replace = AsyncMock()
        monkeypatch.setattr(surface_token, "replace", replace)

        assert client.put("/surface-token", json={"token": GOOD}).status_code == 401
        replace.assert_not_awaited()

    def test_a_mind_with_no_admin_token_configured_refuses_rather_than_opens(
        self, client, monkeypatch
    ) -> None:
        """503, like every other write route on a mind: an unconfigured guard
        is not an absent one."""
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)

        response = client.put("/surface-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 503


class TestReadingIt:
    def test_the_state_is_reported_without_the_token(
        self, client, monkeypatch
    ) -> None:
        monkeypatch.setattr(surface_token, "status", AsyncMock(
            return_value=surface_token.TokenStatus(
                stored=True, accepted=True,
                bot_username="hivemind_ada_bot", where="keyring:ADA_TELEGRAM_BOT_TOKEN",
            ),
        ))

        response = client.get("/surface-token", headers=ADMIN)

        assert response.status_code == 200
        assert GOOD not in response.text
        assert response.json()["bot_username"] == "hivemind_ada_bot"
        assert response.json()["where"] == "keyring:ADA_TELEGRAM_BOT_TOKEN"

    def test_absent_and_rejected_are_distinguishable_to_the_console(
        self, client, monkeypatch
    ) -> None:
        monkeypatch.setattr(surface_token, "status", AsyncMock(
            return_value=surface_token.TokenStatus(
                stored=True, accepted=False, where="env", detail="Unauthorized",
            ),
        ))
        rejected = client.get("/surface-token", headers=ADMIN).json()

        monkeypatch.setattr(surface_token, "status", AsyncMock(
            return_value=surface_token.TokenStatus(
                stored=False, accepted=None, where="env",
            ),
        ))
        absent = client.get("/surface-token", headers=ADMIN).json()

        assert (rejected["stored"], rejected["accepted"]) == (True, False)
        assert (absent["stored"], absent["accepted"]) == (False, None)

    def test_the_read_is_guarded_too(self, client, monkeypatch) -> None:
        """It names the bot a mind authenticates as, on a LAN-reachable
        port."""
        status = AsyncMock()
        monkeypatch.setattr(surface_token, "status", status)

        assert client.get("/surface-token").status_code == 401
        status.assert_not_awaited()


class TestWhichSurface:
    """One mind can hold both bots, so the route has to be told which."""

    def test_the_named_surface_is_the_one_asked_about(self, client, monkeypatch):
        asked: list = []

        async def _status(session=None, surface="telegram"):
            asked.append(surface)
            return surface_token.TokenStatus(
                stored=True, accepted=True, bot_username=f"{surface}-bot", where="env"
            )

        monkeypatch.setattr(surface_token, "status", _status)

        body = client.get("/surface-token?surface=discord", headers=ADMIN).json()

        assert asked == ["discord"]
        assert body["bot_username"] == "discord-bot"

    def test_the_named_surface_is_the_one_written(self, client, monkeypatch):
        asked: list = []

        async def _replace(token, session=None, surface="telegram"):
            asked.append(surface)
            return surface_token.TokenStatus(
                stored=True, accepted=True, bot_username="mordecai-bot", where="env"
            )

        monkeypatch.setattr(surface_token, "replace", _replace)

        response = client.put(
            "/surface-token?surface=discord", json={"token": GOOD}, headers=ADMIN
        )

        assert response.status_code == 200
        assert asked == ["discord"]

    def test_a_surface_this_build_has_no_notion_of_is_refused(
        self, client, monkeypatch
    ):
        async def _status(session=None, surface="telegram"):
            raise ValueError(f"no such surface: {surface!r}")

        monkeypatch.setattr(surface_token, "status", _status)

        assert client.get("/surface-token?surface=sms", headers=ADMIN).status_code == 422

    def test_a_provider_nobody_could_reach_is_not_a_refused_token(
        self, client, monkeypatch
    ):
        """502, not 400. A refusal sends the operator to reissue the token at
        BotFather, which revokes the one the mind is actually running on."""
        monkeypatch.setattr(surface_token, "replace", AsyncMock(
            side_effect=surface_token.TokenUnverifiable("could not reach the bot API"),
        ))

        response = client.put("/surface-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 502
        assert response.json()["stored"] is False
