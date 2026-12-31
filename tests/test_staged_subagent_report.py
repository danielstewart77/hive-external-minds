"""The Claude sub-agent reporter, as staged for install.

Hooks are per-mind files outside git — edit is deploy — so the edited copy
waits under ``staged-hooks/`` and is loaded here by path, the way the staged
rotation checks are.

What is pinned is what each of the three events sends and what the watcher
decides, with the transport stubbed at ``urlopen`` and nothing else. The one
behaviour worth more than the rest: the watcher reports ``working`` because
the child's transcript grew, never because its timer fired.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
HOOK = STAGED / "claude" / "subagent_report.py"

CONVERSATION = "c0ffee00-0000-4000-8000-000000000001"
AGENT = "a1b2c3d4e5f60718"
MIND = "5f3c2a1e-8b7d-4c6e-9a0f-1d2e3f4a5b6c"


def _load():
    spec = importlib.util.spec_from_file_location("subagent_report", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hook(monkeypatch, tmp_path):
    module = _load()
    monkeypatch.setenv("MIND_ID", MIND)
    monkeypatch.setenv("COMMS_URL", "http://comms.test")
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "bearer-for-tests")  # secret-guard: allow
    monkeypatch.setattr(module, "LOG_DIR", tmp_path / "log")
    monkeypatch.setattr(module, "LOG_FILE", tmp_path / "log" / "subagents.log")
    return module


@pytest.fixture
def sent(hook, monkeypatch):
    """Every event that went out, with the transport replaced."""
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
                       "auth": request.headers.get("Authorization"),
                       "timeout": timeout})
        return _Answer()

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    return posted


@pytest.fixture
def child(hook, monkeypatch, tmp_path):
    """A child's transcript and metadata where the harness would write them."""
    home = tmp_path / "home"
    folder = (home / ".claude" / "projects" / "-some-project"
              / CONVERSATION / "subagents")
    folder.mkdir(parents=True)
    transcript = folder / f"agent-{AGENT}.jsonl"
    transcript.write_text("{}\n")
    (folder / f"agent-{AGENT}.meta.json").write_text(json.dumps({
        "agentType": "refute-tests",
        "description": "Prove which tests pass regardless",
        "spawnDepth": 1,
    }))
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: home))
    return transcript


# ------------------------------------------------------------------- spawned


def test_a_start_reports_the_child_with_its_kind_and_its_one_line(
        hook, sent, child, monkeypatch):
    monkeypatch.setattr(hook, "_watch_detached", lambda *_: None)

    assert hook.handle({"hook_event_name": "SubagentStart",
                        "agent_id": AGENT, "session_id": CONVERSATION,
                        "agent_type": "refute-tests"}) == "spawned"

    assert len(sent) == 1
    assert sent[0]["url"] == "http://comms.test/staff/agents/events"
    assert sent[0]["body"] == {
        "agent_id": AGENT, "state": "spawned", "mind_id": MIND,
        "conversation": CONVERSATION, "kind": "refute-tests",
        "label": "Prove which tests pass regardless"}


def test_a_nested_spawn_names_the_child_that_spawned_it(
        hook, sent, child, monkeypatch):
    """The metadata carries it; the event itself does not."""
    meta = child.with_name(child.stem + ".meta.json")
    meta.write_text(json.dumps({"description": "dig", "spawnDepth": 2,
                                "parentAgentId": "aparent0000000001"}))
    monkeypatch.setattr(hook, "_watch_detached", lambda *_: None)

    hook.handle({"hook_event_name": "SubagentStart", "agent_id": AGENT,
                 "session_id": CONVERSATION, "agent_type": "explore"})

    assert sent[0]["body"]["parent_agent_id"] == "aparent0000000001"


def test_a_start_whose_metadata_is_not_written_yet_still_reports_the_child(
        hook, sent, child, monkeypatch):
    """The harness writes it at its own pace, and a missing label costs a
    label rather than the record."""
    child.with_name(child.stem + ".meta.json").unlink()
    monkeypatch.setattr(hook, "_watch_detached", lambda *_: None)

    hook.handle({"hook_event_name": "SubagentStart", "agent_id": AGENT,
                 "session_id": CONVERSATION, "agent_type": "explore"})

    assert sent[0]["body"]["label"] == ""
    assert sent[0]["body"]["kind"] == "explore"


def test_a_start_leaves_a_watcher_behind(hook, sent, child, monkeypatch):
    """Claude is the only harness that can observe a child between its two
    events, and nothing observes it unless the start starts something."""
    launched: list[list[str]] = []
    monkeypatch.setattr(hook.subprocess, "Popen",
                        lambda cmd, **_: launched.append(cmd))

    hook.handle({"hook_event_name": "SubagentStart", "agent_id": AGENT,
                 "session_id": CONVERSATION, "agent_type": "explore"})

    assert launched and "--sample" in launched[0]
    assert AGENT in launched[0] and CONVERSATION in launched[0]


# --------------------------------------------------------------------- ended


def test_a_stop_reports_the_ending_and_describes_nothing(hook, sent, child):
    """Claude says the child is over and does not say how it went. Inventing
    success would make a crash indistinguishable from a clean finish."""
    assert hook.handle({"hook_event_name": "SubagentStop",
                        "agent_id": AGENT,
                        "session_id": CONVERSATION}) == "ended"

    assert sent[0]["body"]["state"] == "ended"
    assert "outcome" not in sent[0]["body"]


# ------------------------------------------------------------------- working


def test_the_watcher_reports_when_the_transcript_has_grown(
        hook, sent, child):
    clock = {"t": 1000.0}
    steps = []

    def now():
        return clock["t"]

    def sleep(seconds):
        steps.append(seconds)
        clock["t"] += seconds
        child.write_text(child.read_text() + "{}\n")
        if len(steps) == 2:
            meta = child.with_name(child.stem + ".meta.json")
            meta.write_text(json.dumps({"finished": True}))

    why = hook.sample(AGENT, CONVERSATION, now=now, sleep=sleep)

    assert why == "finished"
    assert [e["body"]["state"] for e in sent] == ["doing", "doing"]
    assert steps == [hook.SAMPLE_EVERY, hook.SAMPLE_EVERY]


def test_the_watcher_reports_nothing_for_a_child_that_has_stopped_growing(
        hook, sent, child):
    """A stamp nobody earned is the one thing the record must not carry: the
    page draws it as activity."""
    clock = {"t": 1000.0}

    def now():
        return clock["t"]

    def sleep(seconds):
        clock["t"] += seconds

    why = hook.sample(AGENT, CONVERSATION, now=now, sleep=sleep)

    assert why == "quiet"
    # One report for the first look, which is a real reading of a transcript
    # it had not seen before, and nothing after it.
    assert [e["body"]["state"] for e in sent] == ["doing"]


def test_the_watcher_gives_up_at_the_hard_cap(hook, sent, child):
    """A watcher that outlived its child would report work nobody is doing."""
    clock = {"t": 1000.0}

    def now():
        return clock["t"]

    def sleep(seconds):
        clock["t"] += seconds
        child.write_text(child.read_text() + "{}\n")

    why = hook.sample(AGENT, CONVERSATION, now=now, sleep=sleep)

    assert why == "capped"
    assert clock["t"] - 1000.0 >= hook.HARD_CAP


def test_the_watcher_gives_up_when_no_transcript_ever_appears(
        hook, sent, monkeypatch, tmp_path):
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: tmp_path))

    clock = {"t": 1000.0}

    def sleep(seconds):
        clock["t"] += seconds

    assert hook.sample(AGENT, CONVERSATION, now=lambda: clock["t"],
                       sleep=sleep) == "gone"
    assert sent == []


def _entry(kind, blocks, stamp):
    return json.dumps({"type": kind, "timestamp": stamp,
                       "message": {"content": blocks}}) + "\n"


def test_a_child_inside_one_long_tool_call_is_reported_with_that_call_in_flight(
        hook, sent, child):
    """Feature 916: the call is named by its tool and its caller's own short
    description, with how long the transcript says it has run, and nothing
    of the command line goes with it."""
    child.write_text(_entry("assistant", [
        {"type": "tool_use", "id": "t1", "name": "Bash",
         "input": {"command": "curl -H 'Authorization: Bearer abc123' x",
                   "description": "Run the suite"}}],
        "2026-11-27T23:59:00Z"))
    clock = {"t": 1000.0}

    def sleep(seconds):
        clock["t"] += seconds
        meta = child.with_name(child.stem + ".meta.json")
        meta.write_text(json.dumps({"finished": True}))

    wall = hook.datetime.datetime(2026, 11, 28, 0, 9,
                                  tzinfo=hook.datetime.UTC).timestamp()
    hook.sample(AGENT, CONVERSATION, now=lambda: clock["t"], sleep=sleep,
                wall=lambda: wall)

    body = sent[0]["body"]
    assert (body["state"], body["tool"]) == ("doing", "Bash: Run the suite")
    assert body["tool_running_for"] == 10 * 60
    assert "abc123" not in json.dumps(body)


def test_a_command_is_named_by_its_program_and_never_by_what_precedes_it(hook):
    """`TOKEN=... program` is the ordinary shape of a call on this hive."""
    assert hook.tool_words("Bash", {
        "command": "API_TOKEN=abc123 /usr/bin/pytest -k secret=zzz"}) == "Bash: pytest"
    assert hook.tool_words("Bash", {"command": "API_TOKEN=abc123"}) == "Bash"


def test_a_call_whose_result_is_back_is_no_longer_reported_in_flight(
        hook, sent, child):
    child.write_text(
        _entry("assistant", [{"type": "tool_use", "id": "t1", "name": "Read",
                              "input": {}}], "2026-11-27T23:59:00Z")
        + _entry("user", [{"type": "tool_result", "tool_use_id": "t1"}],
                 "2026-11-27T23:59:05Z"))
    clock = {"t": 1000.0}

    def sleep(seconds):
        clock["t"] += seconds
        meta = child.with_name(child.stem + ".meta.json")
        meta.write_text(json.dumps({"finished": True}))

    hook.sample(AGENT, CONVERSATION, now=lambda: clock["t"], sleep=sleep)

    body = sent[0]["body"]
    assert body["tool"] == ""
    # What decides how the hive reads this child's silence: it sees the
    # child's output and not its thinking, so quiet first, stalled later.
    assert (body["reports_output"], body["reports_thinking"]) == (True, False)


# ------------------------------------------------------- never cost the turn


def test_a_comms_refusal_is_swallowed_rather_than_raised(
        hook, child, monkeypatch):
    """The start hook runs inside the turn doing the spawning. A recording
    problem must never become a conversation problem."""
    def urlopen(request, timeout=None):
        raise hook.urllib.error.HTTPError(
            request.full_url, 503, "nope", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hook, "_watch_detached", lambda *_: None)

    assert hook.handle({"hook_event_name": "SubagentStart",
                        "agent_id": AGENT, "session_id": CONVERSATION,
                        "agent_type": "explore"}) == "spawned"


def test_an_unreachable_comms_is_swallowed_too(hook, child, monkeypatch):
    def urlopen(request, timeout=None):
        raise OSError("no route to host")

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)

    assert hook.report("ended", agent_id=AGENT,
                       conversation=CONVERSATION) is False


def test_every_call_out_is_bounded_by_a_short_timeout(hook, sent, child):
    """Claude runs the start hook inside the turn, so an unbounded call would
    hold the spawn for as long as comms felt like taking."""
    hook.report("spawned", agent_id=AGENT, conversation=CONVERSATION)

    assert sent[0]["timeout"] == hook.TIMEOUT
    assert hook.TIMEOUT <= 10


def test_a_report_with_no_mind_is_not_sent_at_all(hook, sent, monkeypatch):
    """The record's own identity is namespaced by the mind, so a report
    without one would key this child onto another mind's."""
    monkeypatch.delenv("MIND_ID")

    assert hook.report("spawned", agent_id=AGENT,
                       conversation=CONVERSATION) is False
    assert sent == []


def test_an_event_naming_no_child_is_ignored(hook, sent):
    assert hook.handle({"hook_event_name": "SubagentStart",
                        "session_id": CONVERSATION}) == "ignored"
    assert sent == []


def test_an_event_this_hook_does_not_handle_is_ignored(hook, sent, child):
    assert hook.handle({"hook_event_name": "Stop", "agent_id": AGENT,
                        "session_id": CONVERSATION}) == "ignored"
    assert sent == []
