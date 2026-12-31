"""One mind server runs every harness, and each session runs on its own.

The adapters under test are the real templates, imported side by side. What
is faked is where the process stops being ours: the subprocess a turn
spawns, the tmux CLI and the pty client a terminal attaches, and the HTTP the
mind speaks to the inference proxy and the gateway.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

import runtime_config

MIND = "harnesstest"
MIND_ID = "0b0b0b0b-0000-4000-8000-000000000001"
RUNTIME = f"""\
name: {MIND}
mind_id: {MIND_ID}
harness: claude_cli
default_model: claude-opus-5
gateway_url: http://{MIND}:8421
# The model's own window, the fallback when the proxy declares none.
model_context_window: 131072
"""


# ---------------------------------------------------------------------------
# Transport fakes
# ---------------------------------------------------------------------------

class _Stream:
    """A subprocess pipe: lines appear when the fake process writes them."""

    def __init__(self, lines=None):
        self.lines: list[bytes] = list(lines or [])
        self.closed = False

    async def readline(self) -> bytes:
        while not self.lines:
            if self.closed:
                return b""
            await asyncio.sleep(0.01)
        return self.lines.pop(0)

    async def read(self) -> bytes:
        out = b"".join(self.lines)
        self.lines.clear()
        return out

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


class _Stdin:
    def __init__(self, proc: "_Proc"):
        self.proc = proc
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data
        self.proc.on_input(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


def _jsonl(*events) -> list[bytes]:
    return [json.dumps(e).encode() + b"\n" for e in events]


class _Proc:
    """The harness process each adapter starts, answering as that CLI does."""

    #: How the next codex turns end, in order: "ok" or "fail".
    codex_outcomes: list[str] = []
    #: How the next dsh turns end: the outcome their report names, or the
    #: report's own fields.
    dsh_outcomes: list = []
    #: The result event the next claude turns end on, in order.
    claude_results: list[dict] = []

    def __init__(self, argv: list[str]):
        self.argv = argv
        self.pid = 4321
        self.returncode = None
        self.stdin = _Stdin(self)
        self.stderr = _Stream()
        self.stderr.closed = True
        self.stdout = _Stream()
        self.task_text = ""
        if argv[0] == "codex":
            outcome = _Proc.codex_outcomes.pop(0) if _Proc.codex_outcomes else "ok"
            ending = ({"type": "turn.completed"} if outcome == "ok" else
                      {"type": "turn.failed", "error": {"message": "upstream 500"}})
            self.stdout.lines = _jsonl(
                {"type": "thread.started", "thread_id": "01a10000-0000-7000-8000-00000000c0de"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "codex here"}},
                ending,
            )
            self.stdout.closed = True
        elif argv[0] != "claude":
            # dsh: the task travels in a file, read before the turn deletes it.
            self.task_text = Path(argv[argv.index("--task-file") + 1]).read_text()
            outcome = _Proc.dsh_outcomes.pop(0) if _Proc.dsh_outcomes else "completed"
            if isinstance(outcome, dict):
                report = {"sessionId": "conv-1", "text": "dsh here", "traffic": {}, **outcome}
            else:
                report = {"sessionId": "conv-1", "outcome": outcome,
                          "text": "dsh here", "traffic": {}}
            self.stdout.lines = _jsonl(report)
            self.stdout.closed = True

    def on_input(self, data: bytes) -> None:
        # claude: one stream-json user message in, one result out.
        if self.argv[0] == "claude":
            result = (_Proc.claude_results.pop(0) if _Proc.claude_results
                      else {"type": "result", "is_error": False})
            self.stdout.lines += _jsonl(
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "claude here"}]}},
                result,
            )

    async def wait(self) -> int:
        self.returncode = 0
        return 0

    def send_signal(self, _sig) -> None:
        return None


#: Every model these tests spawn on, offered by default under every harness.
_OFFERED = ("some-model", "gpt", "qwen", "m", "gpt-5.6-terra", "qwen35-131k", "gpt-old",
            "gpt-new", "claude-opus-5", "claude-haiku-5")


class _Http:
    """aiohttp, as far as the proxy listing and the gateway are concerned."""

    def __init__(self, listings: dict[str, list[dict]] | None = None,
                 carry_forward: str = ""):
        self.listings = listings or {
            harness: [{"id": model, "context_window": 131_072} for model in _OFFERED]
            for harness in ("claude", "codex", "dsh")
        }
        self.carry_forward = carry_forward
        self.posts: list[tuple[str, dict]] = []

    def session(self, *args, **kwargs):
        return _HttpSession(self)


class _HttpResponse:
    def __init__(self, status: int, payload):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def read(self):
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _HttpSession:
    def __init__(self, http: _Http):
        self.http = http

    def get(self, url, params=None, **_kwargs):
        if "/v1/models" in url:
            harness = parse_qs(urlparse(url).query)["harness"][0]
            return _HttpResponse(200, {"data": self.http.listings.get(harness, [])})
        if url.endswith("/carry-forward"):
            return _HttpResponse(200, {"carry_forward": self.http.carry_forward})
        return _HttpResponse(404, {})

    def post(self, url, json=None, **_kwargs):
        self.http.posts.append((url, json))
        return _HttpResponse(200, {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Tmux:
    """The tmux CLI: remembers which sessions exist and every command run."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.live: set[str] = set()

    def run(self, argv, **_kwargs):
        args = list(argv)
        if args[:1] != ["tmux"]:
            raise AssertionError(f"unexpected subprocess {args}")
        args = args[3:]  # tmux -L <socket>
        self.calls.append(args)
        code = 0
        if "has-session" in args:
            code = 0 if args[-1].lstrip("=") in self.live else 1
        elif "new-session" in args:
            self.live.add(args[args.index("-s") + 1])
        elif "kill-session" in args:
            target = args[-1].lstrip("=")
            code = 0 if target in self.live else 1
            self.live.discard(target)
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")

    def pane(self) -> list[str]:
        call = next(c for c in self.calls if "new-session" in c)
        return call[call.index("--") + 1:]

    def respawned(self) -> list[str]:
        call = next(c for c in self.calls if "respawn-pane" in c)
        return call[call.index("--") + 1:]


class _Client:
    pid = 777

    def __init__(self, *args, **kwargs):
        pass

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def mind_file(tmp_path, monkeypatch):
    mind_dir = tmp_path / "minds" / MIND
    mind_dir.mkdir(parents=True)
    path = mind_dir / "runtime.yaml"
    path.write_text(RUNTIME)
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
    return path


@pytest.fixture()
def server(mind_file, tmp_path, monkeypatch):
    monkeypatch.setenv("MIND_ID", MIND_ID)
    monkeypatch.setenv("MIND_NAME", MIND)
    monkeypatch.setenv("MIND_KEY", "s3cret")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-home"))
    # The CLIs a per-turn spawn checks for before it answers.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text("#!/bin/sh\n")
    (bin_dir / "codex").chmod(0o755)
    (bin_dir / "dsh.js").write_text("")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("DSH_BIN", str(bin_dir / "dsh.js"))
    monkeypatch.setenv("OPENAI_API_KEY", "hmp-test")
    monkeypatch.setenv("DSH_PROXY_BASE_URL", "http://proxy.test:8899")
    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test:8899")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    import mind_server
    mind_server = importlib.reload(mind_server)
    monkeypatch.setattr(mind_server, "_setup_config_dir", lambda: None)
    # Each template reads MIND_NAME once, when first imported — which in a
    # suite is whenever some other test file got there first. Production
    # imports all three under one environment; so does this.
    for adapter in mind_server._ADAPTERS.values():
        monkeypatch.setattr(adapter, "MIND_NAME", MIND)
        monkeypatch.setattr(adapter, "TMUX_SOCKET", f"{MIND}-terminal")
    codex = mind_server._ADAPTERS["codex"]
    # Codex binds its home at import; point every path under it at the test's.
    monkeypatch.setattr(codex, "CODEX_HOME", tmp_path / "codex")
    monkeypatch.setattr(codex, "_THREAD_MAP_PATH", tmp_path / "codex" / "thread-map.json")
    monkeypatch.setattr(codex, "THREADS", {})
    yield mind_server
    mind_server._sessions.clear()
    for session_id in list(mind_server._ptys):
        mind_server._teardown_pty(session_id)


@pytest.fixture()
def spawned(monkeypatch):
    procs: list[_Proc] = []

    _Proc.codex_outcomes = []
    _Proc.dsh_outcomes = []
    _Proc.claude_results = []

    async def create_subprocess_exec(*argv, **kwargs):
        proc = _Proc(list(argv))
        proc.env = kwargs.get("env") or {}
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    return procs


@pytest.fixture()
def http(monkeypatch):
    fake = _Http()
    import aiohttp
    monkeypatch.setattr(aiohttp, "ClientSession", fake.session)
    return fake


@pytest.fixture()
def tmux(monkeypatch):
    fake = _Tmux()
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(subprocess, "Popen", _Client)
    return fake


class _Request:
    def __init__(self, body: dict):
        self._body = body

    async def json(self):
        return self._body


async def _turn(server, session_id: str, content: str) -> str:
    response = await server.send_message(session_id, _Request({"content": content}))
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
    return "".join(chunks)


async def _settle(predicate, timeout: float = 2.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)


# ---------------------------------------------------------------------------
# 17 — a chat session runs on the adapter its harness names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("harness,binary,reply", [
    ("claude", "claude", "claude here"),
    ("codex", "codex", "codex here"),
    ("dsh", "dsh.js", "dsh here"),
])
async def test_a_chat_session_runs_on_the_adapter_its_harness_names(
    server, spawned, http, harness, binary, reply
):
    created = await server.create_session(_Request({
        "session_id": f"sess-{harness}", "model": "some-model", "resume_sid": "conv-1",
        "harness": harness, "system_prompt_blocks": "<soul>me</soul>",
        "opening_turn": "HANDOVER: what came before",
    }))
    stream = await _turn(server, f"sess-{harness}", "and now?")

    assert created["harness"] == harness
    assert Path(spawned[0].argv[0]).name == binary
    assert reply in stream
    # The handover rides in front of the first message, whatever the harness.
    if harness == "claude":
        message = json.loads(spawned[0].stdin.data.decode().splitlines()[0])
        sent = message["message"]["content"][-1]["text"]
    else:
        sent = spawned[0].stdin.data.decode() or spawned[0].task_text
    assert "HANDOVER: what came before\n\n---\n\nand now?" in sent


@pytest.mark.parametrize("harness", ["claude", "codex", "dsh"])
@pytest.mark.parametrize("surface,expected", [
    ("telegram:11111111", "telegram"),
    ("discord:22222222", "discord"),
    ("terminal:33333333", "console"),
    ("terminal", "console"),
    ("web", "console"),
    ("", None),
])
async def test_a_chat_process_is_told_which_surface_it_serves(
    server, spawned, http, monkeypatch, harness, surface, expected,
):
    """Its hooks read HIVE_SURFACE: the per-turn context tells the model where
    a message arrived, and the gateway learns a harness's own overhead only
    from a report naming the surface the conversation opened in. The label is
    the prefix of the raw ``surface`` address the gateway names. A chat
    process is never told it is a pane — every hook reads "terminal" as one —
    and never keeps a value the mind's own environment happened to carry."""
    monkeypatch.setenv("HIVE_SURFACE", "stale-inherited")
    body = {"session_id": f"sess-{harness}", "model": "some-model", "resume_sid": "conv-1",
            "harness": harness, "client_ref": "123", "surface": surface,
            "surface_id": "123"}
    await server.create_session(_Request(body))
    await _turn(server, f"sess-{harness}", "hello")

    assert spawned[-1].env.get("HIVE_SURFACE") == expected


async def test_the_handover_is_delivered_once(server, spawned, http):
    await server.create_session(_Request({
        "session_id": "sess-once", "model": "m", "resume_sid": "conv-1",
        "harness": "claude", "opening_turn": "HANDOVER",
    }))
    await _turn(server, "sess-once", "first")
    await _turn(server, "sess-once", "second")

    messages = [json.loads(line) for line in spawned[0].stdin.data.decode().splitlines()]
    texts = [m["message"]["content"][-1]["text"] for m in messages]
    assert texts == ["HANDOVER\n\n---\n\nfirst", "second"]


async def test_a_spawn_naming_an_unknown_harness_is_refused(server, spawned, http):
    response = await server.create_session(_Request({
        "session_id": "s", "model": "m", "resume_sid": "c", "harness": "hermes",
    }))

    assert response.status_code == 400
    assert spawned == []


# ---------------------------------------------------------------------------
# 18 — a terminal attach opens the harness's CLI with the stored handover
# ---------------------------------------------------------------------------

def _seed_of(pane: list[str]) -> str:
    """The seed file a pane's shell reads, and what it holds."""
    script = pane[2]
    path = script.split("seed=$(cat ", 1)[1].split(")", 1)[0].strip("'")
    return Path(path).read_text()


async def test_a_claude_attach_opens_claude_with_the_handover_as_its_opening_turn(
    server, http, tmux
):
    http.carry_forward = "HANDOVER for claude"

    await server._open_pty_session_seeded("s1", "claude-opus-5", "conv-1", 80, 24,
                                          harness="claude")

    pane = tmux.pane()
    assert pane[:2] == ["/bin/sh", "-c"]
    assert "exec claude " in pane[2]
    # An opening user turn, not a system prompt the pane never submits.
    assert '"$seed"' in pane[2] and '--append-system-prompt "$seed"' not in pane[2]
    assert _seed_of(pane) == "HANDOVER for claude"


async def test_a_codex_attach_opens_codex_with_the_handover(server, http, tmux):
    http.carry_forward = "HANDOVER for codex"

    await server._open_pty_session_seeded("s1", "gpt-5.6-terra", "conv-1", 80, 24,
                                          harness="codex")

    pane = tmux.pane()
    assert "exec codex " in pane[2]
    assert "--model gpt-5.6-terra" in pane[2]
    assert _seed_of(pane) == "HANDOVER for codex"


async def test_a_dsh_attach_opens_dsh_with_the_handover_as_a_turn(server, http, tmux):
    http.carry_forward = "HANDOVER for dsh"

    await server._open_pty_session_seeded("s1", "qwen35-131k", "conv-1", 80, 24,
                                          harness="dsh")

    pane = tmux.pane()
    assert Path(pane[0]).name == "dsh.js"
    assert pane[pane.index("--session-id") + 1] == "conv-1"
    assert "--context-as-turn" in pane
    assert Path(pane[pane.index("--context-file") + 1]).read_text() == "HANDOVER for dsh"


async def test_an_attach_on_a_new_harness_replaces_the_old_pane(server, http, tmux):
    await server._open_pty_session_seeded("s1", "claude-opus-5", "conv-1", 80, 24,
                                          harness="claude")
    await server._open_pty_session_seeded("s1", "gpt-5.6-terra", "conv-2", 80, 24,
                                          harness="codex")

    kills = [c for c in tmux.calls if "kill-session" in c]
    starts = [c for c in tmux.calls if "new-session" in c]
    assert len(kills) == 1 and len(starts) == 2
    assert starts[1][starts[1].index("--") + 1] == "codex"
    assert server._ptys["s1"].harness == "codex"


# ---------------------------------------------------------------------------
# 19 — a codex pane runs the model it is handed
# ---------------------------------------------------------------------------

async def test_a_codex_pane_rotation_runs_the_model_it_is_handed(server, http, tmux):
    codex = server._ADAPTERS["codex"]
    await server._open_pty_session_seeded("s1", "gpt-old", "conv-1", 80, 24,
                                          harness="codex")

    rotated = codex.rotate_pty_session(session_id="s1", new_conversation_id="conv-2",
                                       model="gpt-new", effort="high")

    respawned = " ".join(tmux.respawned())
    assert rotated is True
    assert "--model gpt-new" in respawned
    assert "gpt-old" not in respawned
    assert 'model_reasoning_effort="high"' in respawned


# ---------------------------------------------------------------------------
# 20 — the default harness lands with a model it offers, or not at all
# ---------------------------------------------------------------------------

def test_setting_the_default_harness_with_a_model_it_offers_writes_both(
    server, http, mind_file
):
    http.listings = {"codex": [{"id": "gpt-5.6-terra", "context_window": 272000}],
                     "claude": [{"id": "claude-opus-5"}]}
    client = TestClient(server.app, raise_server_exceptions=False)

    response = client.patch("/runtime", json={"harness": "codex",
                                              "default_model": "gpt-5.6-terra"},
                            headers={"Authorization": "Bearer s3cret"})

    written = runtime_config.load_runtime(MIND)
    assert response.status_code == 200
    assert written["harness"] == "codex_cli"
    assert written["default_model"] == "gpt-5.6-terra"
    assert written["model_context_window"] == 272000


def test_setting_the_default_harness_with_a_model_it_lacks_writes_nothing(
    server, http, mind_file
):
    http.listings = {"dsh": [{"id": "qwen35-131k"}],
                     "claude": [{"id": "claude-opus-5"}]}
    before = mind_file.read_text()
    client = TestClient(server.app, raise_server_exceptions=False)

    refused = client.patch("/runtime", json={"harness": "dsh",
                                             "default_model": "claude-opus-5"},
                           headers={"Authorization": "Bearer s3cret"})
    bare = client.patch("/runtime", json={"harness": "dsh"},
                        headers={"Authorization": "Bearer s3cret"})

    assert refused.status_code == 409
    assert bare.status_code == 400
    assert mind_file.read_text() == before


# ---------------------------------------------------------------------------
# 21 — the window reported for a conversation follows its current model
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("harness,model,window,percent", [
    ("claude", "claude-haiku-5", 200_000, 70),
    ("codex", "gpt-5.6-terra", 272_000, 45),
    ("dsh", "qwen35-131k", 131_072, 60),
])
async def test_every_chat_spawn_carries_its_model_s_window_and_this_mind_s_threshold(
    server, spawned, http, mind_file, harness, model, window, percent
):
    """The window is the model's, off the proxy's row; the percentage is this
    mind's own line, whatever percentage a proxy row still names."""
    mind_file.write_text(mind_file.read_text() + "rotation_threshold_percent: 35\n")
    http.listings = {"claude": [{"id": "claude-opus-5", "context_window": 1_000_000,
                                 "rotation_threshold_percent": 30},
                                {"id": "claude-haiku-5", "context_window": 200_000,
                                 "rotation_threshold_percent": 70}],
                     "codex": [{"id": "gpt-5.6-terra", "context_window": 272_000,
                                "rotation_threshold_percent": 45}],
                     "dsh": [{"id": "qwen35-131k", "context_window": 131_072,
                              "rotation_threshold_percent": 60}]}

    await server.create_session(_Request({
        "session_id": "s", "model": model, "resume_sid": "c1", "harness": harness}))
    await _turn(server, "s", "hi")

    assert spawned[0].env["HIVE_MODEL_CONTEXT_WINDOW"] == str(window)
    assert spawned[0].env["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(window * 35 // 100)


@pytest.mark.parametrize("harness,model", [
    ("claude", "claude-haiku-5"), ("codex", "gpt-5.6-terra"), ("dsh", "qwen35-131k"),
])
async def test_a_mind_with_no_percentage_line_is_handed_the_whole_window(
    server, spawned, http, harness, model
):
    """No line is a hundred percent, and a percentage on the proxy's row does
    not stand in for one."""
    http.listings = {harness: [{"id": model, "context_window": 200_000,
                                "rotation_threshold_percent": 30}]}

    await server.create_session(_Request({
        "session_id": "s", "model": model, "resume_sid": "c1", "harness": harness}))
    await _turn(server, "s", "hi")

    assert spawned[0].env["HIVE_MODEL_CONTEXT_WINDOW"] == "200000"
    assert spawned[0].env["HIVE_ROTATION_THRESHOLD_TOKENS"] == "200000"


@pytest.mark.parametrize("line", ['"30"', "30.5", "0", "101", "true"])
async def test_a_line_that_is_not_a_percentage_hands_over_the_window_and_no_threshold(
    server, spawned, http, mind_file, line
):
    """A bad line is never read as the default: the conversation keeps its
    window and is rotated on size by nothing."""
    mind_file.write_text(mind_file.read_text() + f"rotation_threshold_percent: {line}\n")
    http.listings = {"codex": [{"id": "gpt-5.6-terra", "context_window": 272_000,
                                "rotation_threshold_percent": 30}]}

    await server.create_session(_Request({
        "session_id": "s", "model": "gpt-5.6-terra", "resume_sid": "c1",
        "harness": "codex"}))
    await _turn(server, "s", "hi")

    assert spawned[0].env["HIVE_MODEL_CONTEXT_WINDOW"] == "272000"
    assert "HIVE_ROTATION_THRESHOLD_TOKENS" not in spawned[0].env


def test_the_card_reports_no_threshold_for_a_model_the_proxy_does_not_list(
    server, http, mind_file
):
    """The card says what a new conversation would be given: for a model the
    proxy lists no window for, that is nothing, whatever the file remembers."""
    mind_file.write_text(mind_file.read_text() + "rotation_threshold_percent: 30\n")
    http.listings = {"claude": [{"id": "claude-haiku-5", "context_window": 200_000}]}
    client = TestClient(server.app, raise_server_exceptions=False)

    body = client.get("/runtime/settings", headers={"Authorization": "Bearer s3cret"}).json()

    assert body["rotation_threshold_percent"] == 30
    assert body["rotation_threshold_tokens"] is None
    assert body["rotation_threshold_status"] == "unavailable"


async def test_a_percentage_saved_on_the_settings_route_sizes_the_next_conversation(
    server, spawned, http
):
    """What the card saves is what the next conversation is spawned with, and
    what the route answers with."""
    http.listings = {"claude": [{"id": "claude-opus-5", "context_window": 1_000_000,
                                 "rotation_threshold_percent": 30}]}
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}

    before = client.get("/runtime/settings", headers=auth).json()
    saved = client.patch("/runtime/settings",
                         json={"settings": {"rotation_threshold_percent": 45}},
                         headers=auth)
    await server.create_session(_Request({
        "session_id": "s", "model": "claude-opus-5", "resume_sid": "c1",
        "harness": "claude"}))
    await _turn(server, "s", "hi")

    assert (before["rotation_threshold_percent"], before["rotation_threshold_tokens"]) == (
        100, 1_000_000)
    assert saved.status_code == 200
    assert saved.json()["rotation_threshold_percent"] == 45
    assert saved.json()["rotation_threshold_status"] == "known"
    assert saved.json()["rotation_threshold_tokens"] == 1_000_000 * 45 // 100
    assert spawned[0].env["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(1_000_000 * 45 // 100)


async def test_a_model_the_proxy_has_not_measured_carries_no_window(server, spawned, http):
    http.listings = {"claude": [{"id": "claude-haiku-5"}]}

    await server.create_session(_Request({
        "session_id": "s", "model": "claude-haiku-5", "resume_sid": "c1",
        "harness": "claude"}))

    assert "HIVE_MODEL_CONTEXT_WINDOW" not in spawned[0].env


async def test_a_window_the_proxy_could_not_give_at_spawn_is_asked_again_per_turn(
    server, spawned, http
):
    """A failed window lookup is not remembered.

    The proxy not answering when the conversation started must not leave
    every later turn without a window: the turn asks again, and runs on the
    window of the model it is on.
    """
    http.listings = {"codex": [{"id": "gpt-5.6-terra"}]}
    await server.create_session(_Request({
        "session_id": "s", "model": "gpt-5.6-terra", "resume_sid": "c1",
        "harness": "codex"}))

    http.listings = {"codex": [{"id": "gpt-5.6-terra", "context_window": 272_000,
                                "rotation_threshold_percent": 50}]}
    await _turn(server, "s", "hi")

    assert spawned[0].env["HIVE_MODEL_CONTEXT_WINDOW"] == "272000"
    assert spawned[0].env["HIVE_ROTATION_THRESHOLD_TOKENS"] == "272000"


async def test_a_per_turn_lookup_that_failed_is_asked_again_on_the_next_turn(
    server, spawned, http
):
    """A turn that ran without a window does not leave the next one without."""
    http.listings = {"codex": [{"id": "gpt-5.6-terra"}]}
    await server.create_session(_Request({
        "session_id": "s", "model": "gpt-5.6-terra", "resume_sid": "c1",
        "harness": "codex"}))
    await _turn(server, "s", "first")

    http.listings = {"codex": [{"id": "gpt-5.6-terra", "context_window": 272_000}]}
    await _turn(server, "s", "second")

    assert "HIVE_MODEL_CONTEXT_WINDOW" not in spawned[0].env
    assert spawned[1].env["HIVE_MODEL_CONTEXT_WINDOW"] == "272000"


async def test_a_dsh_conversation_switched_model_runs_on_the_new_model_s_window(
    server, spawned, http
):
    """After a switch the turn is sized for the model it now runs.

    The new model's window was not to be had when the switch respawned the
    session; the turn reads it then, and never the old model's or the
    default's.
    """
    http.listings = {"dsh": [{"id": "qwen35-131k", "context_window": 131_072}]}
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen35-131k", "resume_sid": "c1", "harness": "dsh"}))
    await _turn(server, "s", "on qwen")

    http.listings = {"dsh": [{"id": "glm-5.3"}]}
    await server.kill_session("s")
    await server.create_session(_Request({
        "session_id": "s", "model": "glm-5.3", "resume_sid": "c1", "harness": "dsh"}))
    http.listings = {"dsh": [{"id": "glm-5.3", "context_window": 200_000,
                              "rotation_threshold_percent": 40}]}
    await _turn(server, "s", "on glm")

    assert spawned[-1].env["DSH_MODEL"] == "glm-5.3"
    assert spawned[-1].env["DSH_MODEL_CONTEXT_WINDOW"] == "200000"
    assert spawned[-1].env["HIVE_MODEL_CONTEXT_WINDOW"] == "200000"
    assert spawned[-1].env["HIVE_ROTATION_THRESHOLD_TOKENS"] == "200000"


async def test_a_dsh_turn_is_a_goal_only_when_its_dispatch_asks(
    server, spawned, http, mind_file
):
    """runtime.yaml's goal_rounds caps a goal; it never makes a message one."""
    mind_file.write_text(mind_file.read_text() + "goal_rounds: 5\n")
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c1", "harness": "dsh"}))

    await _turn(server, "s", "a question")
    response = await server.send_message("s", _Request({"content": "build it",
                                                        "goal_rounds": 9}))
    async for _chunk in response.body_iterator:
        pass

    asked, goal = spawned[0].argv, spawned[1].argv
    assert "--goal-rounds" not in asked
    assert goal[goal.index("--goal-rounds") + 1] == "5"


async def test_a_dsh_turn_never_borrows_the_default_model_s_window(server, spawned, http):
    """runtime.yaml's window is the default model's, never this turn's.

    The file here carries one; a dsh turn on a model the proxy names no
    window for is refused rather than sized against it.
    """
    http.listings = {"dsh": [{"id": "glm-5.3"}]}
    await server.create_session(_Request({
        "session_id": "s", "model": "glm-5.3", "resume_sid": "c1", "harness": "dsh"}))

    streamed = await _turn(server, "s", "hi")

    result = [json.loads(chunk[len("data: "):]) for chunk in streamed.split("\n\n")
              if chunk.startswith("data: ")][-1]
    assert result["error_code"] == "MIND_MISCONFIGURED"
    assert spawned == []


async def test_a_claude_turn_that_overflowed_is_coded_for_the_gateway(server, spawned, http):
    """The gateway rotates on CONTEXT_WINDOW_EXCEEDED and never reads the text."""
    _Proc.claude_results = [{"type": "result", "subtype": "success", "is_error": True,
                             "result": "Prompt is too long"}]
    await server.create_session(_Request({
        "session_id": "s", "model": "claude-opus-5", "resume_sid": "c1",
        "harness": "claude"}))

    streamed = await _turn(server, "s", "hi")

    result = [json.loads(chunk[len("data: "):]) for chunk in streamed.split("\n\n")
              if chunk.startswith("data: ")][-1]
    assert result["type"] == "result"
    assert result["error_code"] == "CONTEXT_WINDOW_EXCEEDED"


def _result_of(streamed: str) -> dict:
    return [json.loads(chunk[len("data: "):]) for chunk in streamed.split("\n\n")
            if chunk.startswith("data: ")][-1]


async def test_a_dsh_goal_run_stopped_for_rotation_relays_the_goal(server, spawned, http):
    """rotation_needed is the gateway's to act on: unfinished, not failed.

    The gateway rotates once and re-dispatches the goal, which it can only do
    with the objective and the rounds left in hand.
    """
    goal = {"objective": "ship the build", "roundsLeft": 2}
    _Proc.dsh_outcomes = [{"outcome": "rotation_needed", "goal": goal}]
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c1", "harness": "dsh"}))

    result = _result_of(await _turn(server, "s", "go"))

    assert result["stop_reason"] == "rotation_needed"
    assert result["rotation_needed"] is True
    assert result["goal"] == goal
    assert result["is_error"] is False


async def test_a_dsh_overflow_is_coded_whatever_the_provider_called_it(
    server, spawned, http
):
    _Proc.dsh_outcomes = [{"outcome": "error", "error": {
        "code": "PROVIDER_ERROR",
        "message": "This model's maximum context length is 131072 tokens"}}]
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c1", "harness": "dsh"}))

    result = _result_of(await _turn(server, "s", "go"))

    assert result["error_code"] == "CONTEXT_WINDOW_EXCEEDED"


def _pane_env(call: list[str]) -> dict[str, str]:
    head = call[:call.index("--")]
    return dict(head[i + 1].split("=", 1) for i, arg in enumerate(head) if arg == "-e")


@pytest.mark.parametrize("harness,first,second", [
    ("claude", ("claude-opus-5", 1_000_000, 30), ("claude-haiku-5", 200_000, 70)),
    ("codex", ("gpt-5.6-terra", 272_000, 45), ("gpt-5.6-mini", 128_000, 60)),
    ("dsh", ("qwen35-131k", 131_072, 50), ("glm-5.3", 200_000, 40)),
])
async def test_a_pane_and_its_rotation_carry_the_window_of_the_model_they_run(
    server, http, tmux, mind_file, harness, first, second
):
    mind_file.write_text(mind_file.read_text() + "rotation_threshold_percent: 35\n")
    http.listings = {harness: [
        {"id": model, "context_window": window, "rotation_threshold_percent": percent}
        for model, window, percent in (first, second)]}

    await server._open_pty_session_seeded("s", first[0], "c1", 80, 24, harness=harness)
    rotation = await server.rotate_pty("s", _Request({
        "new_conversation_id": "c2", "model": second[0]}))

    started = next(c for c in tmux.calls if "new-session" in c)
    respawned = next(c for c in tmux.calls if "respawn-pane" in c)
    assert rotation["rotated"] is True
    assert _pane_env(started)["HIVE_MODEL_CONTEXT_WINDOW"] == str(first[1])
    assert _pane_env(respawned)["HIVE_MODEL_CONTEXT_WINDOW"] == str(second[1])
    assert _pane_env(started)["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(
        first[1] * 35 // 100)
    assert _pane_env(respawned)["HIVE_ROTATION_THRESHOLD_TOKENS"] == str(
        second[1] * 35 // 100)


# ---------------------------------------------------------------------------
# The contract routes
# ---------------------------------------------------------------------------

def test_the_harness_listing_and_the_handover_need_the_admin_token(server):
    client = TestClient(server.app, raise_server_exceptions=False)

    assert client.get("/harnesses").status_code == 401
    assert client.post("/handover", json={"harness": "claude"}).status_code == 401
    listed = client.get("/harnesses", headers={"Authorization": "Bearer s3cret"}).json()
    assert {row["name"] for row in listed["harnesses"]} == {"claude", "codex", "dsh"}
    assert listed["default"] == "claude"


def test_the_gateway_reaches_the_routes_it_calls_on_a_switch_with_this_minds_own_credential(
    server, monkeypatch,
):
    """DECIDED 2026-11-15, Daniel: a mind not owned by him never reaches his
    credentials. So the gateway calls these with this mind's session
    credential, not the hive's admin one, and the mind must answer it; a
    caller holding neither is still refused."""
    from tests.conftest import session_auth

    import skills_sync
    monkeypatch.setattr(skills_sync, "check_all", lambda: {"rendered": 1}, raising=False)

    async def catalog(*_a, **_kw):
        return []

    monkeypatch.setattr(server.models_api, "build_catalog", catalog)
    client = TestClient(server.app, raise_server_exceptions=False)
    stranger = {"Authorization": "Bearer someone-else"}
    calls = {
        "/models": lambda h: client.get("/models", headers=h),
        "/harnesses": lambda h: client.get("/harnesses", headers=h),
        "/skills/check": lambda h: client.post("/skills/check", headers=h),
        "/handover": lambda h: client.post("/handover", headers=h, json={
            "harness": "claude", "conversation_id": "conv-none", "summary": "s",
            "harness_sid": None, "budget_bytes": 1000}),
    }
    for route, call in calls.items():
        assert call(session_auth()).status_code == 200, route
        assert call(stranger).status_code == 401, route


def test_a_conversation_with_no_transcript_yet_hands_over_an_empty_text(server):
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}

    bare = client.post("/handover", headers=auth, json={
        "harness": "dsh", "conversation_id": "never-spoke", "summary": "",
        "budget_bytes": 4000})
    summarised = client.post("/handover", headers=auth, json={
        "harness": "dsh", "conversation_id": "never-spoke", "summary": "the gist",
        "budget_bytes": 4000})

    assert bare.status_code == 200 and bare.json() == {"text": ""}
    assert summarised.status_code == 200
    assert summarised.json()["text"].endswith("the gist")


def test_an_unreadable_transcript_with_no_summary_is_a_422(server, tmp_path):
    import transcript

    cwd = server._dsh_spawn_cwd()
    directory = transcript.dsh_session_dir("garbled", cwd, tmp_path / "dsh-home")
    directory.mkdir(parents=True)
    (directory / "session.jsonl").write_text("this is not a dsh log\n")
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}

    refused = client.post("/handover", headers=auth, json={
        "harness": "dsh", "conversation_id": "garbled", "summary": "", "budget_bytes": 4000})
    summarised = client.post("/handover", headers=auth, json={
        "harness": "dsh", "conversation_id": "garbled", "summary": "the gist",
        "budget_bytes": 4000})

    assert refused.status_code == 422
    assert refused.json() == {"detail": "unreadable"}
    assert summarised.status_code == 200
    assert summarised.json()["text"].endswith("the gist")


def test_the_model_listing_asks_for_the_harness_named(server, http):
    http.listings = {"dsh": [{"id": "qwen35-131k"}], "claude": [{"id": "claude-opus-5"}]}
    client = TestClient(server.app, raise_server_exceptions=False)

    listed = client.get("/models?harness=dsh", headers={"Authorization": "Bearer s3cret"})

    assert [row["name"] for row in listed.json()["models"]] == ["qwen35-131k"]


async def test_deleting_with_forget_thread_drops_the_codex_thread(server, http, tmux):
    """A pane-only codex session keeps its thread across an ordinary close —
    the next attach resumes it — and loses it when a switch says to forget."""
    codex = server._ADAPTERS["codex"]
    thread = "01a10000-0000-7000-8000-00000000c0de"
    for session_id in ("s-kept", "s-switched"):
        await server._open_pty_session_seeded(session_id, "gpt", "c", 80, 24,
                                              harness="codex")
        codex.THREADS[session_id] = thread

    await server.kill_session("s-kept")
    await server.kill_session("s-switched", forget_thread=1)

    assert codex.THREADS.get("s-kept") == thread
    assert "s-switched" not in codex.THREADS


# ---------------------------------------------------------------------------
# Grill round 1
# ---------------------------------------------------------------------------

async def test_a_failed_first_turn_keeps_the_handover_for_the_next_send(
    server, spawned, http
):
    _Proc.codex_outcomes = ["fail", "ok", "ok"]
    await server.create_session(_Request({
        "session_id": "s", "model": "gpt", "resume_sid": "c", "harness": "codex",
        "opening_turn": "HANDOVER"}))

    for message in ("one", "two", "three"):
        await _turn(server, "s", message)

    sent = [proc.stdin.data.decode() for proc in spawned]
    assert sent[0].endswith("HANDOVER\n\n---\n\none")
    # codex dropped the failed thread; the fresh one still opens on the handover
    assert sent[1].endswith("HANDOVER\n\n---\n\ntwo")
    assert sent[2] == "three"


def test_a_conversation_with_turns_and_no_transcript_is_unreadable(server):
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}

    refused = client.post("/handover", headers=auth, json={
        "harness": "claude", "conversation_id": "lost-transcript", "summary": "",
        "had_turns": True})
    summarised = client.post("/handover", headers=auth, json={
        "harness": "claude", "conversation_id": "lost-transcript", "summary": "gist",
        "had_turns": True})

    assert refused.status_code == 422
    assert summarised.status_code == 200 and summarised.json()["text"].endswith("gist")






async def test_an_attach_tears_down_an_idle_chat_process_first(server, spawned, http, tmux):
    await server.create_session(_Request({
        "session_id": "s", "model": "claude-opus-5", "resume_sid": "c", "harness": "claude"}))
    chat = spawned[0]

    await server._open_pty_session_seeded("s", "claude-opus-5", "c", 80, 24, harness="claude")

    assert "s" not in server._sessions
    assert chat.returncode is not None
    assert "s" in server._ptys


async def test_a_switched_attach_on_the_shared_socket_is_cold_and_seeded(
    server, http, tmux
):
    """Every adapter names its tmux session the same on one socket, so the
    old harness's live pane would answer a liveness check for the new one."""
    await server._open_pty_session_seeded("s1", "claude-opus-5", "conv-1", 80, 24,
                                          harness="claude")
    names = {server._ADAPTERS[h].tmux_session_name("s1") for h in ("claude", "codex", "dsh")}
    http.carry_forward = "HANDOVER after the switch"

    await server._open_pty_session_seeded("s1", "gpt-5.6-terra", "conv-2", 80, 24,
                                          harness="codex")

    started = [c for c in tmux.calls if "new-session" in c]
    assert len(names) == 1
    assert len(started) == 2
    assert _seed_of(started[1][started[1].index("--") + 1:]) == "HANDOVER after the switch"


async def test_a_rotation_naming_another_harness_is_refused_and_the_pane_left(
    server, http, tmux
):
    await server._open_pty_session_seeded("s1", "gpt-5.6-terra", "c1", 80, 24,
                                          harness="codex")

    refused = await server.rotate_pty("s1", _Request({
        "new_conversation_id": "c2", "model": "claude-opus-5", "harness": "claude"}))

    assert refused.status_code == 409
    assert not [c for c in tmux.calls if "respawn-pane" in c]
    assert server._ptys["s1"].conversation_id == "c1"


@pytest.mark.parametrize("old,old_model,new,new_model", [
    ("codex", "gpt-5.6-terra", "claude", "claude-opus-5"),
    ("claude", "claude-opus-5", "codex", "gpt-5.6-terra"),
])
async def test_a_switch_respawns_the_pane_in_place_onto_the_new_harness(
    server, http, tmux, old, old_model, new, new_model
):
    await server._open_pty_session_seeded("s1", old_model, "c1", 80, 24, harness=old)

    answer = await server.rotate_pty("s1", _Request({
        "new_conversation_id": "c2", "model": new_model, "harness": new,
        "user_prompt": "HANDOVER TEXT", "switch": True}))

    assert answer["rotated"] is True
    pane = tmux.respawned()
    assert f"exec {new} " in pane[2]
    assert _seed_of(pane) == "HANDOVER TEXT"
    # In place: the tmux session the tile's client is attached to never ends.
    assert not [c for c in tmux.calls if "kill-session" in c]
    handle = server._ptys["s1"]
    assert (handle.harness, handle.conversation_id, handle.model) == (new, "c2", new_model)


async def test_a_rotation_without_a_model_keeps_the_last_named_rotation_s(
    server, http, tmux
):
    await server._open_pty_session_seeded("s1", "gpt-old", "c1", 80, 24, harness="codex")
    await server.rotate_pty("s1", _Request({
        "new_conversation_id": "c2", "model": "gpt-new", "effort": "high"}))

    await server.rotate_pty("s1", _Request({"new_conversation_id": "c3"}))

    last = " ".join([c for c in tmux.calls if "respawn-pane" in c][-1])
    assert "--model gpt-new" in last
    assert 'model_reasoning_effort="high"' in last


@pytest.mark.parametrize("present", [True, False])
async def test_dsh_runs_with_the_agent_overlay_only_when_it_exists(
    server, spawned, http, tmp_path, present
):
    overlay = tmp_path / "dsh-home" / "agents.patch.yml"
    if present:
        overlay.parent.mkdir(parents=True)
        overlay.write_text("tools: []\n")
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c", "harness": "dsh"}))
    await _turn(server, "s", "hi")

    argv = spawned[0].argv
    if present:
        assert argv[argv.index("--patch") + 1] == str(overlay)
    else:
        assert "--patch" not in argv


def test_the_skill_check_runs_the_render_pass_or_refuses(server, monkeypatch):
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}
    monkeypatch.delattr(server.skills_sync, "check_all", raising=False)

    missing = client.post("/skills/check", headers=auth)
    monkeypatch.setattr(server.skills_sync, "check_all",
                        lambda: {"rendered": ["remember"], "conflicts": []}, raising=False)
    ran = client.post("/skills/check", headers=auth)

    assert client.post("/skills/check").status_code == 401
    assert missing.status_code == 501
    assert ran.status_code == 200 and ran.json()["rendered"] == ["remember"]


def test_a_harness_whose_adapter_did_not_load_is_not_offered(server, monkeypatch, tmp_path):
    from tests.unit.test_harness_availability import HOOK_STEMS, _claude_settings, _scripts

    bin_js = tmp_path / "dsh.js"
    bin_js.write_text("")
    _claude_settings(tmp_path / "dsh-hookdir", _scripts(tmp_path / "dsh-hooks", HOOK_STEMS))
    monkeypatch.setenv("DSH_BIN", str(bin_js))
    monkeypatch.setenv("DSH_HOOKS_CONFIG", str(tmp_path / "dsh-hookdir" / "settings.json"))
    monkeypatch.setenv("OPENAI_BASE_URL", "http://proxy.test:8899/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "hmp-test")
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}

    loaded = {r["name"]: r for r in client.get("/harnesses", headers=auth).json()["harnesses"]}
    monkeypatch.delitem(server._ADAPTERS, "dsh")
    unloaded = {r["name"]: r for r in client.get("/harnesses", headers=auth).json()["harnesses"]}

    assert loaded["dsh"]["available"] is True
    assert unloaded["dsh"] == {"name": "dsh", "available": False,
                               "reason": "this mind could not load its adapter"}




# ---------------------------------------------------------------------------
# Grill round 2
# ---------------------------------------------------------------------------

def test_a_prior_handover_is_rendered_by_the_route(server):
    client = TestClient(server.app, raise_server_exceptions=False)

    rendered = client.post("/handover", headers={"Authorization": "Bearer s3cret"}, json={
        "harness": "dsh", "conversation_id": "never-spoke", "summary": "", "had_turns": False,
        "prior_handover": "THE HANDOVER STILL UNANSWERED", "budget_bytes": 8000})

    assert rendered.status_code == 200
    assert "THE HANDOVER STILL UNANSWERED" in rendered.json()["text"]


async def test_codex_resumes_the_thread_the_gateway_names_over_its_own_map(
    server, spawned, http
):
    codex = server._ADAPTERS["codex"]
    codex.THREADS["s"] = "01a1aaaa-0000-7000-8000-00000000abcd"   # the switch it abandoned
    restored = "01a1bbbb-0000-7000-8000-00000000beef"

    await server.create_session(_Request({
        "session_id": "s", "model": "gpt", "resume_sid": "c", "harness": "codex",
        "harness_sid": restored}))
    await _turn(server, "s", "back again")

    argv = spawned[0].argv
    assert argv[argv.index("resume") + 1] == restored


@pytest.mark.parametrize("harness,breakage,reason", [
    ("codex", "model", "codex does not offer not-listed"),
    ("codex", "home", "no codex home declared for this mind"),
    ("codex", "cli", "the codex CLI is not installed"),
    ("dsh", "login", "dsh needs an inference proxy endpoint and key"),
])
async def test_a_per_turn_spawn_that_cannot_start_is_refused_at_spawn(
    server, spawned, http, monkeypatch, tmp_path, harness, breakage, reason
):
    model = "gpt"
    if breakage == "model":
        model = "not-listed"
    elif breakage == "home":
        monkeypatch.delenv("CODEX_HOME")
    elif breakage == "cli":
        (tmp_path / "bin" / "codex").unlink()
        monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    elif breakage == "login":
        monkeypatch.delenv("OPENAI_API_KEY")
        monkeypatch.delenv("DSH_PROXY_BASE_URL")
        monkeypatch.delenv("INFERENCE_PROXY_URL")
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    refused = await server.create_session(_Request({
        "session_id": "s", "model": model, "resume_sid": "c", "harness": harness}))

    assert refused.status_code == 503
    assert json.loads(refused.body)["error"] == reason
    assert "s" not in server._sessions


async def test_the_codex_adapter_refuses_to_spawn_without_a_declared_home(server, monkeypatch):
    codex = server._ADAPTERS["codex"]
    monkeypatch.setattr(codex, "CODEX_HOME", None)

    with pytest.raises(codex.NoCodexHome):
        await codex.spawn(session_id="s", model="gpt", resume_sid="c")


def test_the_harness_listing_reports_an_undeclared_codex_home(server, monkeypatch):
    monkeypatch.delenv("CODEX_HOME")
    client = TestClient(server.app, raise_server_exceptions=False)

    rows = {r["name"]: r for r in client.get(
        "/harnesses", headers={"Authorization": "Bearer s3cret"}).json()["harnesses"]}

    assert rows["codex"]["reason"] == "no codex home declared for this mind"


def test_the_files_routes_act_on_the_harness_named(server, tmp_path):
    hooks = tmp_path / "codex" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "rotation_fire.sh").write_text("#!/bin/bash\n")
    client = TestClient(server.app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer s3cret"}

    named = client.get("/files/hooks?harness=codex", headers=auth).json()
    default = client.get("/files/hooks", headers=auth).json()

    assert any(f["path"] == "rotation_fire.sh" for f in named["files"])
    assert not any(f["path"] == "rotation_fire.sh" for f in default["files"])
    assert client.get("/files/hooks?harness=hermes", headers=auth).status_code >= 400


@pytest.mark.parametrize("declared", [False, True])
async def test_dsh_names_its_hooks_file_when_the_env_does_not(
    server, spawned, http, tmp_path, monkeypatch, declared
):
    hooks = tmp_path / "dsh-home" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "bash /m/hooks/home_hook.sh"}]}]}}))
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "bash /m/hooks/declared_hook.sh"}]}]}}))
    if declared:
        monkeypatch.setenv("DSH_HOOKS_CONFIG", str(elsewhere))
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c", "harness": "dsh"}))
    await _turn(server, "s", "hi")

    # Handed the file the role guard writes (feature 10.18), built from the
    # hooks file the env names, else the mind's own.
    handed = Path(spawned[0].env["DSH_HOOKS_CONFIG"])
    assert handed == tmp_path / "dsh-home" / "hooks.effective.json"
    text = handed.read_text()
    assert ("declared_hook" in text) is declared
    assert ("home_hook" in text) is not declared


async def test_claude_s_live_process_has_the_handover_once_it_is_written(
    server, spawned, http, monkeypatch
):
    monkeypatch.setattr(_Proc, "on_input", lambda self, data: self.stdout.lines.extend(_jsonl(
        {"type": "result", "is_error": True})) if self.argv[0] == "claude" else None)
    await server.create_session(_Request({
        "session_id": "s", "model": "m", "resume_sid": "c", "harness": "claude",
        "opening_turn": "HANDOVER"}))

    await _turn(server, "s", "first")
    await _turn(server, "s", "second")

    texts = [json.loads(line)["message"]["content"][-1]["text"]
             for line in spawned[0].stdin.data.decode().splitlines()]
    assert texts == ["HANDOVER\n\n---\n\nfirst", "second"]


async def test_claude_holds_the_handover_again_when_its_process_dies_first(
    server, spawned, http, monkeypatch
):
    def dies(self, data):
        self.returncode = 1
        self.stdout.closed = True

    monkeypatch.setattr(_Proc, "on_input", dies)
    await server.create_session(_Request({
        "session_id": "s", "model": "m", "resume_sid": "c", "harness": "claude",
        "opening_turn": "HANDOVER"}))

    await _turn(server, "s", "first")

    assert server._sessions["s"]["opening_turn"] == "HANDOVER"


async def test_an_empty_model_listing_refuses_no_spawn(server, spawned, http):
    http.listings = {}

    created = await server.create_session(_Request({
        "session_id": "s", "model": "anything", "resume_sid": "c", "harness": "codex"}))

    assert created["harness"] == "codex"


async def test_a_dsh_spawn_with_no_declared_home_is_refused(server, spawned, http, monkeypatch):
    monkeypatch.delenv("DSH_HOME")

    refused = await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c", "harness": "dsh"}))

    assert refused.status_code == 503
    assert json.loads(refused.body)["error"] == "no dsh home declared for this mind"


# ---------------------------------------------------------------------------
# Grill round 3
# ---------------------------------------------------------------------------

async def test_claude_keeps_the_handover_when_the_process_never_took_the_message(
    server, spawned, http
):
    await server.create_session(_Request({
        "session_id": "s", "model": "m", "resume_sid": "c", "harness": "claude",
        "opening_turn": "HANDOVER"}))

    async def refused():
        raise BrokenPipeError("the process closed its stdin")

    spawned[0].stdin.drain = refused
    with pytest.raises(BrokenPipeError):
        await _turn(server, "s", "first")

    assert server._sessions["s"]["opening_turn"] == "HANDOVER"


async def test_dsh_keeps_the_handover_until_a_turn_completes(server, spawned, http):
    _Proc.dsh_outcomes = ["error", "completed", "completed"]
    await server.create_session(_Request({
        "session_id": "s", "model": "qwen", "resume_sid": "c", "harness": "dsh",
        "opening_turn": "HANDOVER"}))

    for message in ("one", "two", "three"):
        await _turn(server, "s", message)

    tasks = [proc.task_text for proc in spawned]
    assert tasks[0].endswith("HANDOVER\n\n---\n\none")
    assert tasks[1].endswith("HANDOVER\n\n---\n\ntwo")
    assert "HANDOVER" not in tasks[2]


async def test_a_resumed_codex_thread_keeps_the_handover_until_success(server, spawned, http):
    _Proc.codex_outcomes = ["fail", "ok", "ok"]
    await server.create_session(_Request({
        "session_id": "s", "model": "gpt", "resume_sid": "c", "harness": "codex",
        "harness_sid": "01a1cccc-0000-7000-8000-00000000c0de",
        "opening_turn": "HANDOVER"}))

    for message in ("one", "two", "three"):
        await _turn(server, "s", message)

    assert "resume" in spawned[0].argv
    sent = [proc.stdin.data.decode() for proc in spawned]
    assert sent[0] == "HANDOVER\n\n---\n\none"      # resumed: no prompt fold
    assert sent[1].endswith("HANDOVER\n\n---\n\ntwo")
    assert sent[2] == "three"


async def test_the_voice_sweep_reads_transcripts_off_the_event_loop(
    server, http, tmux, monkeypatch
):
    await server._open_pty_session_seeded("pane", "m", "conv-1", 80, 24, harness="claude")
    threaded = []
    real = asyncio.to_thread

    async def recording(func, *args, **kwargs):
        threaded.append(getattr(func, "func", func))
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(server.asyncio, "to_thread", recording)

    await server._sweep_voice_once()

    assert server._pty_voice.poll_blocks in threaded


# ---------------------------------------------------------------------------
# A handover drops the replaced conversation's staged rotation
# ---------------------------------------------------------------------------

def test_a_handover_drops_only_the_replaced_conversation_s_marker(
    server, tmp_path, monkeypatch
):
    """The marker would otherwise fire on the next typed message and rotate
    away the conversation the handover just made. Another conversation's
    marker, and the old one's lock a composing hook may hold, stay."""
    from tests.conftest import session_auth

    monkeypatch.setenv("HIVE_PROJECT_DIR", str(tmp_path))
    state = tmp_path / "data" / "auto-remember"
    state.mkdir(parents=True)
    for name in ("rotation-staged-old-conv.json", "rotation-staged-other.json",
                 "rotation-old-conv.lock"):
        (state / name).write_text("{}")
    client = TestClient(server.app, raise_server_exceptions=False)

    dropped = client.delete("/sessions/s/rotation-marker?conversation_id=old-conv",
                            headers=session_auth())
    again = client.delete("/sessions/s/rotation-marker?conversation_id=old-conv",
                          headers=session_auth())

    assert (dropped.status_code, again.status_code) == (204, 204)
    assert sorted(p.name for p in state.iterdir()) == [
        "rotation-old-conv.lock", "rotation-staged-other.json"]


def test_a_marker_id_that_could_name_another_path_is_refused(server, tmp_path, monkeypatch):
    from tests.conftest import session_auth

    monkeypatch.setenv("HIVE_PROJECT_DIR", str(tmp_path))
    client = TestClient(server.app, raise_server_exceptions=False)

    refused = client.delete("/sessions/s/rotation-marker?conversation_id=../../x",
                            headers=session_auth())

    assert refused.status_code == 400


@pytest.mark.parametrize("named,handed", [
    ({"ANTHROPIC_BASE_URL": "http://proxy.test:8899"}, "http://proxy.test:8899/v1"),
    ({"ANTHROPIC_BASE_URL": "http://proxy.test:8899/"}, "http://proxy.test:8899/v1"),
    ({"OPENAI_BASE_URL": "http://proxy.test:8899/v1"}, "http://proxy.test:8899/v1"),
])
async def test_dsh_is_handed_the_chat_wire_base_whichever_variable_named_the_proxy(
    server, spawned, http, monkeypatch, named, handed
):
    """dsh speaks the chat-completions wire, which the proxy serves under /v1.

    A mind on the anthropic provider names the proxy the Anthropic way, with
    no /v1 — that SDK appends its own — and dsh posting to the bare root is a
    404 on every turn of a harness the listing reports as available.
    """
    monkeypatch.delenv("DSH_PROXY_BASE_URL")
    for name, value in named.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "hmp-test")
    http.listings = {"dsh": [{"id": "glm-5.3", "context_window": 200_000}]}

    await server.create_session(_Request({
        "session_id": "s", "model": "glm-5.3", "resume_sid": "c1", "harness": "dsh"}))
    await _turn(server, "s", "hello")

    assert spawned[-1].env["DSH_PROXY_BASE_URL"] == handed



def test_a_dsh_pane_is_stamped_as_the_terminal_surface(server, monkeypatch):
    """Every hook reads HIVE_SURFACE=terminal as "I am inside a pane", so a
    dsh pane carries it whatever the mind's own environment says."""
    monkeypatch.setenv("HIVE_SURFACE", "stale-inherited")
    dsh = server._ADAPTERS["dsh"]
    env = dsh._pane_env("some-model", None, "123", "terminal:abc", "terminal", "sess-d", 131_072)
    assert env["HIVE_SURFACE"] == "terminal"
