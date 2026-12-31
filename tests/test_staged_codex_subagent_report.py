"""The codex sub-agent reporter, as staged for install.

Two of the three states and never the third: codex gives a child no rollout
file of its own and encrypts its message bodies, so there is nothing to
observe between the start and the stop and no honest basis for `working`.

The payload field names here are the ones codex 0.160.1 declares in its own
embedded hook schemas (`subagent-start.command.input` and
`subagent-stop.command.input`), not names this test invented.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
HOOK = STAGED / "codex" / "subagent_report.py"

THREAD = "0199f1e2-3a4b-7c8d-9e0f-112233445566"
GATEWAY = "c0ffee00-0000-4000-8000-000000000001"
AGENT = "agent_7f3a"
MIND = "5f3c2a1e-8b7d-4c6e-9a0f-1d2e3f4a5b6c"


def _start(**extra):
    """A SubagentStart payload with every field codex declares required."""
    event = {
        "agent_id": AGENT,
        "agent_type": "dsh_tui_planning",
        "cwd": "/workspace/example-mind",
        "hook_event_name": "SubagentStart",
        "model": "gpt-6",
        "permission_mode": "default",
        "session_id": THREAD,
        "transcript_path": None,
        "turn_id": "turn-1",
    }
    event.update(extra)
    return event


def _stop(**extra):
    event = _start()
    event.update({
        "hook_event_name": "SubagentStop",
        "agent_transcript_path": None,
        "last_assistant_message": "FINAL_ANSWER: done",
        "stop_hook_active": False,
    })
    event.update(extra)
    return event


@pytest.fixture
def hook(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("codex_subagent_report",
                                                  HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("MIND_ID", MIND)
    monkeypatch.setenv("COMMS_URL", "http://comms.test")
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "bearer-for-tests")  # secret-guard: allow
    monkeypatch.delenv("HIVE_SESSION_ID", raising=False)
    monkeypatch.setattr(module, "LOG_DIR", tmp_path / "log")
    monkeypatch.setattr(module, "LOG_FILE", tmp_path / "log" / "sub.log")
    monkeypatch.setattr(module, "IN_FLIGHT_DIR", tmp_path / "in-flight")
    return module


@pytest.fixture
def sent(hook, monkeypatch):
    posted: list[dict] = []

    class _Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def urlopen(request, timeout=None):
        posted.append({"url": request.full_url,
                       "body": json.loads(request.data.decode()),
                       "timeout": timeout})
        return _Answer()

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    return posted


def test_a_start_reports_the_child_with_the_kind_codex_names(hook, sent):
    assert hook.handle(_start()) == "spawned"

    assert sent[0]["url"] == "http://comms.test/staff/agents/events"
    assert sent[0]["body"] == {
        "agent_id": AGENT, "state": "spawned", "mind_id": MIND,
        "conversation": THREAD, "kind": "dsh_tui_planning", "label": ""}


def test_a_start_carries_no_label_because_codex_sends_none(hook, sent):
    """Inventing one would be an invented record, and the start payload has
    no field for what the child was asked to do."""
    hook.handle(_start())

    assert sent[0]["body"]["label"] == ""


def test_the_gateways_own_session_id_is_preferred_over_the_codex_thread_id(
        hook, sent, monkeypatch):
    """The thread id resolves through a column with no unique constraint, so
    it is the weaker claim on a conversation. The mind puts the gateway's own
    id on every codex process it spawns."""
    monkeypatch.setenv("HIVE_SESSION_ID", GATEWAY)

    hook.handle(_start())

    assert sent[0]["body"]["conversation"] == GATEWAY


def test_both_events_of_one_child_report_the_same_conversation(
        hook, sent, monkeypatch):
    """It is part of the child's stored identity: two events disagreeing
    about it are two children rather than one."""
    monkeypatch.setenv("HIVE_SESSION_ID", GATEWAY)

    hook.handle(_start())
    hook.handle(_stop())

    assert {e["body"]["conversation"] for e in sent} == {GATEWAY}


def test_a_stop_reports_the_ending_and_describes_nothing(hook, sent):
    """The payload says the child is over and not how it went. It carries
    the child's last message, which is the content of the work and outside
    this feature - and a message having arrived is not the work having gone
    well."""
    assert hook.handle(_stop()) == "ended"

    assert sent[0]["body"]["state"] == "ended"
    assert "outcome" not in sent[0]["body"]


def test_codex_never_reports_a_child_as_working(hook, sent):
    """There is nothing to observe between the two events, so a record
    claiming activity would be wrong even when it happened to be true."""
    hook.handle(_start())
    hook.handle(_stop())

    assert [e["body"]["state"] for e in sent] == ["spawned", "ended"]
    assert "working" not in {e["body"]["state"] for e in sent}


def _tool(name, **extra):
    return {"hook_event_name": name, "session_id": "thread-1",
            "agent_id": "child-1", "tool_name": "shell",
            "tool_use_id": "call-1", **extra}


def test_a_childs_tool_call_is_reported_in_flight_until_it_comes_back(
        hook, sent):
    """Feature 916: codex says when a child's call goes out and comes back,
    so a long command reads as work rather than as silence."""
    hook.handle(_tool("PreToolUse"), now=lambda: 1000.0)
    hook.handle(_tool("PreToolUse", tool_use_id="call-2",
                      tool_name="apply_patch"), now=lambda: 1002.0)
    hook.handle(_tool("PostToolUse"), now=lambda: 1600.0)
    hook.handle(_tool("PostToolUse", tool_use_id="call-2"),
                now=lambda: 1601.0)

    assert [(e["body"]["state"], e["body"]["tool"],
             e["body"].get("tool_running_for")) for e in sent] == [
        ("doing", "shell", 0.0),
        ("doing", "2 tools, shell", 2.0),
        ("doing", "apply_patch", 1600.0 - 1002.0),
        ("doing", "", None)]
    # Codex shows nothing of a child between its calls, so no report may
    # claim to see its output: that claim is what turns silence into a stall.
    assert [(e["body"].get("reports_output", False),
             e["body"]["reports_thinking"]) for e in sent] == [(False, False)] * 4


def test_a_comms_refusal_never_reaches_the_turn(hook, monkeypatch):
    def urlopen(request, timeout=None):
        raise urlopen_error(request)

    def urlopen_error(request):
        return hook.urllib.error.HTTPError(
            request.full_url, 503, "nope", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)

    assert hook.handle(_start()) == "spawned"


def test_an_unreachable_comms_is_swallowed(hook, monkeypatch):
    def urlopen(request, timeout=None):
        raise OSError("no route to host")

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)

    assert hook.report("ended", agent_id=AGENT, conversation=THREAD) is False


def test_the_call_out_is_bounded(hook, sent):
    hook.report("spawned", agent_id=AGENT, conversation=THREAD)

    assert sent[0]["timeout"] == hook.TIMEOUT
    assert hook.TIMEOUT <= 10


def test_a_report_with_no_mind_is_not_sent(hook, sent, monkeypatch):
    monkeypatch.delenv("MIND_ID")

    assert hook.report("spawned", agent_id=AGENT,
                       conversation=THREAD) is False
    assert sent == []


def test_an_event_naming_no_child_is_ignored(hook, sent):
    assert hook.handle(_start(agent_id="")) == "ignored"
    assert sent == []


def test_an_event_with_no_conversation_at_all_is_ignored(hook, sent):
    """Rather than sent for comms to refuse: the conversation is part of the
    child's identity and there is nothing to stand in for it."""
    assert hook.handle(_start(session_id="")) == "ignored"
    assert sent == []


def test_an_event_this_hook_does_not_handle_is_ignored(hook, sent):
    assert hook.handle(_start(hook_event_name="Stop")) == "ignored"
    assert sent == []
