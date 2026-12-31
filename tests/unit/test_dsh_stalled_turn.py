"""A dsh turn is stopped for being stalled, never for being long.

Daniel, 2026-12-05, after the chief of staff was stopped six times in a night
at a fifteen-minute limit, once sixty-two commands into healthy work: "If
nothing went wrong, we should not stop a good run. If it went for 900 seconds
because something was stalled or timed out, then that should be the error."

The subprocess is faked, because that is where the process stops being ours.
Everything asserted on is produced by the adapter.
"""

import asyncio
import json
import time

import pytest

import mind_templates.dsh_cli as impl


class TimedStdout:
    """Lines that each keep the reader waiting, then an end or a hang."""

    def __init__(self, lines, delay, hang):
        self._lines = list(lines)
        self._delay = delay
        self._hang = hang

    async def readline(self):
        if not self._lines:
            if self._hang:
                await asyncio.sleep(30)
            return b""
        await asyncio.sleep(self._delay)
        return self._lines.pop(0)

    async def read(self):
        return b""


class FakeProc:
    def __init__(self, lines, delay=0.0, hang=False):
        self.stdout = TimedStdout(lines, delay, hang)
        self.stderr = TimedStdout([], 0.0, False)
        self.returncode = None
        self.pid = 4242

    async def wait(self):
        self.returncode = 0
        return 0


class Clock:
    """A clock a test moves by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _line(obj):
    return (json.dumps(obj) + "\n").encode()


def _call(call_id, caption, limit_ms=None):
    call = {"id": call_id, "name": "bash", "description": caption}
    if limit_ms is not None:
        call["limitMs"] = limit_ms
    return _line({"tool": call})


def _ended(call_id):
    return _line({"tool_done": {"id": call_id}})


def _report(text):
    return _line({"sessionId": "conv-1", "outcome": "completed", "text": text,
                  "traffic": {"emitted": 0}})


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    impl._sessions.clear()
    monkeypatch.setattr(impl, "_runtime", lambda: {})
    monkeypatch.setattr(impl, "_dsh_home", lambda: tmp_path / "dsh")
    monkeypatch.setattr(impl, "_spawn_dir", lambda: tmp_path)
    monkeypatch.setattr(impl, "_dsh_bin", lambda: str(tmp_path / "bin.js"))
    monkeypatch.setattr(impl, "_profile", lambda: "hive")
    monkeypatch.setattr(impl, "_patch_args", lambda: [])
    monkeypatch.setattr(impl, "_provider_env", lambda provider: {})
    monkeypatch.setattr(impl, "_model_env", lambda *a, **k: {})
    monkeypatch.setattr(impl, "_hooks_env", lambda env: {})
    monkeypatch.setattr(impl, "_window_env", lambda *a, **k: {})
    monkeypatch.setattr(impl, "session_persisted", lambda sid: True)
    impl._sessions["s1"] = {
        "conversation_id": "conv-1", "system_prompt": "SOUL", "model": "m",
        "provider": "anthropic", "killed": False, "proc": None,
    }
    yield
    impl._sessions.clear()


def _turn(monkeypatch, limit, proc):
    monkeypatch.setattr(impl, "turn_timeout", lambda runtime: limit)

    async def fake_exec(*cmd, **kwargs):
        return proc

    async def reaped(proc):
        return None

    monkeypatch.setattr(impl.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(impl, "_reap_proc", reaped)


async def _collect():
    return [ev async for ev in impl.send("s1", "go")]


def _result(events):
    return next(ev for ev in events if ev["type"] == "result")


def _texts(events):
    return [block["text"]
            for ev in events if ev.get("type") == "assistant"
            for block in ev["message"]["content"]]


async def test_a_turn_that_keeps_finishing_commands_runs_past_the_limit(monkeypatch):
    """Six lines a tenth of a second apart outlast a quarter-second limit
    twice over, and no gap between them reaches it."""
    lines = [_call("a", "first"), _ended("a"), _call("b", "second"), _ended("b"),
             _line({"message": "done"}), _report("done")]
    _turn(monkeypatch, 0.25, FakeProc(lines, delay=0.1))

    started = time.monotonic()
    events = await _collect()

    assert time.monotonic() - started > 0.25
    assert _result(events).get("error_code") is None
    assert _texts(events) == ["done"]


async def test_a_stalled_turn_tells_the_person_what_it_waited_on_and_what_was_done(
        monkeypatch):
    lines = [_call("a", "Save the answers"), _ended("a"),
             _call("b", "Run the whole suite", limit_ms=50)]
    _turn(monkeypatch, 0.1, FakeProc(lines, hang=True))

    events = await _collect()

    assert _result(events)["error_code"] == "TURN_TIMEOUT"
    said = _texts(events)[-1]
    assert 'the command bash ("Run the whole suite")' in said
    assert "never returned" in said
    assert 'it had finished 1 command, most recently bash ("Save the answers").' in said


def test_silence_for_the_limit_is_a_stall_and_a_second_less_is_not():
    clock = Clock()
    progress = impl.TurnProgress(15 * 60, reports_done=True, clock=clock)
    clock.now += 15 * 60 - 1
    assert not progress.stalled()
    clock.now += 1
    assert progress.stalled()


def test_a_command_inside_its_own_limit_holds_the_clock():
    """A ten-minute test run under a five-minute limit is a command still
    running, not five minutes of nothing."""
    clock = Clock()
    progress = impl.TurnProgress(5 * 60, reports_done=True, clock=clock)
    progress.call({"id": "a", "name": "bash", "limitMs": 10 * 60 * 1000})
    clock.now += 10 * 60 + 5 * 60 - 1
    assert not progress.stalled()
    clock.now += 1
    assert progress.stalled()


def test_a_silent_model_is_named_with_how_long_it_was_silent():
    clock = Clock()
    progress = impl.TurnProgress(15 * 60, reports_done=True, clock=clock)
    progress.call({"id": "a", "name": "bash", "description": "List the folder"})
    progress.done("a")
    clock.now += 15 * 60
    assert ("the model produced no output for 15 minutes after its last command"
            " finished") in progress.describe()


async def test_a_turn_that_reported_and_then_lingered_is_not_called_stalled(monkeypatch):
    """The turn was reported and only the process lingered, a child holding
    its output open. The report is the answer; calling that a stall would
    throw away a finished turn."""
    _turn(monkeypatch, 0.1, FakeProc([_report("all of it is done")], hang=True))

    events = await _collect()

    assert _result(events).get("error_code") is None
    assert _texts(events) == ["all of it is done"]


def test_a_command_ending_starts_the_silence_again():
    """A command with no limit of its own runs nearly the whole limit and ends,
    and the model then thinks for nearly the whole limit. Neither silence
    reached it; only counted from the command's start do they."""
    clock = Clock()
    progress = impl.TurnProgress(15 * 60, reports_done=True, clock=clock)
    progress.call({"id": "a", "name": "agent"})
    clock.now += 15 * 60 - 1
    progress.done("a")
    clock.now += 15 * 60 - 1
    assert not progress.stalled()


def test_a_line_of_output_starts_the_silence_again():
    clock = Clock()
    progress = impl.TurnProgress(15 * 60, reports_done=True, clock=clock)
    clock.now += 15 * 60 - 1
    progress.output()
    clock.now += 15 * 60 - 1
    assert not progress.stalled()


def test_a_command_that_never_returned_is_named_with_how_long_it_ran():
    clock = Clock()
    progress = impl.TurnProgress(15 * 60, reports_done=True, clock=clock)
    progress.call({"id": "a", "name": "bash", "description": "Run the whole suite",
                   "limitMs": 10 * 60 * 1000})
    clock.now += 25 * 60
    said = progress.describe()
    assert 'the command bash ("Run the whole suite") was started 25 minutes ago' in said
    assert "never returned" in said
    assert "its own limit is 10 minutes" in said
