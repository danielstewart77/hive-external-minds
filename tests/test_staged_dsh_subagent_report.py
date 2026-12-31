"""The dsh sub-agent reporter, as staged for install.

Hooks are per-mind files outside git, so the edited copy waits under
``staged-hooks/`` and is loaded here by path, the way the other staged
reporters are.

The child's session log is written here as plain JSONL, which is what dsh
itself writes with compression off and what the reporter reads directly; the
zstd container goes through the harness's own reader and was verified against
a live dsh turn rather than here. The transport is stubbed at ``urlopen``,
the clock and sleep are injected, and nothing else is replaced.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
HOOK = STAGED / "dsh" / "subagent_report.py"

GATEWAY = "c0ffee00-0000-4000-8000-000000000001"
TOP = "70900000-0000-4000-8000-000000000000"
MIDDLE = "b1000000-0000-4000-8000-000000000001"
LEAF = "1eaf0000-0000-4000-8000-000000000002"
MIND = "5f3c2a1e-8b7d-4c6e-9a0f-1d2e3f4a5b6c"


def _load():
    spec = importlib.util.spec_from_file_location("dsh_subagent_report", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hook(monkeypatch, tmp_path):
    module = _load()
    monkeypatch.setenv("MIND_ID", MIND)
    monkeypatch.setenv("COMMS_URL", "http://comms.test")
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "bearer-for-tests")  # secret-guard: allow
    monkeypatch.setenv("HIVE_SESSION_ID", GATEWAY)
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh"))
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
                       "timeout": timeout})
        return _Answer()

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    return posted


class Clock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self, on_sleep=None):
        self.t = 1000.0
        self.slept: list[float] = []
        self.on_sleep = on_sleep

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds
        if self.on_sleep:
            self.on_sleep(len(self.slept))


def _clock(clock=None):
    clock = clock or Clock()
    return {"now": clock.now, "sleep": clock.sleep}


def _write_log(tmp_path, child, *, parent, depth, label=None, preset=None,
               events=()):
    """A child's log where dsh puts it, and its path."""
    folder = tmp_path / "dsh" / "sessions" / "--some-project--" / child
    folder.mkdir(parents=True)
    header = {"type": "session", "version": 0, "id": child,
              "createdAt": 1794751976623, "parentSession": parent,
              "origin": "subagent", "delegationDepth": depth}
    if preset:
        header["agentPreset"] = preset
    lines = [header]
    if label is not None:
        lines.append({"type": "subagent/descriptor", "seq": 0,
                      "data": {"version": 2, "mode": "continuable",
                               "provider": "spawn", "label": label}})
    lines.extend(events)
    path = folder / "session.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def _append(path, *events):
    with open(path, "a") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")


TURN_START = {"type": "turn/start", "data": {"turn": 1}}
STEP = {"type": "step/end", "data": {"turn": 1, "step": 1}}
HOOK_RAN = {"type": "hook/result", "data": {"turn": 1, "point": "Stop"}}
SEED_END = {"type": "session/end-seed", "data": {}}


def _turn_end(kind):
    return {"type": "turn/end", "data": {"turn": 1, "reason": {"kind": kind}}}


def _event(name, child, path=None):
    return {"hook_event_name": name, "agent_id": child,
            "session_id": child, "agent_type": "general-purpose",
            "transcript_path": str(path) if path else ""}


# ------------------------------------------------------------------- spawned


def test_a_start_reports_the_child_in_the_shape_every_harness_sends(
        hook, sent, tmp_path):
    """The kind is the preset and the label the descriptor's, never the
    bridge's constant `agent_type`; the conversation is the gateway's."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1,
                      label="Survey visualization implementation",
                      preset="refute-edges", events=[TURN_START])
    clock = Clock(on_sleep=lambda _: _append(path, _turn_end("completed")))

    hook.start(_event("SubagentStart", MIDDLE, path),
               **_clock(clock))

    assert sent[0]["url"] == "http://comms.test/staff/agents/events"
    assert sent[0]["body"] == {
        "agent_id": MIDDLE, "state": "spawned", "mind_id": MIND,
        "conversation": GATEWAY, "kind": "refute-edges",
        "label": "Survey visualization implementation"}


def _brief(text):
    return {"type": "agent/inbox/spliced", "data": {
        "target": "next-turn", "start": 0,
        "inserted": [{"role": "user", "content": [{"type": "text", "text": text}]}]}}


def test_a_child_briefed_on_a_board_story_says_which_in_its_label(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="Build it",
                      events=[_brief("Implement story 2.1.1 board id "
                                     "s047a3e5adfd03a45 as part of feature "
                                     "f508771f7e744545b."),
                              TURN_START, _turn_end("completed")])

    hook.start(_event("SubagentStart", MIDDLE, path), **_clock())

    assert sent[0]["body"]["label"] == "Build it #s047a3e5adfd03a45"


def test_a_child_sent_to_a_storys_worktree_says_that_storys_number(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="Review",
                      events=[_brief("Review the diff in /mnt/dev/.feature-runs"
                                     "/feature-818/feature-818-story-819."),
                              TURN_START, _turn_end("completed")])

    hook.start(_event("SubagentStart", MIDDLE, path), **_clock())

    assert sent[0]["body"]["label"] == "Review #819"


def test_a_child_named_for_a_story_by_number_says_that_storys_number(
        hook, sent, tmp_path):
    """Daniel, 2026-11-23: a build ran for hours and no story spun. Its
    builders were labelled "Build story 861" and pointed at a brief file."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1,
                      label="Build story 861",
                      events=[_brief("You are a builder thread. Read "
                                     "/mnt/dev/.feature-runs/feature-856/briefs"
                                     "/COMMON.md and carry out the story."),
                              TURN_START, _turn_end("completed")])

    hook.start(_event("SubagentStart", MIDDLE, path), **_clock())

    assert sent[0]["body"]["label"] == "Build story 861 #861"


def test_a_storys_order_on_the_board_is_not_read_as_its_number(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="Build it",
                      events=[_brief("Implement story 2.1.1 of the feature."),
                              TURN_START, _turn_end("completed")])

    hook.start(_event("SubagentStart", MIDDLE, path), **_clock())

    assert sent[0]["body"]["label"] == "Build it"


def test_a_brief_written_just_after_the_label_is_waited_for(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="Build it")

    def on_sleep(count):
        if count == 2:
            _append(path, _brief("Build board story sd7e40e3020e73574."),
                    TURN_START, _turn_end("completed"))

    hook.start(_event("SubagentStart", MIDDLE, path), **_clock(Clock(on_sleep)))

    assert sent[0]["body"]["label"] == "Build it #sd7e40e3020e73574"


def test_a_brief_that_names_only_the_feature_adds_nothing_to_the_label(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="Survey",
                      events=[_brief("Inspect feature f508771f7e744545b."),
                              TURN_START, _turn_end("completed")])

    hook.start(_event("SubagentStart", MIDDLE, path), **_clock())

    assert sent[0]["body"]["label"] == "Survey"


def test_a_child_spawned_by_a_child_names_that_child_as_its_parent(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2,
                      label="leaf probe")

    hook.start(_event("SubagentStart", LEAF, path),
               **_clock())

    assert sent[0]["body"]["parent_agent_id"] == MIDDLE
    # No preset: the bridge's default, the word claude uses for the same.
    assert sent[0]["body"]["kind"] == "general-purpose"


def test_a_first_level_child_names_no_parent_agent(hook, sent, tmp_path):
    """At depth one the header's parent is the conversation itself, which is
    not a sub-agent; naming it would hang the child off a node that does not
    exist rather than beneath its own work."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x")

    hook.start(_event("SubagentStart", MIDDLE, path),
               **_clock())

    assert sent[0]["body"]["state"] == "spawned"
    assert "parent_agent_id" not in sent[0]["body"]


def test_a_child_with_no_path_in_its_payload_is_found_by_its_id(
        hook, sent, tmp_path):
    """The bridge sends an empty path when the child is not registered in
    the parent's process; the folder is named by the child's id."""
    _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2, label="found anyway")

    hook.start(_event("SubagentStart", LEAF, path=None),
               **_clock())

    assert sent[0]["body"]["label"] == "found anyway"
    assert sent[0]["body"]["parent_agent_id"] == MIDDLE


def test_a_start_waits_for_a_log_dsh_has_not_written_yet(hook, sent, tmp_path):
    """dsh creates the file with its first write batch, which can land
    after the start event."""
    folder = tmp_path / "dsh" / "sessions" / "--some-project--"
    late = {}

    def on_sleep(count):
        if count == 2:
            late["path"] = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2,
                                      label="written late")

    clock = Clock(on_sleep=on_sleep)
    expected = folder / LEAF / "session.jsonl"

    hook.start(_event("SubagentStart", LEAF, expected),
               **_clock(clock))

    assert sent[0]["body"]["label"] == "written late"
    assert sent[0]["body"]["parent_agent_id"] == MIDDLE


# ------------------------------------------------------------------- working


def test_working_is_reported_each_time_the_child_does_work_in_its_turn(
        hook, sent, tmp_path):
    """Two rounds of work inside the turn are two stamps; the close of the
    turn is none, and the watch ends there."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])

    def on_sleep(count):
        if count in (1, 2):
            _append(path, STEP)
        elif count == 4:
            _append(path, _turn_end("completed"))

    clock = Clock(on_sleep=on_sleep)

    why = hook.watch(path, MIDDLE, GATEWAY, **_clock(clock))

    assert why == "settled"
    assert [e["body"]["state"] for e in sent] == ["doing", "doing"]


def test_a_child_inside_one_long_tool_call_is_reported_with_that_call_in_flight(
        hook, sent, tmp_path):
    """Cypher's builder on 2026-11-27: one command for ten minutes. The call
    is named by its tool and its caller's short description, with how long
    the log says it has run, and nothing of the command line goes with it."""
    call = {"type": "tool/call", "time": 1_000_000, "data": {
        "turn": 1, "step": 1, "callId": "c1", "name": "bash",
        "arguments": json.dumps({
            "command": "curl -H 'Authorization: Bearer abc123' x",
            "description": "run the suite"})}}
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, call])
    clock = Clock(on_sleep=lambda count: count == 1 and _append(
        path, _turn_end("completed")))
    # The watch begins as the call goes out and looks again ten minutes on.
    walls = iter([1_000.0])

    hook.watch(path, MIDDLE, GATEWAY, now=clock.now, sleep=clock.sleep,
               wall=lambda: next(walls, 1_000.0 + 10 * 60))

    body = sent[0]["body"]
    assert (body["state"], body["tool"]) == ("doing", "bash: run the suite")
    assert body["tool_running_for"] == 10 * 60
    assert "abc123" not in json.dumps(body)


def test_a_command_is_named_by_its_program_and_never_by_what_precedes_it(hook):
    assert hook.tool_words("bash", json.dumps({
        "command": "API_TOKEN=abc123 /usr/bin/pytest -k x"})) == "bash: pytest"


def test_the_watcher_stays_while_a_call_is_out_however_quiet_the_log(
        hook, sent, tmp_path):
    """A log is silent for the whole of a long command. A watcher that left
    then would leave the record saying in flight with nobody to correct it."""
    call = {"type": "tool/call", "time": 1_000_000, "data": {
        "callId": "c1", "name": "bash", "arguments": "{}"}}
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, call])
    clock = Clock()

    why = hook.watch(path, MIDDLE, GATEWAY, now=clock.now, sleep=clock.sleep,
                     wall=lambda: 1_000.0)

    assert why == "capped"


def test_a_call_whose_result_is_back_is_no_longer_reported_in_flight(hook):
    call = {"type": "tool/call", "time": 1_000_000, "data": {
        "callId": "c1", "name": "read", "arguments": "{}"}}
    result = {"type": "tool/result", "time": 1_005_000, "data": {
        "message": {"source": {"kind": "tool", "callId": "c1"}}}}

    # With nothing out it also says what decides how the hive reads the
    # child's silence: its output is seen and its thinking is not.
    assert hook.doing_of([call, result], 2_000.0) == {
        "tool": "", "reports_output": True, "reports_thinking": False}
    assert hook.doing_of([call], 2_000.0)["tool"] == "read"


def test_a_log_grown_only_by_the_childs_own_hooks_is_not_work(
        hook, sent, tmp_path):
    """The child's prompt and stop hooks write inside its open turn; a hung
    model with its hooks still running is not a child producing work."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])

    def on_sleep(count):
        if count <= 3:
            _append(path, HOOK_RAN)

    why = hook.watch(path, MIDDLE, GATEWAY, **_clock(Clock(on_sleep)))

    assert why == "quiet"
    assert sent == []


def test_a_child_whose_log_stops_growing_gets_no_more_stamps(
        hook, sent, tmp_path):
    """A hung child keeps its turn open forever. A stamp on the timer would
    hold its card spinning, which is the state this exists to tell apart."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, STEP])
    clock = Clock()

    why = hook.watch(path, MIDDLE, GATEWAY, **_clock(clock))

    assert why == "quiet"
    assert [e["body"]["state"] for e in sent] == ["doing"]
    assert clock.t - 1000.0 >= 10 * 60


def test_a_log_that_grows_with_no_turn_open_is_not_work(hook, sent, tmp_path):
    """Hook bookkeeping lands after a turn closes; it grows the log and is
    not the child doing anything."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, _turn_end("completed")])

    why = hook.watch(path, MIDDLE, GATEWAY, **_clock())

    assert why == "settled"
    assert sent == []


# --------------------------------------------------------------------- ended


@pytest.mark.parametrize("kind", ["error", "aborted", "max-tokens"])
def test_an_ending_carries_the_failure_the_childs_own_log_recorded(
        hook, sent, tmp_path, kind):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, _turn_end(kind)])

    assert hook.stop(_event("SubagentStop", MIDDLE, path),
                     **_clock()) == kind

    assert sent[0]["body"] == {
        "agent_id": MIDDLE, "state": "ended", "mind_id": MIND,
        "conversation": GATEWAY, "kind": "general-purpose", "label": "x",
        "outcome": kind}


def test_an_ending_waits_for_the_turn_end_still_being_written(
        hook, sent, tmp_path):
    """The end event can reach the hook before the batch carrying the turn's
    end; reading at once would report the child as undescribed."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])
    clock = Clock(on_sleep=lambda count: count == 3 and _append(
        path, _turn_end("error")))

    hook.stop(_event("SubagentStop", MIDDLE, path),
              **_clock(clock))

    assert sent[0]["body"]["outcome"] == "error"


@pytest.mark.parametrize("events", [[TURN_START], []],
                         ids=["turn-still-open", "no-turn-ever"])
def test_an_ending_the_log_never_describes_is_sent_without_an_outcome(
        hook, sent, tmp_path, events):
    """Inventing success would make a crash read like a finish; the hive
    stores an ending with no outcome as an undescribed one."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=events)
    clock = Clock()

    assert hook.stop(_event("SubagentStop", MIDDLE, path),
                     **_clock(clock)) == "unsettled"

    assert sent[0]["body"]["state"] == "ended"
    assert "outcome" not in sent[0]["body"]
    assert clock.t - 1000.0 >= hook.SETTLE_WITHIN


def test_an_earlier_turns_ending_is_not_taken_for_the_current_one(
        hook, sent, tmp_path):
    """A continuable child runs again in a new turn; the first turn's
    ending says nothing about how the second went."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, _turn_end("completed"),
                              {"type": "turn/start", "data": {"turn": 2}}])

    hook.stop(_event("SubagentStop", MIDDLE, path),
              **_clock())

    assert "outcome" not in sent[0]["body"]


# ------------------------------------------------------- never cost the spawn


def test_the_hook_hands_the_work_to_a_detached_worker_and_returns(
        hook, sent, monkeypatch):
    """Nothing in the hook's own process reads the log or calls comms, so a
    slow reader or a dead comms cannot hold the spawn."""
    launched: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(hook.subprocess, "Popen",
                        lambda cmd, **kw: launched.append((cmd, kw)))

    assert hook.handle(_event("SubagentStart", MIDDLE)) == "start"
    assert hook.handle(_event("SubagentStop", MIDDLE)) == "stop"

    assert sent == []
    assert [cmd[2] for cmd, _ in launched] == ["--start", "--stop"]
    assert all(kw["start_new_session"] for _, kw in launched)
    assert json.loads(launched[0][0][3])["agent_id"] == MIDDLE


def test_a_worker_that_cannot_start_is_swallowed(hook, monkeypatch):
    def refuse(*_, **__):
        raise OSError("fork failed")

    monkeypatch.setattr(hook.subprocess, "Popen", refuse)

    assert hook.handle(_event("SubagentStart", MIDDLE)) == "failed"


def test_an_unreachable_comms_is_swallowed_and_bounded(hook, monkeypatch):
    seen = {}

    def urlopen(request, timeout=None):
        seen["timeout"] = timeout
        raise OSError("no route to host")

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)

    assert hook.report("ended", agent_id=MIDDLE, conversation=GATEWAY) is False
    assert 0 < seen["timeout"] <= 10


def test_a_deep_child_with_no_gateway_id_is_not_filed_anywhere(
        hook, sent, tmp_path, monkeypatch):
    """Below the first level the header does not name the conversation, so
    there is no honest one to report it under."""
    monkeypatch.delenv("HIVE_SESSION_ID")
    path = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2, label="x")

    assert hook.start(_event("SubagentStart", LEAF, path),
                      **_clock()) == "skipped"


def test_a_first_level_child_with_no_gateway_id_uses_its_parent_session(
        hook, sent, tmp_path, monkeypatch):
    monkeypatch.delenv("HIVE_SESSION_ID")
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, _turn_end("completed")])

    hook.stop(_event("SubagentStop", MIDDLE, path),
              **_clock())

    assert sent[0]["body"]["conversation"] == TOP


def test_a_forked_childs_seeded_copy_of_its_parent_is_not_its_own_ending(
        hook, sent, tmp_path):
    """A fork opens with its parent's finished turns; the parent's ending
    is not how the child went."""
    path = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2,
                      label="the parent's own", events=[
                          TURN_START, _turn_end("completed"), SEED_END,
                          {"type": "subagent/descriptor",
                           "data": {"mode": "one-shot", "label": "forked"}}])

    hook.stop(_event("SubagentStop", LEAF, path), **_clock())

    assert "outcome" not in sent[0]["body"]
    assert sent[0]["body"]["label"] == "forked"


def test_a_one_shot_childs_label_written_inside_its_turn_is_waited_for(
        hook, sent, tmp_path):
    """A one-shot child writes its descriptor after its turn has begun."""
    path = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2,
                      events=[TURN_START])

    def on_sleep(count):
        if count == 2:
            _append(path, {"type": "subagent/descriptor",
                           "data": {"mode": "one-shot", "label": "late one"}},
                    _turn_end("completed"))

    hook.start(_event("SubagentStart", LEAF, path),
               **_clock(Clock(on_sleep)))

    assert sent[0]["body"]["label"] == "late one"


@pytest.mark.parametrize("work", [
    {"type": "assistant/chunk", "data": {}},
    {"type": "assistant/message", "data": {}},
    {"type": "tool/call", "data": {}},
    {"type": "tool/result", "data": {}},
    {"type": "text-chunks", "data": {}},
    {"type": "tool-call-chunks", "data": {}},
], ids=lambda w: w["type"])
def test_every_kind_of_model_and_tool_event_counts_as_work(
        hook, sent, tmp_path, work):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])
    clock = Clock(on_sleep=lambda count: count == 1 and _append(path, work))

    hook.watch(path, MIDDLE, GATEWAY, **_clock(clock))

    assert [(e["body"]["agent_id"], e["body"]["state"]) for e in sent] == [
        (MIDDLE, "doing")]


def test_earlier_work_does_not_earn_a_stamp_for_later_hook_growth(
        hook, sent, tmp_path):
    """Only what landed since the last look counts; a child that worked and
    then hung while its hooks ran must stop being stamped."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, STEP])
    clock = Clock(on_sleep=lambda count: count <= 3 and _append(
        path, HOOK_RAN))

    assert hook.watch(path, MIDDLE, GATEWAY, **_clock(clock)) == "quiet"
    assert [e["body"]["state"] for e in sent] == ["doing"]


def test_the_watcher_gives_up_at_the_hard_cap(hook, sent, tmp_path):
    """A watcher that outlived its child would report work nobody is doing."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])
    clock = Clock(on_sleep=lambda _: _append(path, STEP))

    assert hook.watch(path, MIDDLE, GATEWAY, **_clock(clock)) == "capped"
    assert clock.t - 1000.0 >= 4 * 60 * 60


def test_the_watcher_stops_when_the_log_goes_away(hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])
    clock = Clock(on_sleep=lambda _: path.exists() and path.unlink())

    assert hook.watch(path, MIDDLE, GATEWAY, **_clock(clock)) == "gone"


def test_a_start_whose_log_never_appears_still_reports_the_child(
        hook, sent, tmp_path):
    """A missing log costs the label and the parent, not the record."""
    missing = tmp_path / "dsh" / "sessions" / "--p--" / LEAF / "session.jsonl"
    clock = Clock()

    assert hook.start(_event("SubagentStart", LEAF, missing),
                      **_clock(clock)) == "gone"

    assert sent[0]["body"]["state"] == "spawned"
    assert sent[0]["body"]["conversation"] == GATEWAY
    assert clock.t - 1000.0 >= hook.APPEAR_WITHIN


def test_a_start_goes_on_to_watch_the_child_it_reported(hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, STEP])
    clock = Clock(on_sleep=lambda count: count == 1 and _append(
        path, _turn_end("completed")))

    assert hook.start(_event("SubagentStart", MIDDLE, path),
                      **_clock(clock)) == "settled"
    assert [e["body"]["state"] for e in sent] == ["spawned", "doing"]


def test_a_report_with_no_mind_is_not_sent(hook, sent, monkeypatch):
    """The record is keyed by the mind; one sent without it would be filed
    under an identity nobody reported."""
    monkeypatch.setenv("MIND_ID", "")

    assert hook.report("spawned", agent_id=MIDDLE,
                       conversation=GATEWAY) is False
    assert sent == []


def test_the_minds_env_file_never_overrides_the_process_environment(
        hook, tmp_path, monkeypatch):
    """A dsh process is handed its own conversation's values at spawn."""
    root = tmp_path / "mind"
    root.mkdir()
    (root / ".env").write_text("HIVE_SESSION_ID=from-the-file\n"
                               "COMMS_EXTRA=filled-in\n")
    monkeypatch.setattr(hook, "MIND_ROOT", root)
    monkeypatch.delenv("COMMS_EXTRA", raising=False)

    hook._load_env()

    assert hook.os.environ["HIVE_SESSION_ID"] == GATEWAY
    assert hook.os.environ["COMMS_EXTRA"] == "filled-in"


def test_the_worker_entry_point_runs_the_stop_worker(
        hook, sent, tmp_path, monkeypatch):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, _turn_end("error")])
    monkeypatch.setattr(hook, "_load_env", lambda: None)
    monkeypatch.setattr(hook.sys, "argv", [
        "subagent_report.py", "--stop",
        json.dumps(_event("SubagentStop", MIDDLE, path))])

    hook.main()

    assert sent[0]["body"]["state"] == "ended"
    assert sent[0]["body"]["outcome"] == "error"


_READER = Path(DEFAULT_READER := os.path.expanduser(
    "~/Storage/Dev/deepseek-harness/packages/session/"
    "session-persistence-jsonl/lib/read-log-cli.js"))


@pytest.mark.skipif(
    not (_READER.is_file() and shutil.which("node") and shutil.which("zstd")),
    reason="needs the harness's log reader, node and zstd on this host")
def test_a_compressed_log_is_read_through_the_harness_reader(
        hook, tmp_path, monkeypatch):
    plain = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2,
                       label="compressed", events=[TURN_START,
                                                   _turn_end("completed")])
    subprocess.run(["zstd", "-q", "--rm", str(plain),
                    "-o", str(plain) + ".zstd"], check=True)
    monkeypatch.setenv("DSH_READ_LOG_CLI", str(_READER))

    events = hook.read_events(Path(str(plain) + ".zstd"))

    assert hook.descriptor_of(events)["label"] == "compressed"
    assert hook.last_outcome(events) == "completed"


def test_a_turn_recorded_as_completed_is_not_reported_as_success(
        hook, sent, tmp_path):
    """The harness's verdict on the run can be a failure when the last turn
    on disk says completed, and that verdict is not in the payload; a
    success nobody can vouch for is an invented one."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, _turn_end("completed")])

    assert hook.stop(_event("SubagentStop", MIDDLE, path),
                     **_clock()) == "undescribed"

    assert sent[0]["body"]["state"] == "ended"
    assert "outcome" not in sent[0]["body"]


def test_a_forked_child_is_not_given_its_parents_label(hook, sent, tmp_path):
    """A fork's seed copies its parent's descriptor with the parent's own,
    earlier time; until the child writes its own, it has no label."""
    born = 1794751976623
    path = _write_log(tmp_path, LEAF, parent=MIDDLE, depth=2, events=[
        {"type": "subagent/descriptor", "time": born - 5000,
         "data": {"label": "the parent's own"}},
        TURN_START, _turn_end("completed")])
    clock = Clock(on_sleep=lambda count: count == 2 and _append(path, {
        "type": "subagent/descriptor", "time": born + 400,
        "data": {"label": "the fork's own"}}))

    hook.start(_event("SubagentStart", LEAF, path), **_clock(clock))

    assert sent[0]["body"]["label"] == "the fork's own"


def test_a_step_starting_is_not_work(hook, sent, tmp_path):
    """The harness writes it before the model request it then waits on, so
    a hung request would otherwise earn a stamp per step."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START])
    clock = Clock(on_sleep=lambda count: count == 1 and _append(
        path, {"type": "step/start", "data": {"turn": 1, "step": 1}}))

    assert hook.watch(path, MIDDLE, GATEWAY, **_clock(clock)) == "quiet"
    assert sent == []


def test_the_watcher_does_not_settle_before_the_first_turn_opens(
        hook, sent, tmp_path):
    """A continuable child's seed is on disk before its first turn is."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x")

    def on_sleep(count):
        if count == 1:
            _append(path, TURN_START, STEP)
        elif count == 2:
            _append(path, _turn_end("completed"))

    hook.watch(path, MIDDLE, GATEWAY, **_clock(Clock(on_sleep)))

    assert [e["body"]["state"] for e in sent] == ["doing"]


def test_a_turn_that_follows_a_closed_one_is_still_watched(
        hook, sent, tmp_path):
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[TURN_START, STEP, _turn_end("completed")])

    def on_sleep(count):
        if count == 1:
            _append(path, {"type": "turn/start", "data": {"turn": 2}}, STEP)
        elif count == 2:
            _append(path, {"type": "turn/end",
                           "data": {"turn": 2, "reason": {"kind": "completed"}}})

    clock = Clock(on_sleep)

    assert hook.watch(path, MIDDLE, GATEWAY, **_clock(clock)) == "settled"
    assert [e["body"]["state"] for e in sent] == ["doing"]
    assert clock.t - 1000.0 >= hook.AFTER_CLOSE


def test_a_woken_childs_earlier_run_is_not_taken_for_work_now(
        hook, sent, tmp_path):
    """A continuable child woken again keeps its first run's events in the
    log; the watcher's first look must not stamp it on that history."""
    path = _write_log(tmp_path, MIDDLE, parent=TOP, depth=1, label="x",
                      events=[{"type": "turn/start", "time": 1_000_000},
                              {"type": "step/end", "time": 1_000_500},
                              {"type": "turn/start", "time": 9_000_000_000}])

    why = hook.watch(path, MIDDLE, GATEWAY, wall=lambda: 9_000_000.0,
                     **_clock())

    assert why == "quiet"
    assert sent == []
