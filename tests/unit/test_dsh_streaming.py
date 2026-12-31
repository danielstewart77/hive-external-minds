"""The dsh adapter carries the mind's words out while the turn is running.

The surface writes one line per completed assistant message for exactly this
purpose; before this the adapter buffered the whole of stdout and yielded a
single assistant event at the end, so a mind that spoke, dispatched work and
spoke again reached its reader as one block when the slowest delegate had
finished.

The subprocess is faked, because that is where the process stops being ours.
Everything asserted on is produced by the adapter.
"""

import json
from pathlib import Path

import pytest

import mind_templates.dsh_cli as impl


class FakeStdout:
    """Async-iterable over raw byte lines, like `proc.stdout`."""

    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""

    async def read(self):
        out, self._lines = b"".join(self._lines), []
        return out


class FakeProc:
    def __init__(self, lines):
        self.stdout = FakeStdout(lines)
        self.stderr = FakeStdout([])
        self.returncode = None
        self.pid = 4242

    async def wait(self):
        self.returncode = 0
        return 0


def _line(obj):
    return (json.dumps(obj) + "\n").encode()


def _report(text, session="conv-1"):
    return _line({"sessionId": session, "outcome": "completed", "text": text,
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
    monkeypatch.setattr(impl, "turn_timeout", lambda runtime: 30)
    yield
    impl._sessions.clear()


def _fake_proc(monkeypatch, lines):
    async def fake_exec(*cmd, **kwargs):
        return FakeProc(lines)

    monkeypatch.setattr(impl.asyncio, "create_subprocess_exec", fake_exec)


def _state(session_id="s1"):
    impl._sessions[session_id] = {
        "conversation_id": "conv-1", "system_prompt": "SOUL", "model": "m",
        "provider": "anthropic", "killed": False, "proc": None,
    }


async def _collect(session_id="s1", content="go"):
    return [ev async for ev in impl.send(session_id, content)]


def _texts(events):
    return [block["text"]
            for ev in events if ev.get("type") == "assistant"
            for block in ev["message"]["content"]]


# ------------------------------------------------- reading one stdout line


def test_a_completed_message_line_is_the_minds_prose():
    assert impl.streamed_message(
        json.dumps({"message": "dispatched three jobs"})) == (
        "dispatched three jobs")


def test_a_fragment_is_not_a_message():
    """A surface sending one message per token would send a hundred."""
    assert impl.streamed_message(
        json.dumps({"delta": {"kind": "text", "text": "dis"}})) is None


def test_the_turn_report_is_not_a_message():
    """`send` yields the report itself; reading it here would double it."""
    assert impl.streamed_message(
        json.dumps({"sessionId": "conv-1", "message": "done", "text": "done"})
    ) is None


def test_a_round_progress_line_is_not_a_message():
    assert impl.streamed_message(
        json.dumps({"progress": {"round": 2}, "message": "x"})) is None


def test_node_chatter_is_passed_over_rather_than_guessed_at():
    assert impl.streamed_message("(node:7) ExperimentalWarning: blah") is None
    assert impl.streamed_message('{"message": ') is None
    assert impl.streamed_message(json.dumps({"message": ""})) is None
    assert impl.streamed_message(json.dumps({"message": 7})) is None
    assert impl.streamed_message(json.dumps(["message"])) is None


# -------------------------------------------------------- the turn's shape


async def test_each_message_is_yielded_before_the_turn_ends(monkeypatch):
    """The gateway relays each event as it arrives, which is the whole point."""
    _state()
    _fake_proc(monkeypatch, [
        _line({"message": "Dispatched three jobs to Cypher, Hex and Bob."}),
        _line({"delta": {"kind": "text", "text": "ignored"}}),
        _line({"message": "Cypher is back: the branch is green."}),
        _report("Cypher is back: the branch is green."),
    ])

    events = await _collect()

    assert _texts(events) == [
        "Dispatched three jobs to Cypher, Hex and Bob.",
        "Cypher is back: the branch is green.",
    ]
    assert events[-1]["type"] == "result"


async def test_the_report_does_not_repeat_the_last_message(monkeypatch):
    """Its `text` is the last message the surface already carried."""
    _state()
    _fake_proc(monkeypatch, [
        _line({"message": "the only thing I said"}),
        _report("the only thing I said"),
    ])

    assert _texts(await _collect()) == ["the only thing I said"]


async def test_closing_words_that_never_streamed_are_still_sent(monkeypatch):
    """Dropping them on a bookkeeping rule would lose the answer."""
    _state()
    _fake_proc(monkeypatch, [
        _line({"message": "working on it"}),
        _report("here is the answer"),
    ])

    assert _texts(await _collect()) == ["working on it", "here is the answer"]


async def test_a_turn_that_streamed_nothing_still_yields_its_report_text(
        monkeypatch):
    """Every mind on an older surface build, and every single-message turn."""
    _state()
    _fake_proc(monkeypatch, [_report("the whole answer")])

    assert _texts(await _collect()) == ["the whole answer"]


async def test_a_turn_with_no_text_at_all_says_why(monkeypatch):
    _state()
    _fake_proc(monkeypatch, [_report("")])

    texts = _texts(await _collect())

    assert len(texts) == 1
    assert "No assistant text this turn" in texts[0]


# ------------------------------------------------- attached images

def _b64(raw: bytes) -> str:
    import base64
    return base64.b64encode(raw).decode("ascii")


def _listing(monkeypatch, rows):
    """The inference proxy's model listing, at the HTTP boundary."""
    import models_api

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self):
            return {"data": rows}

    class _Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, **kw):
            return _Resp()

    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    monkeypatch.setattr(models_api.aiohttp, "ClientSession", _Session)


@pytest.fixture(autouse=True)
def _a_proxy_that_says_nothing_about_images(monkeypatch):
    _listing(monkeypatch, [{"id": "m"}])


def _capture_task(monkeypatch, lines):
    """The task file dsh was handed, read while the process runs."""
    seen = {}

    async def fake_exec(*cmd, **kwargs):
        seen["task"] = Path(cmd[list(cmd).index("--task-file") + 1]).read_text(encoding="utf-8")
        return FakeProc(lines)

    monkeypatch.setattr(impl.asyncio, "create_subprocess_exec", fake_exec)
    return seen


def _named(task: str, suffix: str) -> list[Path]:
    return [Path(word) for word in task.split() if word.endswith(suffix)]


def _notices(events):
    return [t for t in _texts(events) if "did not reach the model" in t]


async def test_an_attached_image_reaches_the_turn_as_a_file_read_image_can_open(
    monkeypatch, tmp_path
):
    """dsh takes no inline image, but read_image opens a file. Every picture is
    written into the mind's own dsh home and the turn names its path beside
    the operator's words, so the model can see it — and the only thing the
    operator reads is the model's answer, not a claim it never arrived."""
    _state()
    seen = _capture_task(monkeypatch, [_report("a cat")])
    photos = [b"\xff\xd8\xff\xe0 one", b"\xff\xd8\xff\xe0 two"]
    events = [ev async for ev in impl.send(
        "s1", "what is this?",
        images=[{"media_type": "image/jpeg", "data": _b64(p)} for p in photos])]
    named = _named(seen["task"], ".jpg")
    assert [p.read_bytes() for p in named] == photos
    assert all(p.parent == tmp_path / "dsh" / "attachments" for p in named)
    assert "what is this?" in seen["task"] and "read_image" in seen["task"]
    assert _texts(events) == ["a cat"]


async def test_an_image_that_cannot_be_saved_is_reported_with_its_reason(monkeypatch):
    """When an attachment truly cannot reach the model, the operator is told
    which one and why — and the one that could be saved still arrives."""
    _state()
    seen = _capture_task(monkeypatch, [_report("ok")])
    events = [ev async for ev in impl.send("s1", "look", images=[
        {"media_type": "image/tiff", "data": _b64(b"tiff")},
        {"media_type": "image/png", "data": "not base64!"},
        {"media_type": "image/png", "data": ""},
        "not an image",
        {"media_type": "image/png", "data": _b64(b"\x89PNG fine")},
    ])]
    [notice] = _notices(events)
    assert notice.startswith("(4 attached image(s)")
    assert "image 1 is image/tiff, which read_image cannot open" in notice
    assert "image 2 arrived as unreadable data" in notice
    assert "image 3 arrived empty" in notice
    assert "image 4 arrived in a shape" in notice
    assert [p.read_bytes() for p in _named(seen["task"], ".png")] == [b"\x89PNG fine"]


async def test_an_image_that_cannot_be_written_is_reported_and_the_turn_still_runs(
    monkeypatch, tmp_path
):
    """A disk that refuses the file is the operator's to hear about, not a
    turn that ends with nothing said."""
    _state()
    (tmp_path / "dsh").mkdir()
    (tmp_path / "dsh" / "attachments").write_text("a file where the folder goes")
    _capture_task(monkeypatch, [_report("ok")])
    events = [ev async for ev in impl.send(
        "s1", "look", images=[{"media_type": "image/jpeg", "data": _b64(b"jpeg")}])]
    [notice] = _notices(events)
    assert "image 1 could not be written" in notice
    assert _texts(events)[-1] == "ok"


async def test_a_model_that_takes_no_images_is_not_handed_one(monkeypatch):
    """A picture put in front of a model that cannot read it breaks the route
    for every later turn. When the proxy says so, the operator is told the
    image did not reach the model and the turn carries no path."""
    _state()
    _listing(monkeypatch, [{"id": "m", "accepts_images": False}])
    seen = _capture_task(monkeypatch, [_report("ok")])
    events = [ev async for ev in impl.send(
        "s1", "look", images=[{"media_type": "image/jpeg", "data": _b64(b"jpeg")}])]
    [notice] = _notices(events)
    assert "m takes no image input" in notice
    assert _named(seen["task"], ".jpg") == []
