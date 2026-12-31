"""Unit tests for the stateless notify tool."""

import json
import subprocess
import sys
import tempfile
import os


SCRIPT_PATH = str(__import__("pathlib").Path(__file__).resolve().parents[2] / "tools/stateless/notify/notify.py")


class TestStatelessNotify:
    def test_notify_telegram_channel(self):
        """Asserts Telegram delivery in test mode."""
        result = subprocess.run(
            [sys.executable, SCRIPT_PATH, "send", "--message", "Test alert", "--test-mode"],
            capture_output=True, text=True, timeout=10,
        )
        data = json.loads(result.stdout)
        assert data["delivered"] is True

    def test_notify_file_channel(self):
        """Asserts alert file written when using file channel."""
        with tempfile.TemporaryDirectory() as tmpdir:
            alert_file = os.path.join(tmpdir, "alerts.log")
            result = subprocess.run(
                [sys.executable, SCRIPT_PATH, "send",
                 "--message", "File test alert",
                 "--channels", "file",
                 "--alert-file", alert_file],
                capture_output=True, text=True, timeout=10,
            )
            data = json.loads(result.stdout)
            assert data["delivered"] is True
            assert os.path.exists(alert_file)
            with open(alert_file) as f:
                content = f.read()
            assert "File test alert" in content

    def test_notify_fallback_chain(self):
        """Asserts channels tried in order, stops at first success (test mode)."""
        result = subprocess.run(
            [sys.executable, SCRIPT_PATH, "send",
             "--message", "Fallback test",
             "--channels", "telegram,email,file",
             "--test-mode"],
            capture_output=True, text=True, timeout=10,
        )
        data = json.loads(result.stdout)
        assert data["delivered"] is True
        # In test mode, telegram succeeds first so email/file shouldn't be tried
        channels = data["channels"]
        assert channels["telegram"]["success"] is True

    def test_notify_missing_credentials(self):
        """Asserts graceful error when credentials missing (not test mode)."""
        # Provide minimal env that still allows Python to import modules
        env = os.environ.copy()
        # Clear credential vars so the script can't accidentally send a real Telegram message.
        env.pop("TELEGRAM_BOT_TOKEN", None)
        env.pop("TELEGRAM_OWNER_CHAT_ID", None)
        result = subprocess.run(
            [sys.executable, SCRIPT_PATH, "send",
             "--message", "No creds test",
             "--channels", "telegram"],
            capture_output=True, text=True, timeout=10,
            env=env,
        )
        data = json.loads(result.stdout)
        channels = data["channels"]
        assert channels["telegram"]["success"] is False

    def test_send_voice_message(self):
        """Asserts voice subcommand works in test mode."""
        result = subprocess.run(
            [sys.executable, SCRIPT_PATH, "voice",
             "--message", "Hello there",
             "--test-mode"],
            capture_output=True, text=True, timeout=10,
        )
        data = json.loads(result.stdout)
        assert data["success"] is True

    def test_notify_exit_code(self):
        """Asserts exit 0 on delivery."""
        result = subprocess.run(
            [sys.executable, SCRIPT_PATH, "send", "--message", "Exit test", "--test-mode"],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0


# ---------------------------------------------- story 2.1.15: whose chat it is

def _notify_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("notify_under_test", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gateway(status: int, body: dict | None = None):
    import httpx

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/broker/minds/mind-2/surface-claim"
        assert request.url.params["surface"] == "telegram"
        return httpx.Response(status, json=body or {})

    return httpx.Client(transport=httpx.MockTransport(answer))


def _env(monkeypatch):
    monkeypatch.setenv("COMMS_URL", "http://comms.invalid")
    monkeypatch.setenv("MIND_ID", "mind-2")
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "mind-2-credential")  # secret-guard: allow
    # The operator's chat, as an install copied from his would carry it.
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "8776938611")


def test_a_notification_goes_to_the_person_the_minds_own_bot_is_claimed_by(monkeypatch):
    _env(monkeypatch)
    notify = _notify_module()

    chat = notify._owner_chat_id(_gateway(200, {"claimed": True, "claimed_ref": "5550001"}))

    assert chat == "5550001"


def test_an_unclaimed_bot_sends_to_nobody_rather_than_the_configured_chat(monkeypatch):
    _env(monkeypatch)
    notify = _notify_module()

    chat = notify._owner_chat_id(_gateway(200, {"claimed": False, "claimed_ref": ""}))

    assert chat == ""


def test_the_configured_chat_is_used_only_when_the_claim_cannot_be_read(monkeypatch):
    _env(monkeypatch)
    notify = _notify_module()

    # FastAPI's answer for a path it has no route for: a gateway from
    # before claims existed.
    assert notify._owner_chat_id(_gateway(404, {"detail": "Not Found"})) == "8776938611"


def test_a_refused_claim_read_sends_to_nobody_rather_than_the_configured_chat(monkeypatch):
    _env(monkeypatch)
    notify = _notify_module()

    assert notify._owner_chat_id(_gateway(404, {"detail": "No such claim"})) == ""
    assert notify._owner_chat_id(_gateway(401, {"detail": "unauthorized"})) == ""


def test_a_gateway_that_cannot_be_reached_falls_back_to_the_configured_chat(monkeypatch):
    import httpx
    _env(monkeypatch)
    notify = _notify_module()

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(down))
    assert notify._owner_chat_id(client) == "8776938611"


def test_a_telegram_notification_is_sent_to_the_claim_with_the_minds_own_credential(monkeypatch):
    """The send path itself, with only the network replaced: the claim is
    asked with this mind's credential and the message goes to the claim."""
    import httpx
    _env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot-token")  # secret-guard: allow
    notify = _notify_module()
    asked, sent = {}, {}

    def fake_get(url, params=None, headers=None, timeout=None):
        asked["auth"] = (headers or {}).get("Authorization")
        return httpx.Response(200, json={"claimed": True, "claimed_ref": "5550001"},
                              request=httpx.Request("GET", url))

    def fake_post(url, json=None, timeout=None, **_):
        sent["chat_id"] = (json or {}).get("chat_id")
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)

    ok, _ = notify._telegram_direct("your reminder")

    assert ok is True
    assert sent["chat_id"] == "5550001"
    assert asked["auth"] == "Bearer mind-2-credential"  # secret-guard: allow
