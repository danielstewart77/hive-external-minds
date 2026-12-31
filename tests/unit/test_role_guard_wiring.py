"""A Claude or Codex mind is started under the role guard (feature 10.18,
stories 10.18.6 and 10.18.7).

Protected behaviour 1 of Role Management, on these two harnesses: a mind
holding roles can use exactly the built-in tools their union grants. The
guard itself is tested in `test_role_guard.py`; what is asserted here is that
the process each adapter really starts is handed it — the hook command taken
out of the argv the adapter built is run as the harness would run it, with
the environment the adapter built, and its exit code is what refuses a tool.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import mind_templates.claude_cli as claude
import mind_templates.codex_cli as codex
from mind_templates import role_guard

from tests.unit.test_claude_implementation import _TmuxRecorder, _spawned
from tests.unit.test_codex_implementation import FakeProc, _ev
from tests.unit.test_codex_implementation import _spawned as _codex_spawned


def _managed(*tools):
    return {"managed": True, "roles": ["general", "writer"], "skills": [], "hooks": [],
            "models": [], "tools": list(tools)}


def _says(monkeypatch, grants):
    """What the gateway answers at spawn. The hook itself, run below with no
    gateway to reach, judges by the grants that spawn wrote."""
    monkeypatch.setattr(role_guard, "fetch", lambda *a, **k: grants)


def _hook(command, tool, env):
    env = {**env, "COMMS_URL": ""}
    event = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {}}
    return subprocess.run(command, shell=True, input=json.dumps(event), env=env,
                          capture_output=True, text=True, timeout=30).returncode


def _claude_guard(argv):
    settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())
    return settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]


def _codex_guard(argv):
    override = next(argv[i + 1] for i, word in enumerate(argv)
                    if word == "-c" and argv[i + 1].startswith("hooks.PreToolUse="))
    groups = tomllib.loads("v = " + override.split("=", 1)[1])["v"]
    return groups[0]["hooks"][0]["command"]


def test_a_claude_chat_process_is_started_under_the_guard(monkeypatch):
    _says(monkeypatch, _managed("files"))
    started = AsyncMock(return_value=MagicMock(pid=42))
    with patch("mind_templates.claude_cli.asyncio.create_subprocess_exec", started):
        asyncio.run(claude.spawn(session_id="s1", model="sonnet", resume_sid="conv-1"))
    guard, env = _claude_guard(list(started.call_args.args)), started.call_args.kwargs["env"]

    assert _hook(guard, "Bash", env) == role_guard.DENY
    assert _hook(guard, "Read", env) == 0


def test_a_claude_terminal_pane_is_started_under_the_guard(monkeypatch):
    _says(monkeypatch, _managed("shell"))
    tmux, _, _ = _spawned()
    call = tmux.new_session
    env = dict(pair.split("=", 1) for flag, pair in zip(call, call[1:]) if flag == "-e")

    guard = _claude_guard(tmux.pane_argv)

    assert _hook(guard, "WebFetch", {**tmux.envs[-1], **env}) == role_guard.DENY
    assert _hook(guard, "Bash", {**tmux.envs[-1], **env}) == 0


def test_a_claude_process_the_gateway_cannot_answer_for_is_not_started(monkeypatch):
    _says(monkeypatch, None)
    started = AsyncMock(return_value=MagicMock(pid=42))
    with patch("mind_templates.claude_cli.asyncio.create_subprocess_exec", started), \
            pytest.raises(RuntimeError, match="not started"):
        asyncio.run(claude.spawn(session_id="s1", model="sonnet", resume_sid="conv-1"))

    assert started.await_count == 0


@pytest.fixture()
def codex_home(monkeypatch, tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setattr(codex, "CODEX_HOME", home)
    monkeypatch.setattr(codex, "_THREAD_MAP_PATH", tmp_path / "thread-map.json")
    codex._sessions.clear()
    yield home
    codex._sessions.clear()


async def _codex_turn(monkeypatch, started):
    async def fake_exec(*cmd, **kwargs):
        started.append((list(cmd), kwargs["env"]))
        return FakeProc([_ev({"type": "thread.started", "thread_id": "t1"}),
                         _ev({"type": "turn.completed"})])

    monkeypatch.setattr(codex.asyncio, "create_subprocess_exec", fake_exec)
    await codex.spawn(session_id="s1", model="gpt-5.4", system_prompt_blocks="SOUL")
    return [event async for event in codex.send("s1", "ping")]


async def test_a_codex_turn_is_started_under_the_guard(monkeypatch, codex_home):
    _says(monkeypatch, _managed("shell"))
    started: list = []

    await _codex_turn(monkeypatch, started)
    argv, env = started[0]
    guard = _codex_guard(argv)

    assert _hook(guard, "apply_patch", env) == role_guard.DENY
    assert _hook(guard, "Bash", env) == 0
    assert 'web_search="disabled"' in argv
    assert argv[-1] == "-" and argv[:2] == ["codex", "exec"]


async def test_a_codex_turn_the_gateway_cannot_answer_for_says_so_and_is_not_started(
        monkeypatch, codex_home):
    _says(monkeypatch, None)
    started: list = []

    events = await _codex_turn(monkeypatch, started)

    assert started == []
    assert events[-1]["is_error"] is True and "not started" in events[-1]["errors"][0]


# ── panes: start, rotation, refusal and reattach ──────────────────────────

def _program(argv):
    """The harness's own argv out of the `sh -c` a seeded pane is wrapped in."""
    return shlex.split(argv[-1]) if argv[0].endswith("sh") else list(argv)


def _pane_env(tmux, call):
    env = dict(pair.split("=", 1) for flag, pair in zip(call, call[1:]) if flag == "-e")
    return {**tmux.envs[-1], **env}


def test_a_codex_terminal_pane_is_started_under_the_guard(monkeypatch, codex_home):
    _says(monkeypatch, _managed("files"))

    tmux, _, _, _ = _codex_spawned()
    guard, env = _codex_guard(_program(tmux.pane_argv)), _pane_env(tmux, tmux.new_session)

    assert _hook(guard, "Bash", env) == role_guard.DENY
    assert _hook(guard, "apply_patch", env) == 0


def _rotate(harness, alive=True):
    tmux = _TmuxRecorder()
    module = harness.__name__
    with patch(f"{module}._tmux", tmux), \
            patch(f"{module}.pty_session_alive", return_value=alive), \
            patch("mind_templates.codex_cli._existing_rollout_paths", return_value=set()), \
            patch("mind_templates.codex_cli._watch_for_new_thread_in_background"), \
            patch("mind_templates.claude_cli.ensure_tui_first_run_flags"):
        rotated = harness.rotate_pty_session(
            session_id="s1", new_conversation_id="conv-2", model="sonnet",
            system_prompt="carry-forward")
    return tmux, rotated


@pytest.mark.parametrize("name,refused,allowed", [
    ("claude", "WebFetch", "Bash"), ("codex", "apply_patch", "Bash")])
def test_a_rotated_pane_is_still_under_the_guard(monkeypatch, codex_home, tmp_path,
                                                 name, refused, allowed):
    _says(monkeypatch, _managed("shell"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    harness = {"claude": claude, "codex": codex}[name]

    tmux, rotated = _rotate(harness)
    respawn = next(c for c in tmux.calls if c[0] == "respawn-pane")
    program = _program(respawn[respawn.index("--") + 1:])
    guard = _claude_guard(program) if name == "claude" else _codex_guard(program)
    env = _pane_env(tmux, respawn)

    assert rotated is True
    assert _hook(guard, refused, env) == role_guard.DENY
    assert _hook(guard, allowed, env) == 0


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_pane_is_not_rotated_onto_a_process_nobody_can_hold_to_its_roles(
        monkeypatch, codex_home, tmp_path, name):
    _says(monkeypatch, None)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    tmux, rotated = _rotate({"claude": claude, "codex": codex}[name])

    assert rotated is False
    assert not any(c[0] == "respawn-pane" for c in tmux.calls)


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_pane_the_gateway_cannot_answer_for_is_not_started_and_says_why(
        monkeypatch, codex_home, name):
    _says(monkeypatch, None)
    tmux = _TmuxRecorder()

    with pytest.raises(role_guard.NotStarted, match="not started"):
        (_spawned if name == "claude" else _codex_spawned)(tmux=tmux)

    assert not any("new-session" in c for c in tmux.calls)


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_reattaching_to_a_live_pane_does_not_wait_on_the_gateway(monkeypatch, codex_home, name):
    asked = []
    monkeypatch.setattr(role_guard, "fetch", lambda *a, **k: asked.append(a))

    result = (_spawned if name == "claude" else _codex_spawned)(alive=True)

    assert result[-1] is not None and asked == []


# ── what the adapters ask the gateway, and when ───────────────────────────

async def test_each_codex_turn_is_started_on_what_the_roles_say_now(monkeypatch, codex_home):
    started: list = []
    _says(monkeypatch, _managed("shell"))
    await _codex_turn(monkeypatch, started)
    _says(monkeypatch, _managed("shell", "web"))
    [event async for event in codex.send("s1", "again")]

    assert 'web_search="disabled"' in started[0][0]
    assert 'web_search="disabled"' not in started[1][0]


async def test_a_resumed_codex_turn_keeps_its_thread_and_its_guard(monkeypatch, codex_home):
    _says(monkeypatch, _managed("shell"))
    started: list = []
    await _codex_turn(monkeypatch, started)

    [event async for event in codex.send("s1", "again")]
    argv, env = started[1]

    assert argv[-3:] == ["resume", "t1", "-"]
    assert _hook(_codex_guard(argv[:-3]), "apply_patch", env) == role_guard.DENY


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_the_gateway_is_asked_about_this_mind(monkeypatch, codex_home, tmp_path, name):
    asked = []

    def fetch(mind, url, token, timeout=0):
        asked.append((mind, url, token))
        return {"managed": False}

    monkeypatch.setattr(role_guard, "fetch", fetch)
    harness = {"claude": claude, "codex": codex}[name]
    env = {"MIND_ID": "mind-7", "COMMS_URL": "http://gateway", "COMMS_BEARER_TOKEN": "secret",
           "CLAUDE_CONFIG_DIR": str(tmp_path)}

    _, extra = harness._role_guard(env)

    assert asked == [("mind-7", "http://gateway", "secret")]
    assert extra["MIND_ID"] == "mind-7"
