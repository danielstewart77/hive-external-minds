"""Skippy's rotation checks, as staged for install, sizing a conversation.

The hooks are per-mind files outside git — edit is deploy — so the edited
copies wait under ``staged-hooks/`` until they are copied over the live ones
(``staged-hooks/INSTALL.md``). They are loaded here by path, the same way
``test_staged_rotation_hooks.py`` loads the live set.

What is pinned is how one Stop turns a transcript into a size, a window and
a threshold, and what it then tells the gateway and Daniel. The transport is
stubbed — the proxy listing and the gateway behind ``urlopen``, the notify
tool behind ``subprocess.run`` — and nothing else.
"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
CLAUDE_HOOK = STAGED / "claude" / "rotation_check.py"
CODEX_HOOK = STAGED / "codex" / "rotation_check.py"
#: Mordecai's own codex check, staged for him beside Skippy's.
MORDECAI_CODEX_HOOK = STAGED / "mordecai-codex" / "rotation_check.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """A mind install in a temp tree, with nothing of the host's leaking in."""
    monkeypatch.setenv("SKIPPY_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("HIVE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("MORDECAI_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("MIND_NAME", "testmind")
    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test:8899")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    for name in ("ROTATION_SPAWN", "HIVE_SURFACE",
                 "HIVE_ROTATION_THRESHOLD_TOKENS", "HIVE_MODEL_CONTEXT_WINDOW",
                 "CLIENT_REF", "SURFACE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "minds" / "testmind").mkdir(parents=True)
    return tmp_path


def _threshold(monkeypatch, tokens: int) -> None:
    """The threshold the mind hands the harness process, read off the proxy."""
    monkeypatch.setenv("HIVE_ROTATION_THRESHOLD_TOKENS", str(tokens))


@pytest.fixture()
def claude(project):
    hook = _load(CLAUDE_HOOK, "staged_claude_rotation_check")
    hook._SPAWN_MODEL_ARG = ""
    # A turn whose transcript ends on a user entry waits this long for its
    # reply; the tests that want the wait itself set their own.
    hook.REPLY_WAIT_SECONDS = 0.2
    return hook


@pytest.fixture(params=[CODEX_HOOK, MORDECAI_CODEX_HOOK], ids=["skippy", "mordecai"])
def codex(project, request):
    return _load(request.param, f"staged_codex_rotation_check_{request.param.parent.name}")


class _Wire:
    """The proxy listing and the gateway, as ``urlopen`` reaches them."""

    def __init__(self, listing: list[dict]):
        self.listing = listing
        self.sent: list[tuple[str, dict | None]] = []

    def urlopen(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        body = json.loads(req.data.decode()) if getattr(req, "data", None) else None
        self.sent.append((url, body))
        if "/v1/models" in url:
            return _Answer({"data": self.listing})
        if "/sessions?" in url:
            return _Answer([])  # no active session: nothing to compose for
        return _Answer({"ok": True})

    def reports(self) -> list[dict]:
        return [body for url, body in self.sent if url.endswith("/sessions/context")]


class _Answer(io.BytesIO):
    status = 200

    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _wire(hook, monkeypatch, listing: list[dict]) -> _Wire:
    wire = _Wire(listing)
    monkeypatch.setattr(hook.urllib.request, "urlopen", wire.urlopen)
    return wire


# --- transcripts, as each harness writes them ---------------------------------

def _claude_assistant(model: str, usage: dict | None, text: str = "ok") -> dict:
    message = {"role": "assistant", "model": model,
               "content": [{"type": "text", "text": text}]}
    if usage is not None:
        message["usage"] = usage
    return {"type": "assistant", "message": message}


def _claude_user(content) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}}


def _counted(n: int) -> dict:
    return {"input_tokens": n - 100, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0, "output_tokens": 100}


_ZERO = {"input_tokens": 0, "cache_read_input_tokens": 0,
         "cache_creation_input_tokens": 0, "output_tokens": 0}


def _codex_context(model: str) -> dict:
    return {"type": "turn_context", "payload": {"model": model, "cwd": "/tmp"}}


def _codex_message(role: str, text: str) -> dict:
    kind = "output_text" if role == "assistant" else "input_text"
    return {"type": "response_item",
            "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}


def _codex_count(total: int) -> dict:
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"total_tokens": total * 40},
        "last_token_usage": {"input_tokens": total, "output_tokens": 0,
                             "total_tokens": total}}}}


def _write(tmp_path: Path, entries: list[dict], name: str = "t.jsonl") -> Path:
    path = tmp_path / name
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


# --- the size -------------------------------------------------------------------

def test_claude_zero_counts_after_a_real_one_give_an_estimate(claude, tmp_path):
    """[gpt-oss 50k counted, luna 0/0, luna 0/0]: the zeros are not counts.

    Walking back past them to the 50k reads a conversation two replies
    smaller than it is, and calls a guess a measurement.
    """
    path = _write(tmp_path, [
        _claude_user("hello"),
        _claude_assistant("gpt-oss:120b-cloud", _counted(50_000)),
        _claude_user("and luna?"),
        _claude_assistant("gpt-6-luna", _ZERO, "x" * 4000),
        _claude_user("again"),
        _claude_assistant("gpt-6-luna", _ZERO, "y" * 4000),
    ])

    measured = claude._measure(path, 4)

    assert measured["kind"] == "estimated"
    assert measured["tokens"] > 50_000 + 2000


def test_codex_zero_counts_after_a_real_one_give_an_estimate(codex, tmp_path):
    path = _write(tmp_path, [
        _codex_context("gpt-oss:120b-cloud"),
        _codex_message("user", "hello"),
        _codex_message("assistant", "ok"),
        _codex_count(50_000),
        _codex_context("gpt-6-luna"),
        _codex_message("user", "and luna?"),
        _codex_message("assistant", "x" * 4000),
        _codex_count(0),
    ])

    measured = codex._measure(path, 4)

    assert measured["kind"] == "estimated"
    assert measured["tokens"] > 50_000 + 1000


def test_a_count_from_the_turns_last_call_is_the_providers(claude, tmp_path):
    path = _write(tmp_path, [
        _claude_user("hello"),
        _claude_assistant("claude-opus-5", _counted(80_000)),
        {"type": "system", "subtype": "turn_duration", "durationMs": 5},
    ])

    assert claude._measure(path, 4) == {"tokens": 80_000, "kind": "usage", "counted": True}


def test_a_failed_turn_that_added_a_big_tool_result_rotates(claude, project, monkeypatch, tmp_path):
    """[counted 150k, message, 60k-token tool result, failure] on a 200k window.

    The count is from before the tool result; the failure means nothing
    counted what came after. The conversation is over its threshold, and a
    check that read the old count would leave it there to fail again.
    """
    _threshold(monkeypatch, 160_000)
    _wire(claude, monkeypatch, [{"id": "glm-5.3:cloud", "context_window": 200_000}])
    path = _write(tmp_path, [
        _claude_user("hello"),
        _claude_assistant("glm-5.3:cloud", _counted(150_000)),
        _claude_user("read the log"),
        _claude_user([{"type": "tool_result", "tool_use_id": "t1",
                       "content": "z" * 240_000}]),
        _claude_assistant("<synthetic>", _ZERO, "API Error: 500"),
    ])
    event = {"hook_event_name": "StopFailure", "session_id": "conv-1",
             "transcript_path": str(path), "error": "server_error"}

    assessment = claude._assess(claude._cfg(), event, path)

    assert assessment["model"] == "glm-5.3:cloud"
    assert assessment["rotate"] is True


# --- the window and the threshold ----------------------------------------------

def test_the_window_is_the_turns_model_s_not_the_spawns(codex, project, monkeypatch, tmp_path):
    """The 400k the proxy lists for the model the turn ran on.

    The spawn's window belongs to whatever model the process started on; the
    rollout names the one this turn actually used.
    """
    monkeypatch.setenv("HIVE_MODEL_CONTEXT_WINDOW", "128000")
    wire = _wire(codex, monkeypatch, [{"id": "gpt-oss:120b-cloud", "context_window": 128_000},
                                      {"id": "gpt-6-sol", "context_window": 400_000}])
    path = _write(tmp_path, [
        _codex_context("gpt-oss:120b-cloud"), _codex_message("user", "hi"), _codex_count(9000),
        _codex_context("gpt-6-sol"), _codex_message("user", "again"), _codex_count(12000),
    ])

    assessment = codex._assess(codex._cfg(), {"session_id": "th-1"}, path)

    assert (assessment["model"], assessment["window"]) == ("gpt-6-sol", 400_000)
    assert "harness=codex" in wire.sent[0][0]


@pytest.mark.parametrize("spawn_arg,threshold", [
    ("claude-opus-5[1m]", 500_000),
    ("claude-sonnet-5[1m]", 140_000),   # switched family: the pin did not follow
    ("claude-opus-5", 140_000),
])
def test_only_a_claude_model_holding_its_1m_pin_escapes_the_cap(
    claude, project, monkeypatch, tmp_path, spawn_arg, threshold
):
    _threshold(monkeypatch, 500_000)
    _wire(claude, monkeypatch, [{"id": "claude-opus-5", "context_window": 1_000_000}])

    assert claude._window_and_threshold(claude._cfg(), "claude-opus-5", spawn_arg) == (
        1_000_000, threshold)


def test_a_window_lookup_that_failed_is_asked_again(claude, project, monkeypatch):
    """Nothing remembers a failure: the next Stop asks the proxy again."""
    wire = _wire(claude, monkeypatch, [])
    cfg = claude._cfg()

    first = claude._window_and_threshold(cfg, "glm-5.3:cloud", "")[0]
    wire.listing = [{"id": "glm-5.3:cloud", "context_window": 1_000_000}]
    second = claude._window_and_threshold(cfg, "glm-5.3:cloud", "")[0]

    assert (first, second) == (None, 1_000_000)


def test_without_a_threshold_from_the_mind_there_is_none_whatever_the_window(
    claude, codex, project, monkeypatch
):
    """A guessed threshold rotates at room the conversation may not have.

    The mind hands over the model's own threshold or nothing; a known window
    and a Claude model on the Claude harness are no reason to invent one.
    """
    listing = [{"id": "claude-opus-5", "context_window": 1_000_000},
               {"id": "glm-5.3:cloud", "context_window": 200_000},
               {"id": "gpt-6-sol", "context_window": 400_000}]
    _wire(claude, monkeypatch, listing)
    _wire(codex, monkeypatch, listing)
    cfg = claude._cfg()

    assert claude._window_and_threshold(cfg, "claude-opus-5", "") == (1_000_000, None)
    assert claude._window_and_threshold(cfg, "glm-5.3:cloud", "") == (200_000, None)
    assert codex._window_and_threshold(codex._cfg(), "gpt-6-sol") == (400_000, None)


@pytest.mark.parametrize("tokens,rotates", [(60_000, True), (40_000, False)])
def test_a_claude_conversation_rotates_at_the_threshold_its_mind_handed_it(
    claude, project, monkeypatch, tmp_path, tokens, rotates
):
    """The mind's figure decides, not a percentage of the window the hook read."""
    _threshold(monkeypatch, 50_000)
    _wire(claude, monkeypatch, [{"id": "glm-5.3:cloud", "context_window": 1_000_000}])
    path = _write(tmp_path, [_claude_user("hi"),
                             _claude_assistant("glm-5.3:cloud", _counted(tokens))])

    assessment = claude._assess(claude._cfg(), {"session_id": "c"}, path)

    assert assessment["rotate"] is rotates


@pytest.mark.parametrize("tokens,rotates", [(60_000, True), (40_000, False)])
def test_a_codex_conversation_rotates_at_the_threshold_its_mind_handed_it(
    codex, project, monkeypatch, tmp_path, tokens, rotates
):
    _threshold(monkeypatch, 50_000)
    _wire(codex, monkeypatch, [{"id": "gpt-6-sol", "context_window": 1_000_000}])
    path = _write(tmp_path, [_codex_context("gpt-6-sol"), _codex_message("user", "hi"),
                             _codex_count(tokens)])

    assessment = codex._assess(codex._cfg(), {"session_id": "c"}, path)

    assert assessment["rotate"] is rotates


# --- what the Stop does with it ---------------------------------------------------

@pytest.fixture()
def hive_conversation(monkeypatch):
    monkeypatch.setenv("CLIENT_REF", "tg:1")
    monkeypatch.setenv("SURFACE", "telegram")
    monkeypatch.setenv("MIND_ID", "")
    monkeypatch.setenv("HIVE_SURFACE", "telegram")


def test_a_container_minds_conversation_is_reported_under_its_own_names(
    claude, project, monkeypatch, tmp_path
):
    """Daniel, 2026-11-25: a reviewer's conversation was deleted seven seconds
    after it answered. The container minds ran an older hook that rotated by
    `/clear`, because this one read only an edge mind's names for the surface
    and the reference, and theirs are prefixed."""
    monkeypatch.setenv("HIVEMIND_SURFACE", "web")
    monkeypatch.setenv("HIVEMIND_CLIENT_REF", "staff-1")
    _threshold(monkeypatch, 100_000)
    wire = _wire(claude, monkeypatch, [{"id": "glm-5.3:cloud", "context_window": 200_000}])
    monkeypatch.setattr(claude.subprocess, "run", lambda *a, **k: None)
    path = _write(tmp_path, [_claude_user("hello"),
                             _claude_assistant("glm-5.3:cloud", _counted(30_000))])

    claude._compose_rotation({"session_id": "conv-9", "transcript_path": str(path)})

    (report,) = wire.reports()
    assert (report["client_type"], report["client_ref"]) == ("web", "staff-1")


def test_the_codex_hook_keeps_the_credential_its_mind_was_started_with(
    project, monkeypatch
):
    """In a container the project's env file is the hive's, holding the
    hive's own credentials under the names this hook reads. Loaded over the
    mind's, every write the hook made was refused."""
    (project / ".env").write_text(
        "COMMS_BEARER_TOKEN=the-hives\nLUCENT_BEARER_TOKEN=the-hives\nOLLAMA_ROTATION_MODEL=from-file\n")
    monkeypatch.setenv("COMMS_BEARER_TOKEN", "the-minds")
    monkeypatch.setenv("LUCENT_BEARER_TOKEN", "the-minds")
    monkeypatch.delenv("OLLAMA_ROTATION_MODEL", raising=False)
    hook = _load(CODEX_HOOK, "staged_codex_env")

    hook._load_env()
    cfg = hook._cfg()

    assert (cfg["COMMS_BEARER"], cfg["LUCENT_BEARER"]) == ("the-minds", "the-minds")
    assert cfg["SUMMARY_MODEL"] == "from-file"
    monkeypatch.delenv("OLLAMA_ROTATION_MODEL", raising=False)


def test_the_report_carries_everything_the_gateway_decides_from(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    _threshold(monkeypatch, 100_000)
    wire = _wire(claude, monkeypatch, [{"id": "glm-5.3:cloud", "context_window": 200_000}])
    monkeypatch.setattr(claude.subprocess, "run", lambda *a, **k: None)
    path = _write(tmp_path, [
        _claude_user([{"type": "image", "source": {"type": "base64", "data": "AAAA"}},
                      {"type": "text", "text": "what is this"}]),
        _claude_assistant("glm-5.3:cloud", _counted(30_000)),
    ])

    claude._compose_rotation({"session_id": "conv-9", "transcript_path": str(path)})

    assert wire.reports() == [{
        "client_type": "telegram", "client_ref": "tg:1", "conversation_id": "conv-9",
        "tokens": 30_000, "kind": "usage", "threshold": 100_000, "window": 200_000,
        "model": "glm-5.3:cloud", "has_images": True,
        # The surface measured: the gateway learns a harness's overhead only
        # from a report of the surface the conversation was opened in.
        "surface": "telegram",
    }]


def _earlier_turn_then(current: list[dict]) -> list[dict]:
    """A conversation with one completed turn, then ``current``."""
    return [
        {"type": "user", "message": {"role": "user", "content": "earlier"}},
        {"type": "assistant", "message": {
            "role": "assistant", "model": "glm-5.3:cloud", "stop_reason": "end_turn",
            "usage": {"input_tokens": 30_000, "output_tokens": 10},
            "content": [{"type": "text", "text": "earlier answer"}]}},
        *current,
    ]


def _later(path, entries: list[dict], after: float = 0.4):
    """A thread appending ``entries`` to the transcript ``after`` seconds on."""
    import threading
    import time as _time

    def land():
        _time.sleep(after)
        with path.open("a") as fh:
            for entry in entries:
                fh.write(json.dumps(entry) + "\n")

    thread = threading.Thread(target=land)
    thread.start()
    return thread


def _final(model: str, tokens: int, stop_reason: str = "end_turn") -> dict:
    return {"type": "assistant", "message": {
        "role": "assistant", "model": model, "stop_reason": stop_reason,
        "usage": {"input_tokens": tokens - 10, "output_tokens": 10},
        "content": [{"type": "text", "text": "the answer"}]}}


def _tool_result() -> dict:
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "done"}]}}


def _stopped(claude, monkeypatch, tmp_path, current, later, wait=5.0):
    """The report a Stop sends when ``later`` reaches the transcript after it."""
    wire = _wire(claude, monkeypatch, [{"id": "glm-5.3:cloud", "context_window": 200_000}])
    monkeypatch.setattr(claude.subprocess, "run",
                        lambda *a, **k: type("Done", (), {"returncode": 0})())
    monkeypatch.setattr(claude, "REPLY_WAIT_SECONDS", wait, raising=False)
    path = _write(tmp_path, _earlier_turn_then(current))
    writer = _later(path, later)
    try:
        claude._compose_rotation({"session_id": "conv-9", "transcript_path": str(path)})
    finally:
        writer.join()
    (report,) = wire.reports()
    return report


def test_a_stop_that_beats_the_reply_to_the_transcript_still_reports_its_count(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    """Claude can fire Stop before it has written the turn's final reply, and
    that reply carries the turn's only count. Measured without it, the
    conversation reads as an earlier count plus everything since, an
    estimate, when the provider's count lands a moment later."""
    report = _stopped(claude, monkeypatch, tmp_path,
                      [_claude_user("hello " * 4_000)], [_final("glm-5.3:cloud", 45_000)])

    assert (report["tokens"], report["kind"]) == (45_000, "usage")


def test_a_reply_that_stopped_to_call_a_tool_is_not_the_turns_last(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    report = _stopped(
        claude, monkeypatch, tmp_path,
        [_claude_user("run it"), _final("glm-5.3:cloud", 40_000, stop_reason="tool_use")],
        [_tool_result(), _final("glm-5.3:cloud", 45_000)])

    assert (report["tokens"], report["kind"]) == (45_000, "usage")


def test_the_wait_ends_when_the_next_message_is_typed(claude, monkeypatch, tmp_path):
    """The next turn has begun, so this turn's reply is as written as it will
    be; waiting on would measure the next turn under this one's Stop."""
    import time as _time

    monkeypatch.setattr(claude, "REPLY_WAIT_SECONDS", 5.0, raising=False)
    path = _write(tmp_path, _earlier_turn_then([_claude_user("hello")]))
    writer = _later(path, [_claude_user("next")], after=0.2)
    began = _time.monotonic()
    try:
        claude._wait_for_reply(path, {"session_id": "conv-9"})
    finally:
        writer.join()

    assert _time.monotonic() - began < 2.0


@pytest.mark.parametrize("event", [{"hook_event_name": "StopFailure"}, {"stop_reason": "error"}])
def test_a_failed_turn_is_not_waited_on_and_a_reply_that_never_lands_is_waited_on_no_longer(
    claude, monkeypatch, tmp_path, event
):
    import time as _time

    monkeypatch.setattr(claude, "REPLY_WAIT_SECONDS", 0.5, raising=False)
    path = _write(tmp_path, _earlier_turn_then([_claude_user("hello")]))

    began = _time.monotonic()
    claude._wait_for_reply(path, {"session_id": "conv-9", **event})
    failed = _time.monotonic() - began
    began = _time.monotonic()
    claude._wait_for_reply(path, {"session_id": "conv-9"})
    unanswered = _time.monotonic() - began

    assert failed < 0.2
    assert 0.5 <= unanswered < 2.0


def test_an_unknown_window_is_left_out_of_the_report_not_sent_as_zero(
    codex, project, monkeypatch, tmp_path, hive_conversation
):
    """Zero reads as a window with no room in it; the gateway is told nothing."""
    wire = _wire(codex, monkeypatch, [])
    monkeypatch.setattr(codex.subprocess, "run", lambda *a, **k: None)
    path = _write(tmp_path, [_codex_context("gpt-6-sol"), _codex_message("user", "hi"),
                             _codex_count(9000)])

    codex._compose_rotation({"session_id": "th-2", "transcript_path": str(path)})

    (report,) = wire.reports()
    assert report["tokens"] == 9000
    assert "window" not in report and "threshold" not in report


def test_a_claude_turn_that_overflowed_is_left_to_the_gateway(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    """The gateway rotates an overflow itself and re-sends the message.

    A check that also rotated it would race that, so the turn is not
    measured, reported or rotated here at all.
    """
    wire = _wire(claude, monkeypatch, [{"id": "m", "context_window": 1000}])
    path = _write(tmp_path, [_claude_user("hi"), _claude_assistant("m", _counted(5000))])

    claude._compose_rotation({"hook_event_name": "StopFailure", "error": "invalid_request",
                              "error_details": "Prompt is too long",
                              "session_id": "conv-1", "transcript_path": str(path)})

    assert wire.sent == []


def test_a_codex_turn_that_overflowed_is_left_to_the_gateway(
    codex, project, monkeypatch, tmp_path, hive_conversation
):
    wire = _wire(codex, monkeypatch, [{"id": "m", "context_window": 1000}])
    path = _write(tmp_path, [_codex_context("m"), _codex_message("user", "hi"),
                             _codex_count(5000)])

    codex._compose_rotation({"hook_event_name": "Stop", "stop_reason": "error",
                             "error_code": "CONTEXT_WINDOW_EXCEEDED",
                             "session_id": "conv-1", "transcript_path": str(path)})

    assert wire.sent == []


def test_daniel_hears_once_per_conversation_per_model_until_a_count_returns(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    _wire(claude, monkeypatch, [{"id": "gpt-6-luna", "context_window": 400_000}])
    told: list[str] = []

    def run(argv, **_kwargs):
        told.append(argv[argv.index("--message") + 1])
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(claude.subprocess, "run", run)
    uncounted = _write(tmp_path, [_claude_user("hi"), _claude_assistant("gpt-6-luna", _ZERO)],
                       "uncounted.jsonl")
    counted = _write(tmp_path, [_claude_user("hi"),
                                _claude_assistant("gpt-6-luna", _counted(9000))],
                     "counted.jsonl")
    stop = {"session_id": "conv-7"}

    for path in (uncounted, uncounted, counted, uncounted):
        claude._compose_rotation({**stop, "transcript_path": str(path)})

    assert len(told) == 2
    assert all("gpt-6-luna" in message for message in told)



def test_each_model_in_a_conversation_is_told_about_once(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    """The notice is per conversation per model: a second uncounted model in
    the same conversation is news, a second uncounted turn on either is not."""
    _wire(claude, monkeypatch, [{"id": "gpt-6-luna", "context_window": 400_000},
                                {"id": "gpt-6-sol", "context_window": 400_000}])
    told: list[str] = []

    def run(argv, **_kwargs):
        told.append(argv[argv.index("--message") + 1])
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(claude.subprocess, "run", run)
    earlier = [_claude_user("hi"), _claude_assistant("gpt-oss:120b-cloud", _counted(9000))]
    luna = _write(tmp_path, [*earlier, _claude_user("next"),
                             _claude_assistant("gpt-6-luna", _ZERO)], "luna.jsonl")
    sol = _write(tmp_path, [*earlier, _claude_user("next"),
                            _claude_assistant("gpt-6-sol", _ZERO)], "sol.jsonl")

    for path in (luna, sol, luna, sol):
        claude._compose_rotation({"session_id": "conv-3", "transcript_path": str(path)})

    assert len(told) == 2
    assert "gpt-6-luna" in told[0] and "gpt-6-sol" in told[1]


def _notices(hook, monkeypatch) -> list[str]:
    told: list[str] = []

    def run(argv, **_kwargs):
        told.append(argv[argv.index("--message") + 1])
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(hook.subprocess, "run", run)
    return told


def test_a_counted_claude_reply_with_content_after_it_is_not_reported(
    claude, project, monkeypatch, tmp_path, hive_conversation
):
    """The reply carried its count; a tool result and an injected line after
    it make the size an estimate, not a model that gave no count."""
    wire = _wire(claude, monkeypatch, [{"id": "claude-opus-5-5", "context_window": 1_000_000}])
    told = _notices(claude, monkeypatch)
    path = _write(tmp_path, [
        _claude_user("hi"),
        _claude_assistant("claude-opus-5-5", {"input_tokens": 1, "cache_read_input_tokens": 157_705,
                                              "cache_creation_input_tokens": 300,
                                              "output_tokens": 120}),
        _claude_user([{"type": "tool_result", "tool_use_id": "t1", "content": "x" * 2000}]),
        _claude_user("<system-reminder>attached</system-reminder>"),
    ])

    claude._compose_rotation({"session_id": "1993a0d7-x", "transcript_path": str(path)})

    assert wire.reports()[0]["kind"] == "estimated"
    assert told == []


@pytest.mark.parametrize("usage", [_ZERO, None], ids=["zero", "absent"])
def test_a_claude_reply_without_a_count_is_reported_and_a_counted_one_re_arms(
    claude, project, monkeypatch, tmp_path, hive_conversation, usage
):
    """A reply with no count is told; a counted reply re-arms the notice even
    with a tool result after it, so the next uncounted reply is told again."""
    _wire(claude, monkeypatch, [{"id": "gpt-6-luna", "context_window": 400_000}])
    told = _notices(claude, monkeypatch)
    earlier = [_claude_user("hi"), _claude_assistant("gpt-6-luna", _counted(9000)),
               _claude_user("next")]
    tool_result = _claude_user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}])
    counted = _write(tmp_path, [*earlier, _claude_assistant("gpt-6-luna", _counted(9500)),
                                tool_result], "counted.jsonl")
    uncounted = _write(tmp_path, [*earlier, _claude_assistant("gpt-6-luna", usage),
                                  tool_result], "uncounted.jsonl")

    for path in (counted, uncounted, counted, uncounted):
        claude._compose_rotation({"session_id": "conv-5", "transcript_path": str(path)})

    assert len(told) == 2
    assert all("gpt-6-luna" in message for message in told)


def test_a_counted_codex_turn_with_content_after_it_is_not_reported(
    codex, project, monkeypatch, tmp_path, hive_conversation
):
    wire = _wire(codex, monkeypatch, [{"id": "gpt-6-sol", "context_window": 400_000}])
    told = _notices(codex, monkeypatch)
    path = _write(tmp_path, [_codex_context("gpt-6-sol"), _codex_message("user", "hi"),
                             _codex_message("assistant", "ok"), _codex_count(9000),
                             _codex_message("user", "and then")])

    codex._compose_rotation({"session_id": "th-4", "transcript_path": str(path)})

    assert wire.reports()[0]["kind"] == "estimated"
    assert told == []


def test_a_codex_turn_whose_last_count_is_zero_is_reported_and_a_count_re_arms(
    codex, project, monkeypatch, tmp_path, hive_conversation
):
    _wire(codex, monkeypatch, [{"id": "gpt-6-sol", "context_window": 400_000}])
    told = _notices(codex, monkeypatch)
    earlier = [_codex_context("gpt-6-sol"), _codex_message("user", "hi"),
               _codex_count(9000), _codex_message("user", "next"),
               _codex_message("assistant", "ok")]
    counted = _write(tmp_path, [*earlier, _codex_count(9500),
                                _codex_message("user", "more")], "counted.jsonl")
    uncounted = _write(tmp_path, [*earlier, _codex_count(0)], "uncounted.jsonl")

    for path in (counted, uncounted, counted, uncounted):
        codex._compose_rotation({"session_id": "th-5", "transcript_path": str(path)})

    assert len(told) == 2
    assert all("gpt-6-sol" in message for message in told)


@pytest.mark.parametrize("which", ["claude", "codex"])
def test_an_arm_says_when_its_conversation_began(
    which, claude, codex, project, monkeypatch, tmp_path, hive_conversation
):
    """The gateway refuses an arm for a conversation older than the row's
    last rotation — the arm of a hook that measured what the rotation
    replaced — so the arm carries the epoch of the transcript's first entry."""
    import time as clock

    hook = {"claude": claude, "codex": codex}[which]
    monkeypatch.setenv("MIND_ID", "0b0b0b0b-0000-4000-8000-000000000001")
    monkeypatch.setattr(clock, "sleep", lambda _s: None)
    wire = _wire(hook, monkeypatch, [])
    real = wire.urlopen

    def urlopen(req, timeout=None):
        if "/sessions?" in getattr(req, "full_url", ""):
            wire.sent.append((req.full_url, None))
            return _Answer([{"is_active": True}])
        return real(req, timeout)

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hook.subprocess, "run", lambda *a, **k: None)
    begun = "2026-10-11T09:00:00.000Z"
    if which == "claude":
        entries = [{**_claude_user("hi"), "timestamp": begun},
                   {**_claude_assistant("claude-opus-5", _counted(9000)),
                    "timestamp": "2026-10-11T09:05:00.000Z"}]
    else:
        entries = [{"timestamp": begun, "type": "session_meta", "payload": {}},
                   _codex_context("gpt-6-sol"), _codex_message("user", "hi"),
                   _codex_count(9000)]
    path = _write(tmp_path, entries)

    hook._compose_rotation({"session_id": "conv-5", "transcript_path": str(path),
                            "force": True})

    (arm,) = [body for url, body in wire.sent if url.endswith("/sessions/arm-rotation")]
    assert arm["started_at"] == 1791709200.0
    assert arm["conversation_id"] == "conv-5"
