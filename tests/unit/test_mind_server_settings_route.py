"""The settings panel on a bare-metal mind.

One form in front of every mind, whatever its deployment: the console asks
the mind which controls its own harness honours and writes the answers back
through the same admin-guarded route a container uses.
"""

import sys
import importlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import runtime_config

RUNTIME = """\
name: ada
mind_id: 565e5a66-d20c-4266-872a-3268c4c894fc
harness: claude_cli
provider: anthropic
# The model every new conversation starts on.
default_model: sonnet
description: "Ada"
gateway_url: http://ada:8420
"""


@pytest.fixture()
def runtime_file(tmp_path, monkeypatch):
    mind_dir = tmp_path / "minds" / "ada"
    mind_dir.mkdir(parents=True)
    path = mind_dir / "runtime.yaml"
    path.write_text(RUNTIME)
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
    return path


@pytest.fixture()
def client(runtime_file, monkeypatch, tmp_path):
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
            yield TestClient(mind_server.app, raise_server_exceptions=False)


def _auth() -> dict:
    return {"Authorization": "Bearer s3cret"}


class TestSettingsRoutes:
    def test_a_hive_administrator_value_is_refused_and_the_own_key_saves(
        self, client, runtime_file, monkeypatch
    ):
        """A mind accepts its own key and nothing else, whatever else is in
        its environment."""
        monkeypatch.setenv("COMMS_ADMIN_BEARER_TOKEN", "a-gateway-admin-value")
        monkeypatch.setenv("MIND_ADMIN_TOKEN", "a-mind-admin-value")
        body = {"settings": {"description": "Ada: own key"}}
        for other in ("a-gateway-admin-value", "a-mind-admin-value"):
            refused = client.patch(
                "/runtime/settings", json=body,
                headers={"Authorization": f"Bearer {other}"},
            )
            assert refused.status_code == 401
        assert client.patch(
            "/runtime/settings", json=body, headers=_auth()
        ).status_code == 200
        assert runtime_config.load_runtime("ada")["description"] == "Ada: own key"

    def test_the_panel_is_admin_guarded(self, client):
        assert client.get("/runtime/settings").status_code == 401

    def test_a_claude_mind_is_offered_only_what_its_runner_honours(self, client):
        body = client.get("/runtime/settings", headers=_auth()).json()
        offered = {entry["key"] for entry in body["settings"]}
        assert "description" in offered
        assert offered.isdisjoint({"goal_rounds", "turn_timeout_seconds"})

    def test_a_save_writes_the_file_and_keeps_its_comments(self, client, runtime_file):
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"description": "Ada: the orchestrator"}},
            headers=_auth(),
        )
        assert response.status_code == 200
        loaded = runtime_config.load_runtime("ada")
        assert loaded["description"] == "Ada: the orchestrator"
        assert "# The model every new conversation starts on." in runtime_file.read_text()

    def test_a_setting_with_no_line_yet_is_created(self, client):
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"on_harness_error": "session"}},
            headers=_auth(),
        )
        assert response.status_code == 200
        assert runtime_config.load_runtime("ada")["on_harness_error"] == "session"

    @pytest.mark.parametrize("asked", [0, 101])
    def test_a_percentage_outside_one_to_a_hundred_is_not_written(
        self, client, runtime_file, asked
    ):
        before = runtime_file.read_text()
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"rotation_threshold_percent": asked}},
            headers=_auth(),
        )
        assert response.status_code == 400
        assert runtime_file.read_text() == before

    def test_a_line_that_is_not_a_percentage_is_reported_as_an_error(
        self, client, runtime_file
    ):
        """A hand-edited line the mind will not rotate on is said to be one,
        rather than shown as the default."""
        runtime_file.write_text(runtime_file.read_text() + 'rotation_threshold_percent: "30"\n')

        body = client.get("/runtime/settings", headers=_auth()).json()

        assert body["rotation_threshold_percent"] is None
        assert body["rotation_policy_error"] == "invalid_runtime_policy"
        assert body["rotation_threshold_tokens"] is None

    def test_a_setting_this_harness_ignores_is_refused(self, client, runtime_file):
        """Refused by the harness check, not by whatever happens to refuse it
        further down: a claude mind whose file already carried the line would
        otherwise have it written, since the line is there to substitute."""
        runtime_file.write_text(runtime_file.read_text() + "goal_rounds: 40\n")
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"goal_rounds": 4}},
            headers=_auth(),
        )
        assert response.status_code == 400
        assert "no such setting" in response.json()["error"]
        assert runtime_config.load_runtime("ada")["goal_rounds"] == 40

    def test_a_save_without_a_credential_is_refused(self, client):
        assert client.patch(
            "/runtime/settings", json={"settings": {"description": "x"}}
        ).status_code == 401
        assert runtime_config.load_runtime("ada")["description"] == "Ada"


class TestAValueThatWouldBreakTheFile:
    def test_an_escape_sequence_in_a_description_is_refused(self, client, runtime_file):
        """Pasted out of a coloured terminal log is how one arrives, and YAML
        will not parse a document holding one — so a write that let it through
        would leave this mind unable to boot on a file nobody edited."""
        before = runtime_file.read_text()
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"description": "Ada \x1b[31mred\x1b[0m"}},
            headers=_auth(),
        )
        assert response.status_code == 400
        assert runtime_file.read_text() == before
        assert runtime_config.load_runtime("ada")["name"] == "ada"

    def test_a_partial_save_works_on_a_file_declaring_few_settings(self, client):
        """The ordinary case: a mind declares some settings and not others, and
        changing one must not require values for the rest."""
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"on_harness_error": "session"}},
            headers=_auth(),
        )
        assert response.status_code == 200
        loaded = runtime_config.load_runtime("ada")
        assert loaded["on_harness_error"] == "session"
        assert (loaded["default_model"], loaded["description"]) == ("sonnet", "Ada")


class TestThisRepoSOwnCopyOfTheSchema:
    """`runtime_settings.py` here is a copy, not an import — nothing is shared
    between a mind's repo and the hive's. So a regression in this file is
    caught by this suite or by nothing.
    """

    def test_the_panel_reports_the_value_the_file_holds(self, client):
        client.patch(
            "/runtime/settings",
            json={"settings": {"on_harness_error": "session"}},
            headers=_auth(),
        )
        body = client.get("/runtime/settings", headers=_auth()).json()
        entry = next(
            e for e in body["settings"] if e["key"] == "on_harness_error"
        )
        assert (entry["value"], entry["present"]) == ("session", True)

    def test_a_number_above_its_range_is_refused(self, client, runtime_file):
        """The goal-round cap offers one to two hundred; past that is refused
        and nothing is written."""
        runtime_file.write_text(runtime_file.read_text().replace(
            "harness: claude_cli", "harness: dsh_cli"))
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"goal_rounds": 201}},
            headers=_auth(),
        )
        assert response.status_code == 400
        assert "goal_rounds" not in runtime_config.load_runtime("ada")

    def test_a_number_below_its_range_is_refused(self, client, runtime_file):
        runtime_file.write_text(runtime_file.read_text().replace(
            "harness: claude_cli", "harness: dsh_cli"))
        response = client.patch(
            "/runtime/settings",
            json={"settings": {"goal_rounds": 0}},
            headers=_auth(),
        )
        assert response.status_code == 400

    def test_the_renderer_refuses_a_control_character_before_the_file_is_read(self):
        """The first of two guards, tested directly: reached only through the
        route, this case is satisfied by the YAML reparse downstream."""
        import runtime_settings

        with pytest.raises(ValueError):
            runtime_settings.render_value("description", "Ada \x1b[31mred")
