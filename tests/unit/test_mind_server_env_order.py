"""A mind started by hand gets its harness names from a MIND_KEY that only .env holds."""
import importlib
import os
from unittest.mock import MagicMock, patch

_NAMES = ("MIND_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "COMMS_BEARER_TOKEN",
          "LUCENT_BEARER_TOKEN", "HIVE_TOOLS_TOKEN", "HIVEMIND_BROKER_TOKEN", "MIND_PROXY_KEY")


def test_the_one_key_is_applied_after_dotenv_is_loaded(monkeypatch, tmp_path):
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)  # monkeypatch restores whatever mind_server sets
    monkeypatch.setenv("MIND_ID", "ada")
    monkeypatch.setenv("MIND_NAME", "ada")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))

    def fake_load_dotenv(*_a, **_k):  # stands in for .env: what the file would put in the environment
        os.environ["MIND_KEY"] = "k-from-dotenv"
        os.environ["ANTHROPIC_BASE_URL"] = "http://proxy.invalid"
        return True

    with patch.dict(os.environ), patch.dict("sys.modules", {"minds.ada.implementation": MagicMock()}):
        with patch("dotenv.load_dotenv", fake_load_dotenv):
            import mind_server
            importlib.reload(mind_server)
            assert os.environ["COMMS_BEARER_TOKEN"] == "k-from-dotenv"
            assert os.environ["ANTHROPIC_AUTH_TOKEN"] == "k-from-dotenv"
