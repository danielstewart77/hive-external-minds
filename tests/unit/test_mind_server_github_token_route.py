"""GET/PUT /github-token — the console sets this mind's token, and never reads one.

An edge mind's token lives in its own `.env`, one mind per host, which is why
the mind writes rather than the console: that file is not visible from there.
The rule about where, and the verify-before-store, live in the shared core and
are covered there. What these guard is the route in front of it.
"""

import sys
import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import runtime_config
from hive_surfaces import github_token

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

GOOD = "ghp_AAbbCCddEEffGGhhIIjjKKllMMnnOOpp1234"  # secret-guard: allow — invented shape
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


def _stored(**kwargs):
    defaults = dict(
        stored=True, accepted=True, login="danielstewart77", where="env",
    )
    defaults.update(kwargs)
    return github_token.GithubTokenStatus(**defaults)


class TestSettingIt:
    def test_a_verified_token_is_stored_and_a_restart_is_owed(
        self, client, monkeypatch
    ) -> None:
        """This mind read its environment at startup and keeps it until
        restarted, so a reply implying otherwise is a lie the operator acts
        on."""
        replace = AsyncMock(return_value=_stored())
        monkeypatch.setattr(github_token, "replace", replace)

        response = client.put("/github-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 200
        body = response.json()
        assert body["saved"] is True
        assert body["login"] == "danielstewart77"
        assert body["restart_required"] is True
        assert replace.await_args.args[0] == GOOD

    def test_a_refused_token_answers_400_rather_than_401(
        self, client, monkeypatch
    ) -> None:
        """The credential that reached this route was fine. A 401 would send
        the operator off to check the admin token they just used."""
        monkeypatch.setattr(github_token, "replace", AsyncMock(
            side_effect=github_token.TokenRefused("GitHub rejected that token"),
        ))

        response = client.put("/github-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 400
        assert response.json()["stored"] is False
        assert "rejected" in response.json()["error"]

    def test_an_empty_body_is_refused_before_anything_is_attempted(
        self, client, monkeypatch
    ) -> None:
        replace = AsyncMock()
        monkeypatch.setattr(github_token, "replace", replace)

        response = client.put("/github-token", json={}, headers=ADMIN)

        assert response.status_code == 400
        replace.assert_not_awaited()

    def test_a_missing_admin_token_cannot_set_one(self, client, monkeypatch) -> None:
        replace = AsyncMock()
        monkeypatch.setattr(github_token, "replace", replace)

        assert client.put("/github-token", json={"token": GOOD}).status_code == 401
        replace.assert_not_awaited()

    def test_a_mind_with_no_admin_token_configured_refuses_rather_than_opens(
        self, client, monkeypatch
    ) -> None:
        """503, like every other write route on a mind: an unconfigured guard
        is not an absent one."""
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)

        response = client.put("/github-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 503


class TestReadingIt:
    def test_the_state_is_reported_without_the_token(
        self, client, monkeypatch
    ) -> None:
        monkeypatch.setattr(github_token, "status", AsyncMock(return_value=_stored()))

        response = client.get("/github-token", headers=ADMIN)

        assert response.status_code == 200
        assert GOOD not in response.text
        assert response.json()["login"] == "danielstewart77"
        assert response.json()["where"] == "env"

    def test_absent_and_rejected_are_distinguishable_to_the_console(
        self, client, monkeypatch
    ) -> None:
        """One is a token nobody supplied; the other is one revoked or pasted
        wrong, failing on every push behind a row that still looks set."""
        monkeypatch.setattr(github_token, "status", AsyncMock(
            return_value=_stored(accepted=False, login="", detail="rejected"),
        ))

        body = client.get("/github-token", headers=ADMIN).json()

        assert (body["stored"], body["accepted"]) == (True, False)

    def test_an_unauthenticated_read_is_refused(self, client, monkeypatch) -> None:
        """The read names the account this mind pushes as, on a port that
        answers across the LAN."""
        monkeypatch.setattr(github_token, "status", AsyncMock(return_value=_stored()))

        assert client.get("/github-token").status_code == 401


class TestWhenGithubGaveNoVerdict:
    def test_it_is_not_reported_as_a_bad_paste(self, client, monkeypatch) -> None:
        """503: nothing is wrong with what was pasted and nothing was stored.
        A 400 would tell the operator their token is bad on GitHub's bad
        afternoon."""
        monkeypatch.setattr(github_token, "replace", AsyncMock(
            side_effect=github_token.TokenUnverifiable("GitHub answered 403"),
        ))

        response = client.put("/github-token", json={"token": GOOD}, headers=ADMIN)

        assert response.status_code == 503
        assert response.json()["stored"] is False

    def test_a_stored_token_with_no_verdict_is_neither(
        self, client, monkeypatch
    ) -> None:
        monkeypatch.setattr(github_token, "status", AsyncMock(
            return_value=_stored(accepted=None, login="", detail="GitHub answered 403"),
        ))

        body = client.get("/github-token", headers=ADMIN).json()

        assert (body["stored"], body["accepted"]) == (True, None)

    def test_a_mind_with_nothing_stored_says_so(self, client, monkeypatch) -> None:
        """Absent is absent; the remedy is a paste, not a new token."""
        monkeypatch.setattr(github_token, "status", AsyncMock(
            return_value=github_token.GithubTokenStatus(
                stored=False, accepted=None, where="env",
            ),
        ))

        body = client.get("/github-token", headers=ADMIN).json()

        assert (body["stored"], body["accepted"]) == (False, None)

    def test_the_read_reports_the_last_four_characters_and_nothing_more(
        self, client, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            github_token, "status", AsyncMock(return_value=_stored(preview="...1234")),
        )

        assert client.get("/github-token", headers=ADMIN).json()["preview"] == "...1234"
