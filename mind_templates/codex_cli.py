"""Codex CLI harness adapter template.

Thin spawn/send/kill seam loaded by the shared ``mind_server.py``. A Claude
mind drives a long-lived ``claude --stream-json`` subprocess; a Codex mind
drives ``codex exec --json`` one subprocess per turn and stores the codex
``thread_id`` for conversation resumption.

The system prompt is composed by hive-comms and shipped as
``system_prompt_blocks`` in the spawn payload — this module composes nothing
locally. ``mind_server`` detects the ``send`` coroutine and the
``session_id``-taking ``kill`` and routes the codex per-turn path
automatically.

Process-tree lessons baked in: POSIX spawns with ``start_new_session=True``
so ``killpg`` reaps the node wrapper and its rust child together instead of
orphaning the child to PID 1. Windows spawns with CREATE_NO_WINDOW — codex
gets a hidden console its children inherit, so no console CTRL event from
the bash/curl/jq hook subprocesses can kill the turn mid-flight
(STATUS_CONTROL_C_EXIT surfacing as random empty replies), and no
console-subsystem child pops a visible conhost window on the logged-in
user's desktop (which DETACHED_PROCESS caused). See ``_spawn_isolation``.

A dirty ``thread_id`` is reset on failed/incomplete turns so the next turn
never resumes a broken thread.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import pty
import re
import shlex
import signal
import struct
import subprocess
import termios
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import context_overflow
import mind_key
import transcript
from mind_templates import chat_surface, role_guard

log = logging.getLogger(__name__)

# The mind this adapter runs for, read from the environment the service unit
# provides. The mind server imports every template side by side, so nothing
# here may be stamped into the file at install time.
MIND_NAME = os.environ.get("MIND_NAME") or "mind"

#: How long codex waits on a silent stream from a local model, in ms
#: (feature 1119 on the hive board).
LOCAL_STREAM_IDLE_TIMEOUT_MS = 30 * 60 * 1000


def _window_env(context_window: Any, rotation_threshold: Any = None) -> dict[str, str]:
    """The conversation's model's window and rotation threshold, when known.

    ``HIVE_MODEL_CONTEXT_WINDOW`` is the model's window and
    ``HIVE_ROTATION_THRESHOLD_TOKENS`` the token count at which the rotation
    hooks rotate the conversation — this mind's own percentage of that window,
    whose window is read off the proxy's row. Each is omitted when unknown, so
    a hook reads "unknown" rather than 0.
    """
    env: dict[str, str] = {}
    for name, value in (("HIVE_MODEL_CONTEXT_WINDOW", context_window),
                        ("HIVE_ROTATION_THRESHOLD_TOKENS", rotation_threshold)):
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            env[name] = str(number)
    return env


def _project_dir() -> Path:
    """The checkout this module runs from, wherever in it the file sits.

    The adapter lives at ``mind_templates/codex_cli.py``; the checkout is
    whichever ancestor holds the mind server.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "mind_server.py").exists():
            return parent
    return here.parents[1]


PROJECT_DIR = _project_dir()

# Codex's config/state root. Holds config.toml (with the hook registrations),
# auth.json, and the sessions/ rollout transcripts. Declared per mind by the
# CODEX_HOME env var: the host user's ~/.codex is someone
# else's login, hooks and history, and a mind that fell back to it would run
# on all three. Undeclared, this harness refuses to spawn.
# The mind's own minds/<name>/.codex counts when it is already there; nothing
# here creates it.
_DECLARED_HOME = os.environ.get("CODEX_HOME", "").strip()
_OWN_HOME = PROJECT_DIR / "minds" / MIND_NAME / ".codex"
CODEX_HOME: Path | None = (
    Path(_DECLARED_HOME) if _DECLARED_HOME else (_OWN_HOME if _OWN_HOME.is_dir() else None)
)

# Optional codex config profile (a [profiles.<name>] block in CODEX_HOME's
# config.toml — e.g. one that routes through a local inference proxy). Empty
# means codex's defaults.
CODEX_PROFILE = os.environ.get("CODEX_PROFILE", "").strip()

# No output for this many seconds means the turn wedged before turn.completed;
# we reap and surface an error instead of blocking the session forever.
TURN_IDLE_TIMEOUT = float(os.environ.get("CODEX_TURN_IDLE_TIMEOUT", "300"))

# session_id -> {"system_prompt": str, "thread_id": str | None, "model": str,
#                "proc": Process | None, "client_ref"/"surface"/"surface_id"}
_sessions: dict[str, dict] = {}

# session_id -> codex thread id, surviving the session state itself and mind
# restarts. Hive-comms is authoritative; the local file is a safety copy for
# a gateway outage during the first terminal attach.
#
# Codex is the one harness that will not take a conversation id it was handed:
# `codex exec` mints its own thread and reports it on the first event, and
# there is no flag to declare one up front. The gateway's conversation id is
# therefore the *session's* identity, not the thread's, and the mapping between
# them can only live here. Keeping it outside `_sessions` means a respawn of
# the same session (idle eviction, a gateway restart) rejoins its thread
# instead of silently starting a second one.
_THREAD_MAP_PATH: Path | None = CODEX_HOME / "hive-thread-map.json" if CODEX_HOME else None
_THREAD_MAP_LOCK = threading.Lock()

# session_id -> {"args": [...], "env": {...}} for the pane's provider routing.
# A rotation respawns the pane with no registry in hand, so what spawn_pty
# resolved has to outlive the call that resolved it.
_PTY_PROVIDER: dict[str, dict[str, Any]] = {}


class NoCodexHome(RuntimeError):
    """This mind declares no CODEX_HOME, so codex has nowhere of its own to run."""


def _require_home() -> Path:
    if CODEX_HOME is None:
        raise NoCodexHome("no codex home declared for this mind")
    return CODEX_HOME


def _load_thread_map() -> dict[str, str]:
    if _THREAD_MAP_PATH is None:
        return {}
    try:
        data = json.loads(_THREAD_MAP_PATH.read_text())
        return {str(k): str(v) for k, v in data.items() if k and v}
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {}


THREADS: dict[str, str] = _load_thread_map()


def _write_thread_map() -> None:
    if _THREAD_MAP_PATH is None:
        return
    _THREAD_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _THREAD_MAP_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(THREADS, sort_keys=True))
    os.replace(temp_path, _THREAD_MAP_PATH)


def _remember_thread(session_id: str, thread_id: str) -> None:
    with _THREAD_MAP_LOCK:
        THREADS[session_id] = thread_id
        _write_thread_map()


def _forget_thread(session_id: str) -> None:
    with _THREAD_MAP_LOCK:
        THREADS.pop(session_id, None)
        _write_thread_map()


def forget_thread(session_id: str) -> None:
    """Drop this session's codex thread, so its next spawn starts a new one.

    A harness switch replaces the conversation under the session row, and the
    thread it is leaving belongs to the conversation being replaced: a later
    spawn that resumed it would undo the switch.
    """
    _forget_thread(session_id)


def thread_for(session_id: str) -> str | None:
    """The codex thread this session's conversation runs on, if known yet."""
    state = _sessions.get(session_id) or {}
    return state.get("thread_id") or THREADS.get(session_id)


def _report_thread(session_id: str, thread_id: str) -> None:
    """Tell hive-comms which provider-native thread belongs to the session."""
    base_url = (
        os.environ.get("COMMS_URL") or os.environ.get("HIVEMIND_BROKER_URL", "")
    ).rstrip("/")
    if not base_url:
        log.warning("Cannot report Codex thread for %s: HIVEMIND_BROKER_URL unset", session_id)
        return
    # COMMS_BEARER_TOKEN is canonical; HIVEMIND_BROKER_TOKEN is the legacy
    # alias carrying the same value on bare-metal installs.
    token = mind_key.resolve("COMMS_BEARER_TOKEN", "HIVEMIND_BROKER_TOKEN")
    request = urllib.request.Request(
        f"{base_url}/sessions/{session_id}/harness-state",
        data=json.dumps({"harness_sid": thread_id}).encode(),
        headers={
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status != 200:
                raise RuntimeError(f"gateway returned HTTP {response.status}")
    except (OSError, urllib.error.URLError, RuntimeError) as exc:
        log.warning("Failed to report Codex thread %s for session %s: %s",
                    thread_id, session_id, exc)


def _report_thread_in_background(session_id: str, thread_id: str) -> None:
    threading.Thread(
        target=_report_thread, args=(session_id, thread_id), daemon=True
    ).start()


def _spawn_isolation() -> dict:
    """Platform-correct subprocess isolation for the codex tree.

    Windows: CREATE_NO_WINDOW gives codex a hidden console its children
    inherit — no console CTRL event can kill the turn, and no child pops a
    visible conhost window. CREATE_NEW_PROCESS_GROUP keeps ctrl-c events in
    the parent's group away from the turn. POSIX: start_new_session puts the
    node wrapper and its rust child in one session so killpg reaps the tree.
    """
    if os.name == "nt":
        # getattr fallbacks keep this callable on POSIX for tests; the
        # attrs exist for real on Windows.
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": no_window | new_group}
    return {"start_new_session": True}


def _resolve_provider(registry: Any, model: str) -> Any:
    """The registry's Provider for ``model``, or None when unresolvable.

    A mind spawned without a registry (tests, a bare invocation) keeps the
    default provider rather than failing the turn.
    """
    if registry is None or not model:
        return None
    try:
        return registry.get_provider(model)
    except (ValueError, KeyError):
        return None


def _provider_args(provider: Any, mind_name: str = MIND_NAME) -> list[str]:
    """Codex ``-c`` overrides pointing the CLI at an Ollama-backed provider.

    Codex has no ``ANTHROPIC_BASE_URL`` equivalent: a non-default provider is
    declared as a ``model_providers.<key>`` config block and selected with
    ``model_provider``. That is the whole reason this exists — the claude
    harness gets the same job done through ``provider.env_overrides`` alone,
    so it needs no counterpart.

    Returns [] for every other provider, so an OpenAI-backed mind spawns the
    exact argv it did before.
    """
    if provider is None or getattr(provider, "name", "") != "ollama":
        return []

    env = getattr(provider, "env_overrides", None) or {}
    base_url = str(env.get("OLLAMA_BASE_URL") or env.get("OPENAI_BASE_URL") or "")
    if not base_url:
        # api_base is the anthropic-shaped field; codex speaks the
        # OpenAI-compatible dialect, which Ollama serves under /v1.
        api_base = str(getattr(provider, "api_base", None) or "").rstrip("/")
        base_url = f"{api_base}/v1" if api_base else "http://localhost:11434/v1"
    base_url = base_url.rstrip("/")

    provider_key = f"{mind_name}_ollama"
    # Ollama is reached through the inference proxy, never as a bare daemon —
    # the proxy owns the provider table and meters per mind, and it answers
    # 401 without a bearer key. So the token is always declared. This used to
    # be conditional on a key being visible in the provider block or the
    # ambient environment, which made the emitted config depend on which
    # machine composed it: the same mind produced different auth on a host
    # that happened to export OPENAI_API_KEY for something else.
    return [
        "-c", f'model_provider="{provider_key}"',
        "-c", f'model_providers.{provider_key}.name="{mind_name.capitalize()} Ollama"',
        "-c", f'model_providers.{provider_key}.base_url="{base_url}"',
        "-c", f'model_providers.{provider_key}.env_key="OPENAI_API_KEY"',
        # A local model server shared by every mind can hold a turn silent
        # while it waits or is paused and resumed; codex's five-minute idle
        # default would end that turn for a wait that is not a failure.
        "-c", f"model_providers.{provider_key}.stream_idle_timeout_ms={LOCAL_STREAM_IDLE_TIMEOUT_MS}",
    ]


def _role_guard(env: dict[str, str], timeout: float = 10.0) -> tuple[list[str], dict[str, str]]:
    """The config overrides and environment that put the role guard on a
    codex process (feature 10.18, story 10.18.6).

    Written for every spawn, managed or not, so a mind given roles
    mid-conversation is guarded from its next tool call. Raised when the
    gateway cannot say what the mind may use: a mind that cannot be held to
    its roles is not run.
    """
    return role_guard.prepare_codex(
        _require_home(), env.get("MIND_ID") or MIND_NAME,
        env.get("COMMS_URL", ""), mind_key.resolve("COMMS_BEARER_TOKEN", environ=env), timeout=timeout)


def _base_cmd(provider_args: list[str] | None = None) -> list[str]:
    cmd = ["codex", "exec", "--json"]
    if CODEX_PROFILE:
        cmd.extend(["--profile", CODEX_PROFILE])
    cmd.extend(provider_args or [])
    # `--dangerously-bypass-hook-trust` is required for the Stop/UserPromptSubmit
    # hooks (capture, auto_remember, rotation, contextual_retrieval) to fire under
    # headless `codex exec`. Without it Codex enables hooks via config but refuses
    # to run them untrusted in automation, silently skipping the whole memory
    # pipeline. These are the mind's own authored hooks — the exact "automation
    # that vets its own hook sources" case the flag is intended for.
    cmd.extend(["--dangerously-bypass-approvals-and-sandbox",
                "--dangerously-bypass-hook-trust"])
    return cmd


def _turn_args(model: str, effort: str | None) -> list[str]:
    """The conversation's own model, and its effort when it names one.

    Without `--model` codex runs whatever its profile names, so a `/model`
    switch changed the row and the label and nothing the model saw. An unset
    effort passes nothing, leaving the profile's own level in force.
    """
    args = ["--model", model] if model else []
    if effort:
        args += ["-c", f'model_reasoning_effort="{effort}"']
    return args


def extract_assistant_texts(event: dict) -> list[str]:
    """Return user-visible assistant text from a raw codex stream event.

    Codex emits one JSON object per line under ``codex exec --json``. The only
    events that carry text a human should see are ``item.completed`` events
    whose ``item.type`` is ``agent_message``; their ``text`` field is the
    assistant's reply. Everything else — ``thread.started``, ``turn.completed``,
    tool-call items (``command_execution``, ``file_change``, reasoning, etc.) —
    is structural and deterministically produces no text here.
    """
    if event.get("type") != "item.completed":
        return []
    item = event.get("item") or {}
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return []
    text = item.get("text")
    if not text:
        return []
    return [text]


def _assistant_text_event(text: str) -> dict:
    """Wrap a plain string as an assistant-visible event so failure detail rides
    the same channel as a normal reply and reaches the surface."""
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _humanize_codex_error(raw: str) -> str:
    """Map known codex failure signatures to actionable guidance, preserving the
    raw detail so nothing is hidden."""
    low = (raw or "").lower()
    if (
        "could not be refreshed" in low
        or "log out and sign in" in low
        or ("access token" in low and ("expired" in low or "invalid" in low))
    ):
        return (
            "Codex authentication has expired: the access token could not be "
            "refreshed. Re-run codex login (device-auth) to restore the session. "
            f"[codex: {raw}]"
        )
    if "usage limit" in low or "rate limit" in low or "quota" in low:
        return f"Codex usage or rate limit reached: {raw}"
    return f"Codex turn failed: {raw}"


def _rotation_check_command() -> list[str] | None:
    """The argv of this mind's rotation check, as its codex config registers it.

    Codex fires its Stop hooks only when a turn completes, so a turn that
    failed — the one most likely to have filled the window — would never be
    measured, and the conversation would go on failing at the same size. The
    adapter runs the check itself after a failed turn, and runs the very
    command codex would have: the one registered under ``[[hooks.Stop]]`` in
    CODEX_HOME's config.toml. None when nothing is registered.
    """
    if CODEX_HOME is None:
        return None
    try:
        document = tomllib.loads((CODEX_HOME / "config.toml").read_text())
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None
    for group in (document.get("hooks") or {}).get("Stop") or []:
        for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
            command = hook.get("command") if isinstance(hook, dict) else None
            if isinstance(command, str) and "rotation_check" in command:
                try:
                    return shlex.split(command)
                except ValueError:
                    return None
    return None


def _run_rotation_check(session_id: str, thread_id: str | None, model: str,
                        env: dict[str, str], error_code: str | None) -> None:
    """Hand a failed turn to the mind's rotation check, as a Stop would.

    The payload is the shape codex's own Stop carries — the thread, its
    rollout — plus what only a failure has: ``stop_reason`` and the error
    code, so the check can leave an overflow to the gateway's own rotation.
    The check forks and returns at once; a check that hangs or is missing
    costs this turn nothing beyond a log line.
    """
    command = _rotation_check_command()
    if not command or not thread_id:
        return
    rollout = transcript.codex_path(thread_id, CODEX_HOME)
    payload = {
        "hook_event_name": "Stop",
        "session_id": thread_id,
        "transcript_path": str(rollout) if rollout else "",
        "cwd": str(PROJECT_DIR),
        "model": model,
        "stop_reason": "error",
        "error_code": error_code or "",
    }
    try:
        subprocess.run(command, input=json.dumps(payload).encode(), env=env,
                       capture_output=True, timeout=30, check=False,
                       cwd=str(PROJECT_DIR))
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Codex session %s: rotation check after a failed turn did not run: %s",
                    session_id, exc)


def _failure_result(message: str, thread_id: str | None) -> dict:
    """The result event for a failed turn, coded as an overflow when it is one."""
    result = {"type": "result", "session_id": thread_id, "is_error": True, "result": message}
    if context_overflow.is_overflow(message):
        result["error_code"] = context_overflow.CONTEXT_WINDOW_EXCEEDED
    return result


async def _reap_proc(proc: asyncio.subprocess.Process | None) -> None:
    """Kill the codex subprocess tree and wait for it to exit.

    codex is a node wrapper that spawns a rust binary as its child. On POSIX,
    killing only the node parent orphans the rust child to PID 1 (us);
    start_new_session=True puts both in one process group so killpg takes
    them down together. Windows has no process groups in that sense — kill
    the parent and let the job die with it. Safe when proc is None or
    already exited.
    """
    if proc is None or proc.returncode is not None:
        return
    if os.name == "nt":
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        log.warning("codex pid %s did not exit within 5s of SIGKILL", proc.pid)


async def spawn(
    session_id: str,
    model: str,
    resume_sid: str | None = None,
    harness_sid: str | None = None,
    surface_prompt: str | None = None,
    allowed_directories: list[str] | None = None,
    soul_file: Path | None = None,
    mind_id: str = "",
    mind_name: str = MIND_NAME,
    system_prompt_blocks: str = "",
    mcp_config: str = "",
    registry: Any = None,
    config_obj: Any = None,
    logger: logging.Logger | None = None,
    client_ref: str | None = None,
    **kwargs: Any,
) -> dict:
    """Initialise codex session state. No subprocess yet — codex is per-turn.

    Returns the state dict (stored as the session's ``proc`` slot by
    ``mind_server``). The actual codex subprocess is spawned in ``send``.

    ``resume_sid`` is the gateway's conversation id. Codex cannot adopt it;
    ``harness_sid`` is the provider-native thread persisted by hive-comms.
    It wins over this mind's own map, which may hold a thread from after it:
    restoring a failed switch resumes the old thread, not the one abandoned.
    """
    _log = logger or log
    _require_home()

    # NS-composed blocks (soul + standing + recent + session-memory). The
    # surface prompt (e.g. the Telegram surface) appends after a blank line.
    if system_prompt_blocks and surface_prompt:
        full_prompt = f"{system_prompt_blocks}\n\n{surface_prompt}"
    elif surface_prompt:
        full_prompt = surface_prompt
    else:
        full_prompt = system_prompt_blocks

    if harness_sid:
        _remember_thread(session_id, harness_sid)
    state = {
        "system_prompt": full_prompt,
        "thread_id": harness_sid or THREADS.get(session_id),
        "model": model,
        "proc": None,
        # Codex is per-turn: the subprocess is built in send(), so the
        # provider resolved here has to survive until then.
        "provider": _resolve_provider(registry, model),
        "mind_name": mind_name,
        "client_ref": client_ref or "",
        "surface": kwargs.get("surface") or "",
        "surface_id": kwargs.get("surface_id") or "",
        # The surface this conversation serves (telegram, discord, ...), the
        # prefix of the gateway's raw surface address. Codex is per-turn, so
        # like the provider this has to survive spawn() to reach send().
        "hive_surface": chat_surface(kwargs.get("surface")),
        "effort": kwargs.get("effort") or None,
        "context_window": kwargs.get("context_window") or None,
        "rotation_threshold": kwargs.get("rotation_threshold") or None,
    }
    _sessions[session_id] = state
    _log.info("Codex session %s initialised (model=%s, conversation=%s, thread=%s)",
              session_id, model, resume_sid or "none",
              THREADS.get(session_id) or "new")
    return state


async def send(
    session_id: str,
    content: str,
    images: list[dict] | None = None,
    db: Any = None,
) -> AsyncGenerator[dict, None]:
    """Spawn one codex turn and yield assistant + result events.

    First turn folds the system prompt into stdin; resumed turns send only
    the user message and let codex re-hydrate the thread by ``thread_id``.
    """
    state = _sessions.get(session_id)
    if state is None:
        log.error("No state for codex session %s", session_id)
        yield {"type": "result", "is_error": True}
        return

    provider = state.get("provider")
    provider_args = _provider_args(provider, state.get("mind_name") or MIND_NAME)

    thread_id = state.get("thread_id")
    turn_args = _turn_args(state.get("model") or "", state.get("effort"))
    if thread_id:
        cmd = _base_cmd(provider_args) + turn_args + ["resume", thread_id, "-"]
        stdin_content = content
    else:
        cmd = _base_cmd(provider_args) + turn_args + ["-"]
        stdin_content = f"{state['system_prompt']}\n\n---\n\n{content}"

    if images:
        log.warning("Codex session %s: image input not supported, ignoring", session_id)

    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    env["CODEX_HOME"] = str(CODEX_HOME)
    # env_key above only names the variable; codex still reads it from the
    # environment, so the provider's overrides have to be on the subprocess.
    if provider is not None:
        env.update(getattr(provider, "env_overrides", None) or {})
    # Per-session attribution for the Stop hooks (rotation_check, etc.).
    if state.get("client_ref"):
        env["HIVEMIND_CLIENT_REF"] = state["client_ref"]
        env["CLIENT_REF"] = state["client_ref"]
    if state.get("surface"):
        env["SURFACE"] = state["surface"]
    if state.get("surface_id"):
        env["SURFACE_ID"] = state["surface_id"]
    # Set, or cleared: never one inherited from the mind's own environment.
    env.pop("HIVE_SURFACE", None)
    if state.get("hive_surface"):
        env["HIVE_SURFACE"] = state["hive_surface"]
    env.update(_window_env(state.get("context_window"),
                           state.get("rotation_threshold")))
    # The gateway's own session id. Codex exports CODEX_THREAD_ID into shell
    # tool calls, but that names the harness conversation, not the session row
    # — the end-session skill needs the row to close it, and matching back
    # through harness_sid is a lookup that can go wrong. Hand it the id.
    env["HIVE_SESSION_ID"] = session_id
    # Each turn is a codex process of its own, so each is started on what
    # the mind's roles say now.
    try:
        role_args, role_env = await asyncio.to_thread(_role_guard, env)
    except RuntimeError as exc:
        log.warning("Codex session %s: turn not started: %s", session_id, exc)
        yield {"type": "result", "is_error": True, "errors": [str(exc)]}
        return
    # Ahead of the trailing `resume <thread> -`, where codex's other
    # overrides sit.
    at = len(cmd) - (3 if thread_id else 1)
    cmd[at:at] = role_args
    env.update(role_env)

    log.info("Codex session %s: spawning turn (thread=%s)", session_id, thread_id or "new")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=10 * 1024 * 1024,
        env=env,
        cwd=str(PROJECT_DIR),
        **_spawn_isolation(),
    )
    state["proc"] = proc
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None
    proc_stdin = proc.stdin
    proc_stdout = proc.stdout
    proc_stderr = proc.stderr
    proc_stdin.write(stdin_content.encode())
    await proc_stdin.drain()
    proc_stdin.close()

    # Drain stderr concurrently. send() pipes stderr; if nothing reads it a
    # chatty codex fills the OS pipe buffer and blocks. The tail also feeds
    # the error paths so a dead codex surfaces its real complaint.
    stderr_buf: list[str] = []

    async def _pump_stderr() -> None:
        try:
            async for errline in proc_stderr:
                stderr_buf.append(errline.decode(errors="replace"))
                if len(stderr_buf) > 500:
                    del stderr_buf[0]
        except Exception:
            pass

    stderr_task = asyncio.ensure_future(_pump_stderr())

    def _stderr_tail() -> str:
        return "".join(stderr_buf)[-3000:].strip()

    def _reset_thread() -> None:
        # Don't resume into a thread codex left with an unanswered turn, or
        # the next message gets this turn's response (one turn behind).
        state["thread_id"] = None
        _forget_thread(session_id)
        _report_thread_in_background(session_id, "")

    current_thread_id = thread_id
    # Turn watchdog: codex exec --json streams an event per item as it works,
    # so even a long productive turn emits output steadily. Total silence for
    # TURN_IDLE_TIMEOUT seconds means the turn wedged before turn.completed;
    # without this the readline below blocks forever, the session never
    # frees, and the user gets dead air.
    try:
        while True:
            try:
                raw_line = await asyncio.wait_for(
                    proc_stdout.readline(), timeout=TURN_IDLE_TIMEOUT
                )
            except asyncio.TimeoutError:
                log.error(
                    "Codex session %s: no output for %ss; turn hung, reaping",
                    session_id, TURN_IDLE_TIMEOUT,
                )
                _reset_thread()
                message = _humanize_codex_error(
                    f"no output for {TURN_IDLE_TIMEOUT:.0f}s; turn reaped. "
                    f"{_stderr_tail()}".strip()
                )
                yield _assistant_text_event(message)
                yield {"type": "result", "is_error": True, "result": message}
                return
            if not raw_line:
                break
            line = raw_line.decode().strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = event.get("type", "")

            if etype == "thread.started":
                current_thread_id = event.get("thread_id")
                state["thread_id"] = current_thread_id
                if current_thread_id:
                    _remember_thread(session_id, current_thread_id)
                    # hive-comms stores the thread as the session's
                    # harness_sid off this event, inside the turn and so
                    # before its reply reaches anyone. Without it the gateway
                    # holds no thread: a terminal attached to the conversation
                    # opens a fresh codex, and a switch away finds nothing to
                    # hand over. Observer-only — no surface shows it.
                    yield {"type": "codex_event", "session_id": session_id,
                           "event": event, "_observer_only": True}

            elif etype == "item.completed":
                for text in extract_assistant_texts(event):
                    yield {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": text}],
                        },
                    }

            elif etype == "turn.completed":
                await proc.wait()
                yield {
                    "type": "result",
                    "session_id": current_thread_id,
                    "stop_reason": "end_turn",
                    "is_error": False,
                }
                return

            elif etype == "turn.failed":
                error = event.get("error") or {}
                error_msg = error.get("message", "Unknown error")
                log.error("Codex session %s: turn failed: %s", session_id, error_msg)
                _reset_thread()
                await proc.wait()
                stderr_txt = _stderr_tail()
                detail = f"{error_msg}\n{stderr_txt}".strip() if stderr_txt else error_msg
                message = _humanize_codex_error(detail)
                result = _failure_result(
                    f"{message}\n{error.get('code') or ''}".strip(), current_thread_id)
                result["result"] = message
                # Surface the real reason as text instead of a bare error flag.
                yield _assistant_text_event(message)
                yield result
                await asyncio.to_thread(
                    _run_rotation_check, session_id, current_thread_id,
                    state.get("model") or "", env, result.get("error_code"))
                return

        # Stream ended without turn.completed/failed — incomplete. Same reason:
        # don't leave thread_id dirty or the next turn resumes a broken thread.
        _reset_thread()
        await proc.wait()
        detail = _stderr_tail() or (
            f"codex exited with code {proc.returncode} and produced no output"
        )
        log.error(
            "Codex session %s: stream ended before turn.completed (rc=%s): %s",
            session_id, proc.returncode, detail,
        )
        message = _humanize_codex_error(detail)
        result = _failure_result(message, current_thread_id)
        yield _assistant_text_event(message)
        yield result
        await asyncio.to_thread(
            _run_rotation_check, session_id, current_thread_id,
            state.get("model") or "", env, result.get("error_code"))
    finally:
        stderr_task.cancel()
        await _reap_proc(state.get("proc"))
        state["proc"] = None


async def interrupt(session_id: str) -> bool:
    """Stop the turn in flight, leaving the session and its thread standing.

    A per-turn harness has no interrupt of its own; the turn is its process,
    so stopping the turn is reaping that. True if one was running.
    """
    state = _sessions.get(session_id)
    proc = (state or {}).get("proc")
    if proc is None or proc.returncode is not None:
        return False
    await _reap_proc(proc)
    return True


async def kill(session_id: str) -> None:
    """Reap any in-flight codex subprocess and drop the session state."""
    state = _sessions.pop(session_id, None)
    _forget_thread(session_id)
    if state is not None:
        await _reap_proc(state.get("proc"))
    log.info("Codex session %s killed", session_id)


# Browser terminal (tmux-backed), mirroring the claude harness's approach:
# the interactive TUI lives in a tmux session keyed by the hive session and
# outlives every viewer, so a browser attach is just a tmux client living in
# a pty of the caller's geometry. A dedicated socket keeps this server's tmux
# options and lifetime isolated from any tmux Daniel runs by hand.
TMUX_SOCKET = f"{MIND_NAME}-terminal"

# Applied ahead of every session creation so they hold from the pane's first
# byte; see ``mind_templates/claude_cli.py`` for the rationale behind
# each option (history-limit/default-terminal are read at pane creation and
# can't be retrofitted; prefix None + escape-time 0 keep tmux out of a TUI
# that wants every keystroke; window-size latest sizes to whichever client
# most recently attached, the only client this server allows).
_TMUX_OPTIONS = [
    ["set", "-g", "exit-empty", "off"],
    ["set", "-g", "status", "off"],
    ["set", "-g", "prefix", "None"],
    ["set", "-g", "escape-time", "0"],
    ["set", "-g", "history-limit", "50000"],
    # `mouse on` is the only thing that makes the scrollback reachable. A
    # phone has no wheel, so the browser tile synthesises SGR wheel reports
    # from a finger drag -- and with mouse off tmux discards them and the
    # pane's app never asked for mouse, so a drag scrolled precisely nothing
    # and the history behind a session was unreadable from a phone. On, the
    # same reports put tmux into copy-mode and pan its history. Taps are
    # unaffected: the tile only ever synthesises wheel buttons, never a
    # press, so tmux is never handed a click to turn into a selection. An
    # app that enables mouse reporting for itself still gets the events.
    ["set", "-g", "mouse", "on"],
    ["set", "-g", "window-size", "latest"],
    ["set", "-g", "destroy-unattached", "off"],
    ["set", "-g", "default-terminal", "tmux-256color"],
    ["set", "-gas", "terminal-features", ",xterm-256color:RGB"],
]

_CLIENT_TERM = "xterm-256color"


def tmux_session_name(session_id: str) -> str:
    """The tmux session that holds this hive session's terminal."""
    return f"{MIND_NAME}-{session_id}"


def _take_controlling_tty() -> None:
    """Make the pty the child's controlling terminal, in the child — see
    ``mind_templates/claude_cli.py`` for why this is required for
    SIGWINCH (and thus live resize) to reach the attached client at all."""
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _terminal_argv(
    thread_id: str | None, provider_args: list[str] | None = None
) -> list[str]:
    """The interactive `codex` that runs inside the tmux pane.

    Resumes a known thread (`codex resume <id>`) when one exists and has a
    rollout on disk; a fresh terminal launches bare `codex` instead (see
    `_watch_for_new_thread`). `check_for_update_on_startup=false` is
    required, not cosmetic: the
    update-nag screen's Enter default shells out to
    `npm install -g @openai/codex`, which fails inside the container (the
    non-root user has no write access to the global npm dir) and kills
    codex with exit status 243 before it is ever usable.

    A rotation's carry-forward rides in as codex's positional opening turn
    (this harness has no ``--append-system-prompt``), but not from here —
    see ``_seeded_pane_command``.
    """
    cmd = ["codex"]
    if thread_id:
        cmd.extend(["resume", thread_id])
    if CODEX_PROFILE:
        cmd.extend(["--profile", CODEX_PROFILE])
    cmd.extend(provider_args or [])
    cmd.extend([
        "--dangerously-bypass-approvals-and-sandbox",
        "--dangerously-bypass-hook-trust",
        "-c", "check_for_update_on_startup=false",
    ])
    return cmd


# A single argv entry cannot exceed MAX_ARG_STRLEN (32 pages, 128 KiB on
# Linux); exec fails outright above it. The seed reaches codex as one
# argument however it is delivered, so it is capped short of that.
#
# The kernel counts bytes, so this does too. A carry-forward is UTF-8 and a
# rotation summary quoting a TUI transcript carries box-drawing, arrows and
# emoji — a few per cent of those is enough for 120,000 characters to be
# more than 131,072 bytes. The failure lands inside the pane, where exec
# fails with E2BIG and the process exits, while tmux has already returned 0
# and the gateway has already written the successor's id onto the row: a
# rotation reported as successful, on a pane that is dead.
MAX_SEED_BYTES = 120_000


def _capped_seed(system_prompt: str) -> str:
    """Trim an oversized carry-forward to what exec can actually carry.

    The tail is what survives: composition puts the rotation summary and the
    turns typed during the window last, and those are the ones the successor
    has to pick the conversation up from.
    """
    encoded = system_prompt.encode("utf-8")
    if len(encoded) <= MAX_SEED_BYTES:
        return system_prompt
    log.warning("Rotation seed of %d bytes exceeds the %d-byte exec limit — "
                "keeping the tail", len(encoded), MAX_SEED_BYTES)
    notice = ("[earlier context omitted: the carry-forward was too large to "
              "pass to the harness]\n\n")
    # The notice counts against the same argv entry the seed rides in, so the
    # tail is trimmed to leave room for it rather than added on top. Decoded
    # with errors="ignore" because slicing bytes can land mid-character.
    budget = MAX_SEED_BYTES - len(notice.encode("utf-8"))
    return notice + encoded[-budget:].decode("utf-8", errors="ignore")


SEED_STALE_AFTER_SECONDS = 3600


def _sweep_stale_seeds(seed_dir) -> None:
    """Delete seed files no pane ever consumed.

    A seed is read and deleted by the pane's own shell, so one still sitting
    here an hour later belongs to a pane that never started — a tmux failure
    between the write and the spawn leaves the file behind and nothing else
    ever collects it. Each one is a plaintext dump of the mind's soul and
    recent memory, so they do not get to accumulate.
    """
    cutoff = time.time() - SEED_STALE_AFTER_SECONDS
    try:
        stale = [p for p in seed_dir.glob("*.txt") if p.stat().st_mtime < cutoff]
    except OSError:
        return
    for path in stale:
        try:
            path.unlink()
        except OSError:
            pass


def _seeded_pane_command(
    argv: list[str], system_prompt: str, seed_key: str
) -> list[str]:
    """Hand the pane its carry-forward without putting it in the command.

    A rotation seed is a composed prompt — soul, recent memory, the summary,
    the turns typed during the window — and tmux rejects a `respawn-pane`
    whose command exceeds its own length limit with "command too long". So
    the seed goes to a file and the pane reads it back through a one-line
    shell that then `exec`s codex with it as the opening turn: the tmux
    command stays short regardless of how much context is being carried.
    """
    if not system_prompt:
        return argv

    system_prompt = _capped_seed(system_prompt)
    seed_dir = _require_home() / "rotation-seeds"
    seed_dir.mkdir(parents=True, exist_ok=True)
    _sweep_stale_seeds(seed_dir)
    seed_file = seed_dir / f"{seed_key}.txt"
    seed_file.write_text(system_prompt)
    seed_file.chmod(0o600)
    quoted_seed = shlex.quote(str(seed_file))
    harness = " ".join(shlex.quote(arg) for arg in argv)
    # Read then delete: the seed is one conversation's memory sitting in a
    # file, and it is only ever needed once, at exec time.
    #
    # An unreadable or empty seed still starts codex, without it. The
    # alternative opens the successor on an empty prompt while tmux and the
    # gateway both record a successful rotation; an unseeded terminal is
    # recoverable from the session row, a dead pane is not.
    return [
        "/bin/sh", "-c",
        f'seed=$(cat {quoted_seed}); rm -f {quoted_seed}; '
        f'[ -n "$seed" ] && exec {harness} "$seed"; '
        f'exec {harness}',
    ]


def _tmux(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["tmux", "-L", TMUX_SOCKET, *args],
        capture_output=True, text=True, env=env,
    )


def pty_session_alive(session_id: str) -> bool:
    """True while this session's terminal process is still running.

    The `=` is exact-match: tmux targets are prefix-matched by default, so a
    session whose id is a prefix of another's would answer for it.
    """
    return _tmux("has-session", "-t", f"={tmux_session_name(session_id)}").returncode == 0


def refresh_pty_client(session_id: str) -> bool:
    """Redraw every attached client of this session's pane, in full.

    tmux paints incrementally, so a scroll leaves most cells to the
    emulator; where that goes wrong nothing later repairs it, because tmux
    believes those cells are already correct. `refresh-client` repaints the
    lot from tmux's own model, which is the copy that stays clean.

    Targeting is by client tty rather than by session — `refresh-client`
    takes a client, and a session may have none attached, which is not a
    failure, just nothing to do.
    """
    name = tmux_session_name(session_id)
    listed = _tmux("list-clients", "-t", f"={name}", "-F", "#{client_tty}")
    if listed.returncode != 0:
        return False
    painted = False
    for tty in listed.stdout.split():
        if _tmux("refresh-client", "-t", tty).returncode == 0:
            painted = True
    return painted



def kill_pty_session(session_id: str) -> bool:
    """End the terminal for good. True if there was one to end."""
    name = tmux_session_name(session_id)
    _PTY_PROVIDER.pop(session_id, None)
    if _tmux("kill-session", "-t", f"={name}").returncode != 0:
        return False
    log.info("Killed tmux session %s", name)
    return True


_ROLLOUT_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.IGNORECASE,
)


def _existing_rollout_paths() -> set[Path]:
    if CODEX_HOME is None:
        return set()
    sessions_dir = CODEX_HOME / "sessions"
    if not sessions_dir.exists():
        return set()
    return set(sessions_dir.rglob("*.jsonl"))


def _rollout_exists(thread_id: str) -> bool:
    """A harness_sid is only resumable if its rollout is on *this* CODEX_HOME.

    A thread id can outlive the container that minted it — a redeploy onto a
    fresh volume, a migration to a new host — while hive-comms and the disk
    safety copy still point at it. `codex resume` on a missing rollout dies
    within a second of tmux starting it, which reads identically to a hung
    terminal. Check before trusting either source.
    """
    return any(
        _ROLLOUT_UUID_RE.search(path.name)
        and _ROLLOUT_UUID_RE.search(path.name).group(1).lower() == thread_id.lower()
        for path in _existing_rollout_paths()
    )


def _watch_for_new_thread(session_id: str, before: set[Path]) -> None:
    """A fresh terminal starts bare `codex` with no thread id yet: app-server's
    thread/start mints one without persisting a rollout, and codex only
    writes that file once a real turn begins — there is nothing on disk to
    resume before the user's first message. Poll for the rollout codex
    itself creates and report it, so a later reattach (after the tmux
    session has died) resumes the real conversation instead of starting a
    new one. Gives up once the tmux session ends with nothing ever typed.
    """
    name = tmux_session_name(session_id)
    while _tmux("has-session", "-t", name).returncode == 0:
        new = _existing_rollout_paths() - before
        for path in new:
            match = _ROLLOUT_UUID_RE.search(path.name)
            if match:
                _remember_thread(session_id, match.group(1))
                _report_thread(session_id, match.group(1))
                return
        time.sleep(1.0)


def _watch_for_new_thread_in_background(session_id: str, before: set[Path]) -> None:
    threading.Thread(
        target=_watch_for_new_thread, args=(session_id, before), daemon=True
    ).start()


def _session_env(
    client_ref: str | None, surface: str | None, surface_id: str | None
) -> dict[str, str]:
    """Per-session env the hooks inside the pane need to reach the gateway.

    A tmux pane inherits from the tmux *server*, which was started before
    this session existed and knows nothing about it, so these ride on `-e`
    per pane. Without CLIENT_REF the Stop hook's rotation check bails on
    every fire and a terminal conversation never rotates at all — it just
    grows until the harness's own compaction is the only thing left.
    """
    env: dict[str, str] = {}
    if client_ref:
        env["CLIENT_REF"] = client_ref
    if surface:
        env["SURFACE"] = surface
    if surface_id:
        env["SURFACE_ID"] = surface_id
    return env


def rotate_pty_session(
    session_id: str,
    new_conversation_id: str,
    model: str = "",
    system_prompt: str = "",
    user_prompt: str = "",
    client_ref: str | None = None,
    surface: str | None = None,
    surface_id: str | None = None,
    **kwargs: Any,
) -> bool:
    """Start a fresh codex thread in a live terminal, in place.

    A rotation replaces the *conversation*, not the session and not the
    terminal: the hive session id is permanent, so nothing is renamed. The
    pane's process is respawned onto a fresh codex thread and the attached
    client — and therefore the pty, the websocket and the browser tile above
    it — is never disturbed.

    Codex mints its own thread ids and cannot be handed one, so the new
    thread starts bare and the same background watcher used by a fresh
    terminal reports the id codex writes on the first turn. The rotation
    carry-forward rides in as codex's opening prompt, which is the only
    channel this harness has for it. Returns False when there was no live
    terminal to rotate.

    ``client_ref``/``surface``/``surface_id`` are re-stamped on the new
    process: ``respawn-pane`` builds the pane's environment from the tmux
    server's, which never had them, so a rotation that dropped them would
    hand back a pane whose Stop hook can no longer arm the *next* rotation.
    """
    effort = kwargs.pop("effort", None) or None
    context_window = kwargs.pop("context_window", None)
    rotation_threshold = kwargs.pop("rotation_threshold", None)
    del new_conversation_id, kwargs  # symmetry with the claude harness
    _require_home()

    name = tmux_session_name(session_id)

    if not pty_session_alive(session_id):
        log.info("No live terminal for session %s — nothing to rotate in place",
                 session_id)
        return False

    # The old thread id must go: it belongs to the conversation being
    # replaced, and a later reattach that resumed it would undo the rotation.
    _forget_thread(session_id)

    before = _existing_rollout_paths()
    # respawn-pane builds the pane's environment from the tmux server's, which
    # never had the provider routing either — re-stamp it alongside the
    # session attribution or the rotated pane falls back to OpenAI.
    pty_provider = _PTY_PROVIDER.get(session_id) or {}
    # The model and effort the rotation was handed, never the ones the pane
    # was started on: a switch of model arrives here, and a pane that kept
    # its cached model would run the old one under the new one's label.
    model = model or pty_provider.get("model") or ""
    effort = effort or pty_provider.get("effort")
    pty_provider.update({"model": model, "effort": effort})
    _PTY_PROVIDER[session_id] = pty_provider
    turn_args = _turn_args(model, effort)
    try:
        # Short: a rotation fires inside a request handler, on the event loop.
        role_args, role_env = _role_guard(os.environ.copy(), timeout=3.0)
    except RuntimeError as exc:
        log.warning("Not rotating terminal %s: %s", session_id, exc)
        return False
    cmd = _seeded_pane_command(
        _terminal_argv(None, list(pty_provider.get("args") or []) + turn_args + role_args),
        user_prompt or system_prompt,
        session_id,
    )

    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    overrides = {"CODEX_HOME": str(CODEX_HOME), "HIVE_SURFACE": "terminal", **role_env}
    overrides.update(pty_provider.get("env") or {})
    # The window of the model the rotation was handed, never the cached one.
    overrides.update(_window_env(context_window, rotation_threshold))
    overrides.update(_session_env(client_ref, surface, surface_id))
    env.update(overrides)

    # respawn-pane -k replaces the pane's process without touching the
    # window, the session, or any attached client.
    # No `=` exact-match prefix here: that syntax is for session targets, and
    # tmux parses a pane target differently.
    args = ["respawn-pane", "-k", "-t", name, "-c", str(PROJECT_DIR)]
    for key, value in overrides.items():
        args.extend(["-e", f"{key}={value}"])
    args.append("--")
    args.extend(cmd)

    result = _tmux(*args, env=env)
    if result.returncode != 0:
        raise RuntimeError(
            f"tmux refused to respawn the pane for session {session_id}: "
            f"{(result.stderr or result.stdout).strip()}"
        )

    _watch_for_new_thread_in_background(session_id, before)
    log.info("Rotated the conversation in terminal %s (seed=%d chars)",
             name, len(user_prompt or system_prompt))
    return True


def spawn_pty(
    session_id: str,
    model: str,
    resume_sid: str | None = None,
    harness_sid: str | None = None,
    mcp_config: str = "",
    registry: Any = None,
    config_obj: Any = None,
    mind_id: str = "",
    mind_name: str = MIND_NAME,
    cols: int = 80,
    rows: int = 24,
    client_ref: str | None = None,
    surface: str | None = None,
    surface_id: str | None = None,
    **kwargs: Any,
) -> tuple[subprocess.Popen, int]:
    """Attach a pty to this session's interactive `codex`, starting it if needed.

    Mirrors the claude harness's tmux-backed terminal: the TUI lives in a
    tmux session named for the hive session and outlives every viewer; what
    this returns is a tmux *client* running in a pty of the caller's
    geometry. Calling it again for a session that already has a terminal
    attaches a second client to the same `codex` rather than starting a
    rival one.

    ``resume_sid`` is the gateway conversation id. ``harness_sid`` is the
    separately persisted Codex thread id. A fresh terminal has neither: it
    launches bare `codex`, and a background watcher reports the thread id
    once codex creates one on the first real turn. Every later reattach
    launches with ``codex resume <thread_id>`` — unless that thread's
    rollout no longer exists under this ``CODEX_HOME`` (a migration or a
    redeploy onto a fresh volume), in which case it is discarded and
    treated as fresh.
    """
    del mind_id, mcp_config, config_obj  # unused
    _require_home()
    # A carry-forward comms is still holding: a rotation seeded this
    # conversation and no turn ever landed on it, so the seed has to be
    # applied again or the context the rotation composed is gone. Codex has
    # no system-prompt flag, so it rides in as the opening turn — the same
    # channel a rotation uses. Only reaches the pane when there is no live
    # tmux session, so an ordinary reattach never re-seeds it.
    system_prompt = kwargs.pop("system_prompt", None) or ""
    # A harness switch or a seeded reattach hands the pane its opening user
    # turn. Codex takes every seed as its positional opening prompt, so the
    # two travel the same way and the switch's handover wins.
    opening_turn = kwargs.pop("opening_turn", None) or ""
    effort = kwargs.pop("effort", None) or None
    context_window = kwargs.pop("context_window", None)
    rotation_threshold = kwargs.pop("rotation_threshold", None)
    del kwargs  # remainder unused

    # A rotation respawns this pane without a registry in hand, so the
    # provider routing is resolved once here and kept for the pane's life.
    # The model and effort are kept beside it only as the fallback for a
    # rotation that names none; one that names a model runs that model.
    provider = _resolve_provider(registry, model)
    routing_args = _provider_args(provider, mind_name)
    provider_args = routing_args + _turn_args(model, effort)
    provider_env = (getattr(provider, "env_overrides", None) or {}) if provider else {}
    _PTY_PROVIDER[session_id] = {"args": routing_args, "env": provider_env,
                                 "model": model, "effort": effort}

    if not resume_sid:
        raise ValueError(
            f"spawn_pty for session {session_id} got no conversation id — "
            "the gateway mints one at session creation and must pass it"
        )

    if harness_sid:
        _remember_thread(session_id, harness_sid)

    name = tmux_session_name(session_id)
    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    overrides = {
        "CODEX_HOME": str(CODEX_HOME),
        # A pty spawn is the web terminal by definition — no gateway
        # derivation needed. surface_inject.sh reads this to tell the model
        # which surface each turn arrived on.
        "HIVE_SURFACE": "terminal",
        # The gateway's session row id, for skills that act on the session
        # itself (end-session closes it). Same reason as the chat path.
        "HIVE_SESSION_ID": session_id,
    }
    overrides.update(provider_env)
    overrides.update(_window_env(context_window, rotation_threshold))
    overrides.update(_session_env(client_ref, surface, surface_id))
    env.update(overrides)

    if not pty_session_alive(session_id):
        thread_id = harness_sid or THREADS.get(session_id)
        if thread_id and not _rollout_exists(thread_id):
            # A thread id outlived its rollout — a redeploy onto a fresh
            # volume, a migration to a new host. hive-comms and the disk
            # safety copy still point at it, but `codex resume` on it dies
            # within a second of tmux starting it. Treat it as if this
            # terminal had never had a thread.
            log.warning(
                "Discarding stale thread %s for session %s — no matching "
                "rollout under %s", thread_id, session_id, CODEX_HOME,
            )
            _forget_thread(session_id)
            thread_id = None
        elif thread_id and not harness_sid:
            # Backfill hive-comms from the disk safety copy after an upgrade
            # or a gateway outage during the original thread report.
            _report_thread(session_id, thread_id)
        # A brand-new terminal has no thread yet: launch bare `codex` and
        # let it mint its own on the user's first turn (see
        # _watch_for_new_thread for why this can't be pre-created).
        before = _existing_rollout_paths() if not thread_id else set()
        # Only a pane being started asks the gateway, on a short deadline: a
        # live pane already runs under the guard, and this is the event loop.
        role_args, role_env = _role_guard(env, timeout=3.0)
        overrides.update(role_env)
        cmd = _seeded_pane_command(
            _terminal_argv(thread_id, list(provider_args or []) + role_args),
            opening_turn or system_prompt,
            session_id,
        )

        args: list[str] = []
        for option in _TMUX_OPTIONS:
            args.extend([*option, ";"])
        args.extend(["new-session", "-d", "-s", name, "-c", str(PROJECT_DIR),
                     "-x", str(cols), "-y", str(rows)])
        for key, value in overrides.items():
            args.extend(["-e", f"{key}={value}"])
        args.append("--")
        args.extend(cmd)

        result = _tmux(*args, env=env)
        if result.returncode != 0:
            raise RuntimeError(
                f"tmux refused to start the terminal for session {session_id}: "
                f"{(result.stderr or result.stdout).strip()}"
            )
        log.info("Started tmux session %s (thread=%s)", name, thread_id or "new")
        if not thread_id:
            _watch_for_new_thread_in_background(session_id, before)

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    client_env = dict(env, TERM=_CLIENT_TERM)
    proc = subprocess.Popen(
        ["tmux", "-L", TMUX_SOCKET, "attach-session", "-d", "-t", name],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=client_env,
        cwd=str(PROJECT_DIR),
        preexec_fn=_take_controlling_tty,
        close_fds=True,
    )
    os.close(slave_fd)
    log.info("Attached tmux client to %s for session %s (pid=%d, %dx%d)",
             name, session_id, proc.pid, cols, rows)
    return proc, master_fd
