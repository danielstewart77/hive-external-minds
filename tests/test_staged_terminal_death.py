"""A terminal turn that died tells the gateway, from every staged Stop hook.

The hooks are per-mind files outside git, so the edited copies wait under
``staged-hooks/`` (``staged-hooks/INSTALL.md``). Each is loaded by path and
its own Stop entry is run; only the transport behind ``urlopen`` is stubbed.
What is asserted is the request that went out to the gateway: the sender
watching a terminal session is woken from a ``died`` record, so a dead turn
must send one, an overflow (which the gateway rotates and re-sends) must not,
and a turn that finished must not claim to have died.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
HOOKS = ["claude", "codex", "mordecai-codex", "dsh"]


class _Answer(io.BytesIO):
    status = 200

    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def project(tmp_path, monkeypatch):
    for name in ("SKIPPY_PROJECT_ROOT", "HIVE_PROJECT_DIR", "MORDECAI_PROJECT_ROOT"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("MIND_NAME", "testmind")
    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test:8899")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    monkeypatch.setenv("SURFACE", "web")
    monkeypatch.setenv("CLIENT_REF", "term-1")
    for name in ("ROTATION_SPAWN", "HIVEMIND_GROUP_SESSION",
                 "HIVE_ROTATION_THRESHOLD_TOKENS", "HIVE_MODEL_CONTEXT_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "minds" / "testmind").mkdir(parents=True)
    return tmp_path


@pytest.fixture(params=HOOKS)
def hook(request, project, monkeypatch, tmp_path):
    name = request.param
    if name == "dsh":
        # The dsh hook imports a transcript reader installed beside it, which
        # is not part of this repository: the file the harness handed it.
        transcript = types.ModuleType("dsh_transcript")
        transcript.resolve = lambda event: event.get("transcript_path")
        monkeypatch.setitem(sys.modules, "dsh_transcript", transcript)
    spec = importlib.util.spec_from_file_location(
        f"staged_{name.replace('-', '_')}_rotation_check",
        STAGED / name / "rotation_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.REPLY_WAIT_SECONDS = 0.2
    module.hook_name = name
    return module


def _stop(hook, event, tmp_path):
    """Run this hook's own Stop entry on an event, returning what it posted."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {
        "role": "user", "content": "hi"}}) + "\n")
    event = {"session_id": "conv-1", "transcript_path": str(transcript), **event}
    sent: list[tuple[str, dict | None]] = []

    def urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        sent.append((url, json.loads(req.data.decode()) if getattr(req, "data", None) else None))
        if "/sessions?" in url:
            return _Answer([])
        return _Answer({"ok": True, "data": []})

    # `hook.urllib` is the interpreter's one `urllib`, not the hook's own:
    # left replaced, every later test in the run that opens a URL is answered
    # by this fake, which is how three role guard tests came to fail only
    # when the whole suite ran. Put back whatever happens.
    real = hook.urllib.request.urlopen
    hook.urllib.request.urlopen = urlopen
    entry = hook._assess if hook.hook_name == "dsh" else hook._compose_rotation
    try:
        entry(event)
    except Exception:  # noqa: BLE001 - what follows the report is not under test
        pass
    finally:
        hook.urllib.request.urlopen = real
    return [body for url, body in sent if url.endswith("/sessions/record-turn")]


def test_a_terminal_turn_that_failed_tells_the_gateway_it_died(
        hook, monkeypatch, tmp_path):
    monkeypatch.setenv("HIVE_SURFACE", "terminal")

    posts = _stop(hook, {"hook_event_name": "StopFailure", "error": "server_error"}, tmp_path)

    assert len(posts) == 1
    assert posts[0]["died"] is True
    assert posts[0]["client_type"] == "web"
    assert posts[0]["client_ref"] == "term-1"
    assert posts[0]["conversation_id"] == "conv-1"
    assert not posts[0].get("content")


def test_a_terminal_turn_that_overflowed_is_left_for_the_resent_turn_to_end(
        hook, monkeypatch, tmp_path):
    monkeypatch.setenv("HIVE_SURFACE", "terminal")

    posts = _stop(hook, {"hook_event_name": "Stop", "stop_reason": "error",
                         "error_code": "CONTEXT_WINDOW_EXCEEDED"}, tmp_path)

    assert posts == []


def test_a_chat_turn_that_failed_is_not_reported_by_the_hook(
        hook, monkeypatch, tmp_path):
    monkeypatch.setenv("HIVE_SURFACE", "telegram")

    posts = _stop(hook, {"hook_event_name": "StopFailure", "error": "server_error"}, tmp_path)

    assert posts == []


def test_a_terminal_turn_that_finished_does_not_claim_to_have_died(
        hook, monkeypatch, tmp_path):
    monkeypatch.setenv("HIVE_SURFACE", "terminal")

    posts = _stop(hook, {"hook_event_name": "Stop", "stop_reason": "end_turn"}, tmp_path)

    assert all(not p.get("died") for p in posts)
