"""dsh harness adapter template.

Thin spawn/send/kill seam loaded by the shared ``mind_server.py``, the same
shape as the codex adapter: dsh runs one process per chat turn, so ``spawn``
records the session and ``send`` runs the turn. ``mind_server`` routes the
per-turn path by the ``send`` coroutine and the ``session_id``-taking
``kill``.

Unlike codex, dsh takes the conversation id it is handed. The gateway's
conversation id *is* the harness session's id, there is no second
provider-native id to carry, and the two spawn shapes are the same
conversation at different ages: ``--session-id`` for its first process and
``--resume`` for every one after, decided by whether dsh has that session's
log on disk.

The turn comes back as one line of JSON on stdout — the session it ran in,
how it stopped, the assistant text, an error code when there was one, and the
tool traffic — because an exit status can carry none of that.

The system prompt is composed by hive-comms and shipped as
``system_prompt_blocks`` in the spawn payload; this module composes nothing.
It rides in on the conversation's first turn, and the turn travels in a file
rather than in argv, because a composed prompt plus a message runs past
``MAX_ARG_STRLEN`` (128 KiB), which caps one argv entry however much room the
whole command line has.

dsh only ever talks to the inference proxy, so its whole configuration is a
model, the proxy's endpoint and key, and the model's context window — the
last because the profile's one provider route lists no models, and
compaction reads that number as the ceiling.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import fcntl
import json
import logging
import os
import pty
import re
import signal
import struct
import subprocess
import tempfile
import termios
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import context_overflow
import mind_key
import runtime_config
import transcript
from mind_templates import role_guard
from mind_templates import chat_surface

log = logging.getLogger(__name__)

# The mind this adapter runs for, read from the environment the service unit
# provides. The mind server imports every template side by side, so nothing
# here may be stamped into the file at install time.
MIND_NAME = os.environ.get("MIND_NAME") or "mind"


def _project_dir() -> Path:
    """The checkout this module runs from, wherever in it the file sits."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "mind_server.py").exists():
            return parent
    return here.parents[1]


PROJECT_DIR = _project_dir()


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

#: The default when a mind's file names none.
DEFAULT_TURN_TIMEOUT_SECONDS = 1800.0

#: The permission mode every spawn runs under, unless the mind names another.
#: A per-turn harness has nobody to answer an approval prompt, so dsh's own
#: default of asking turns every write outside the cwd into a refusal the
#: model reports as a capability it lacks. A mind's boundary is its host or
#: its container, the same decision the claude and codex adapters run under.
DEFAULT_PERMISSION_MODE = "danger-full-access"

#: What the hive profile's ``apiKeyEnv`` names.
PROXY_KEY_ENV = "HIVE_PROXY_KEY"

#: The env names a mind may carry its proxy credential and endpoint under.
_PROXY_KEY_SOURCES = ("DSH_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_PROXY_URL_SOURCES = ("DSH_PROXY_BASE_URL", "OLLAMA_BASE_URL", "OPENAI_BASE_URL",
                      "ANTHROPIC_BASE_URL")

# session_id -> {"system_prompt", "conversation_id", "model", "proc", ...}
_sessions: dict[str, dict] = {}


def _runtime() -> dict:
    """This mind's runtime.yaml as it is on disk right now.

    Read per call: the settings panel writes the dsh settings into the file
    while this process is serving, and a value bound at import would mean
    every edit waited on a restart. An unreadable file is no settings rather
    than a failed turn.
    """
    try:
        return runtime_config.load_runtime(os.environ.get("MIND_NAME") or MIND_NAME)
    except ValueError:
        return {}


def _dsh_home() -> Path:
    return transcript.dsh_home(MIND_NAME, PROJECT_DIR, _runtime())


class NoDshHome(RuntimeError):
    """This mind declares no dsh home, so dsh has nowhere of its own to run."""


def _require_home() -> Path:
    """The mind's dsh home, or NoDshHome. Never created here."""
    if not transcript.dsh_home_declared(MIND_NAME, PROJECT_DIR, _runtime()):
        raise NoDshHome("no dsh home declared for this mind")
    return _dsh_home()


def _dsh_bin() -> str:
    return transcript.dsh_launcher(_runtime())


def _profile() -> str:
    return str(_runtime().get("dsh_profile") or "hive")


def _permission_mode() -> str:
    return str(_runtime().get("permission_mode") or DEFAULT_PERMISSION_MODE)


def _spawn_dir() -> Path:
    """Where a turn runs. A relative path the model writes lands here."""
    return Path(os.environ.get("DSH_SPAWN_DIR") or str(PROJECT_DIR))


def _spawn_cwd() -> str:
    """The working directory as dsh will record it: symlinks resolved."""
    try:
        return str(_spawn_dir().resolve())
    except OSError:
        return str(_spawn_dir())


def turn_timeout(runtime: dict) -> float | None:
    """How long one turn may be silent, or None for no bound at all.

    Silent, not long (Daniel, 2026-12-05: "If nothing went wrong, we should
    not stop a good run"). The number used to bound the whole turn, which
    cannot tell a busy turn from a dead one. `TurnProgress` is what it is
    measured against.

    Zero is a deliberate choice, not a missing value: a mind would rather risk
    a hung request than be stopped at all. The bound is otherwise the only
    recovery from a model request that hangs rather than fails.
    """
    raw = runtime.get("turn_timeout_seconds")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TURN_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TURN_TIMEOUT_SECONDS
    if seconds != seconds or seconds == float("inf"):
        # Not a number a silence can be measured against. Bounded, as a typo is.
        return DEFAULT_TURN_TIMEOUT_SECONDS
    return None if seconds <= 0 else seconds


#: The longest a command's own limit is believed. The shell caps a command at
#: ten minutes; a line claiming more than an hour is a line not to hold a
#: stall check open on.
CALL_LIMIT_CEILING_SECONDS = 3600.0
#: How many finished commands a stop message names.
FINISHED_NAMED = 3
_CAPTION_NOISE = re.compile(r"[\x00-\x1f\x7f]+")


def _span(seconds: float) -> str:
    """A length of time in the words a person would use for it."""
    whole = max(int(round(seconds)), 0)
    if whole < 120:
        return f"{whole} second" + ("" if whole == 1 else "s")
    minutes = int(round(whole / 60))
    if minutes < 120:
        return f"{minutes} minutes"
    hours, rest = divmod(minutes, 60)
    return f"{hours} hours" + (f" {rest} minutes" if rest else "")


class TurnProgress:
    """What one turn has done, and whether it has stalled.

    A turn is stalled when nothing has come from the harness for the mind's
    limit: no output, no command starting and none finishing. A command that
    is still inside its own time limit holds that clock, so a ten-minute test
    run is not read as ten minutes of nothing. How long the turn has run is
    never the question.

    Made fresh for each turn and owned by it. A resident process outlives its
    turns, and a record kept on the process would have one turn's unfinished
    command answering for the next turn's silence.

    `reports_done` is whether this process says when a command ends. An older
    runner announces a call starting and nothing after, so its calls are
    counted as signs of life and never as something outstanding: waiting on a
    line that is never written would hold the clock for good.
    """

    def __init__(self, limit: float | None, *, reports_done: bool,
                 clock=time.monotonic) -> None:
        self.limit = limit
        self.reports_done = reports_done
        self._clock = clock
        self._last = clock()
        #: Calls announced and not yet ended: id -> (label, started, own limit).
        self._open: dict[str, tuple[str, float, float | None]] = {}
        self._finished: list[str] = []
        self._finished_count = 0
        self._started_count = 0
        self._last_started: str | None = None
        self._ended_at: float | None = None

    @staticmethod
    def _label(name: str, caption: Any) -> str:
        text = _CAPTION_NOISE.sub(" ", caption).strip() if isinstance(caption, str) else ""
        # A caption cut mid-character arrives as half of one, which the first
        # strict encoder downstream refuses - on the path reporting a failure.
        text = text.encode("utf-8", "ignore").decode("utf-8")
        return f'{name} ("{text[:160]}")' if text else name

    def output(self) -> None:
        """Anything the harness wrote that is not a command starting or ending."""
        self._last = self._clock()

    def call(self, call: dict) -> None:
        """A command started."""
        now = self._clock()
        self._last = now
        label = self._label(str(call.get("name") or "a command"), call.get("description"))
        self._started_count += 1
        self._last_started = label
        call_id = call.get("id")
        if not self.reports_done or not isinstance(call_id, str):
            return
        raw = call.get("limitMs")
        own: float | None = None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 < raw < float("inf"):
            own = min(raw / 1000.0, CALL_LIMIT_CEILING_SECONDS)
        self._open[call_id] = (label, now, own)

    def done(self, call_id: Any) -> None:
        """A command ended. One this turn never saw start is only a sign of life."""
        self._last = self._clock()
        seen = self._open.pop(call_id, None) if isinstance(call_id, str) else None
        if seen is None:
            return
        self._finished_count += 1
        self._finished = (self._finished + [seen[0]])[-FINISHED_NAMED:]

    def _quiet_since(self) -> float:
        held = [started + own for _, started, own in self._open.values() if own is not None]
        return max([self._last, *held])

    def remaining(self) -> float | None:
        """Seconds until this turn would count as stalled; None with no limit."""
        if self.limit is None:
            return None
        return self._quiet_since() + self.limit - self._clock()

    def stalled(self) -> bool:
        left = self.remaining()
        return left is not None and left <= 0

    def ended(self) -> None:
        """The harness closed its output. What is left is its process exiting."""
        self._ended_at = self._clock()

    def describe(self) -> str:
        """Why the turn was stopped: what it waited on, how long, what was done."""
        now = self._clock()
        if self._ended_at is not None:
            return ("The turn was stopped because the harness finished writing and its"
                    f" process then did not exit for {_span(now - self._ended_at)}."
                    " It left no report of the turn.")
        if self._open:
            label, started, own = min(self._open.values(), key=lambda entry: entry[1])
            waited = f"the command {label} was started {_span(now - started)} ago and never returned"
            if own is not None:
                waited += f", though its own limit is {_span(own)}"
        elif self.reports_done and self._started_count:
            # Every command it started is known to have ended, so the silence
            # is the model's.
            waited = (f"the model produced no output for {_span(now - self._last)}"
                      " after its last command finished")
        else:
            waited = f"nothing came from the harness for {_span(now - self._last)}"
            if self._last_started:
                waited += f"; the last thing it reported was starting the command {self._last_started}"
        if not self.reports_done and self._started_count:
            done = (f"It had started {self._started_count} command"
                    + ("" if self._started_count == 1 else "s")
                    + "; this harness build does not say which of them finished.")
        elif self._finished_count:
            done = (f"Before that it had finished {self._finished_count} command"
                    + ("" if self._finished_count == 1 else "s") + ", most recently "
                    + ", ".join(reversed(self._finished)) + ".")
        else:
            done = "It had finished no commands."
        return f"The turn was stopped because it stalled: {waited}. {done}"


#: The longest a wait for the next line lasts before the silence is looked at.
STALL_CHECK_SECONDS = 30.0


def _wait_for_progress(progress: TurnProgress) -> float:
    """How long to wait for the next line before looking at the turn again."""
    left = progress.remaining()
    if left is None:
        return STALL_CHECK_SECONDS
    return min(STALL_CHECK_SECONDS, max(left, 0.01))


def _line_object(line: str) -> dict | None:
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def tool_call(line: str) -> dict | None:
    """What a line announcing a command says about it, or None.

    The runner writes one ``{"tool": {"id", "name", ...}}`` line as a command
    starts, with the caption the model gave it and the time limit the shell
    holds it to when it has them. Never the command itself: that is where a
    credential rides.
    """
    parsed = _line_object(line)
    call = parsed.get("tool") if parsed else None
    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
        return None
    if "sessionId" in parsed or "delta" in parsed or "progress" in parsed:
        return None
    return call


def tool_done(line: str) -> str | None:
    """The id of the command a ``{"tool_done": {"id"}}`` line ends, or None."""
    parsed = _line_object(line)
    ended = parsed.get("tool_done") if parsed else None
    call_id = ended.get("id") if isinstance(ended, dict) else None
    return call_id if isinstance(call_id, str) and call_id else None


def _goal_rounds(runtime: dict, requested: Any = None) -> int:
    """How many goal rounds this dispatch is driven for; 1 is one reply.

    The dispatch decides: only one that asks for a goal gets rounds, so a
    person's question is one reply however the mind is configured.
    runtime.yaml's ``goal_rounds`` is a ceiling on what a dispatch may ask
    for, never a default for one that asked for nothing.
    """
    try:
        rounds = int(requested)
    except (TypeError, ValueError):
        return 1
    if rounds <= 1:
        return 1
    try:
        cap = int(runtime.get("goal_rounds"))
    except (TypeError, ValueError):
        cap = 0
    return min(rounds, cap) if cap >= 1 else rounds


def session_persisted(conversation_id: str) -> bool:
    """Whether dsh holds this conversation's log on disk."""
    return transcript.dsh_path(conversation_id, _spawn_cwd(), _dsh_home()) is not None


def _conversation_flags(conversation_id: str) -> list[str]:
    """Flags binding one dsh process to one conversation id — the gateway's.

    A log on disk means the conversation has spoken before, so continue it;
    none means this is its first process, so declare the id. dsh refuses to
    substitute one branch for the other, which is why the choice is made here
    and made from disk.
    """
    if session_persisted(conversation_id):
        return ["--resume", conversation_id]
    return ["--session-id", conversation_id]


def _source_hooks(env: dict[str, str]) -> str:
    """The mind's own hooks file: the env's when it names one, else
    ``$DSH_HOME/hooks.json`` when that exists. The availability check uses
    the same rule."""
    if env.get("DSH_HOOKS_CONFIG"):
        return env["DSH_HOOKS_CONFIG"]
    hooks = _dsh_home() / "hooks.json"
    return str(hooks) if hooks.is_file() else ""


def _hooks_env(env: dict[str, str], timeout: float = 10.0) -> dict[str, str]:
    """The hooks file and the role grants a dsh process is started with.

    dsh loads its Claude-dialect hook bridge only when DSH_HOOKS_CONFIG names
    a file. It is pointed at the file `role_guard` writes for every spawn
    (feature 10.18): the mind's own hooks, each gated by its roles, plus the
    role guard on every tool, so a mind given roles mid-conversation is
    already held to them. Raised when the gateway cannot say what the mind
    may use — a mind that cannot be held to its roles is not run.
    """
    return role_guard.prepare(
        _dsh_home(), _source_hooks(env), env.get("MIND_ID") or MIND_NAME,
        env.get("COMMS_URL", ""), mind_key.resolve("COMMS_BEARER_TOKEN", environ=env), timeout=timeout)


def _first(names: tuple[str, ...], env: dict[str, str]) -> str:
    for name in names:
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def _chat_wire_base(env: dict[str, str]) -> str:
    """The proxy's base as the chat-completions wire addresses it: under /v1.

    ``DSH_PROXY_BASE_URL`` is taken as written. Any other variable names the
    proxy by its own convention, and ``ANTHROPIC_BASE_URL`` and
    ``OLLAMA_BASE_URL`` stop short of the /v1 their clients append for
    themselves — dsh appends nothing, so posting to that root is a 404.
    """
    explicit = str(env.get("DSH_PROXY_BASE_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    base = _first(_PROXY_URL_SOURCES, env).rstrip("/")
    if base and not base.endswith("/v1"):
        base += "/v1"
    return base


def _model_env(model: str, env: dict[str, str], context_window: int | None) -> dict[str, str]:
    """The model, the proxy's endpoint and key, and the model's window.

    The window is not optional: the profile's provider route lists no models,
    so this one number sizes every model the route serves. It is the window of
    the model this turn runs, read off the proxy's row for it — never
    runtime.yaml's, which is the mind's default model's and is wrong for a
    conversation on any other. Refusing here names what the operator can fix;
    a borrowed window sizes the turn against room it does not have.
    """
    window = context_window
    if not window:
        raise RuntimeError(
            f"no context window is known for {model}: the inference proxy declares "
            "none for it, or could not be reached"
        )
    out = {
        "DSH_MODEL": model,
        "DSH_PROXY_BASE_URL": _chat_wire_base(env),
        "DSH_MODEL_CONTEXT_WINDOW": str(window),
    }
    key = _first(_PROXY_KEY_SOURCES, env)
    if key:
        out[PROXY_KEY_ENV] = key
    return out


def _provider_env(provider: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in (getattr(provider, "env_overrides", None) or {}).items()}


def _resolve_provider(registry: Any, model: str) -> Any:
    if registry is None or not model:
        return None
    try:
        return registry.get_provider(model)
    except (ValueError, KeyError):
        return None


async def _reap_proc(proc: asyncio.subprocess.Process | None) -> None:
    """Kill the dsh process group and wait for it to exit.

    The launcher is a node process that spawns tool and code-runtime children;
    ``start_new_session`` puts the whole turn in one group so ``killpg`` takes
    it down together instead of orphaning the children. Safe when proc is None
    or already gone.
    """
    if proc is None or proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        log.warning("dsh pid %s did not exit within 5s of SIGKILL", proc.pid)


async def spawn(
    session_id: str,
    model: str,
    resume_sid: str | None = None,
    harness_sid: str | None = None,
    surface_prompt: str | None = None,
    allowed_directories: list[str] | None = None,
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
    """Record the session. No subprocess yet — dsh is per-turn.

    ``resume_sid`` is the gateway's conversation id and dsh runs under it
    directly; a mind handed none raises rather than inventing one.
    """
    del harness_sid, allowed_directories, mind_id, mcp_config, config_obj
    _log = logger or log
    _require_home()
    if not resume_sid:
        raise ValueError(
            f"spawn for session {session_id} got no conversation id — "
            "the gateway mints one at session creation and must pass it"
        )
    if system_prompt_blocks and surface_prompt:
        full_prompt = f"{system_prompt_blocks}\n\n{surface_prompt}"
    else:
        full_prompt = surface_prompt or system_prompt_blocks
    surface = kwargs.get("surface") or ""
    state = {
        "system_prompt": full_prompt,
        "conversation_id": resume_sid,
        "model": model,
        "proc": None,
        "provider": _resolve_provider(registry, model),
        "context_window": kwargs.get("context_window") or None,
        "rotation_threshold": kwargs.get("rotation_threshold") or None,
        "mind_name": mind_name,
        "client_ref": client_ref or "",
        "surface": surface,
        "surface_id": kwargs.get("surface_id") or "",
        "hive_surface": chat_surface(surface),
        "killed": False,
    }
    _sessions[session_id] = state
    _log.info("dsh session %s initialised (model=%s, conversation=%s, persisted=%s)",
              session_id, model, resume_sid, session_persisted(resume_sid))
    return state


def streamed_message(line: str) -> str | None:
    """The prose of a completed assistant message, from one stdout line.

    The surface writes one ``{"message": "..."}`` line per completed assistant
    message, and this is what makes a turn reach a surface while it is still
    running. Without it the only text this adapter yields is the turn report's,
    at the end — so a mind that speaks, dispatches work and speaks again
    arrives as one block when the slowest delegate has finished, which is the
    silence Daniel described.

    Deliberately not the ``{"delta": ...}`` lines beside it. Those are
    fragments, and a surface that sends a message per token would send a
    hundred of them; the message line is the boundary the surfaces want.
    """
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    message = parsed.get("message")
    # `sessionId` is the report, which carries the final text and is yielded
    # by `send` itself; `delta` and `progress` are a fragment and a round.
    if not isinstance(message, str) or not message:
        return None
    if "sessionId" in parsed or "delta" in parsed or "progress" in parsed:
        return None
    return message


def parse_report(lines: list[str]) -> dict | None:
    """The turn report out of a process's stdout, or None if it wrote none.

    The surface writes exactly one line of JSON carrying ``sessionId``; other
    stdout — a plugin's chatter, a warning from node — is passed over rather
    than mistaken for it.
    """
    for line in reversed(lines):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "sessionId" in parsed and "progress" not in parsed:
            return parsed
    return None


def _text_event(text: str) -> dict:
    return {"type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _no_text_diagnostic(report: dict) -> str:
    """What to show for a turn that completed without assistant text."""
    traffic = report.get("traffic") or {}
    parts = [f"No assistant text this turn (dsh stopped on: {report.get('outcome', 'unknown')})."]
    emitted = traffic.get("emitted") or 0
    if emitted:
        parts.append(
            f"The model emitted {emitted} tool call(s): {traffic.get('succeeded') or 0} "
            f"succeeded, {traffic.get('failed') or 0} failed, "
            f"{traffic.get('unanswered') or 0} went unanswered."
        )
    else:
        parts.append("It emitted no tool calls either.")
    error = report.get("error")
    if error:
        parts.append(f"Error: {error.get('code')}: {error.get('message')}")
    return "\n\n".join(parts)


def _patch_args() -> list[str]:
    """``--patch`` with the mind's rendered agent overlay, when one exists.

    The skill render writes the mind's agents as dsh delegate tools into
    ``$DSH_HOME/agents.patch.yml``. A mind with no agents has no file, and a
    patch naming a missing file is a launch dsh refuses.
    """
    overlay = _dsh_home() / "agents.patch.yml"
    return ["--patch", str(overlay)] if overlay.is_file() else []


def turn_command(session_id: str, task_path: str, objective_path: str | None = None,
                 rounds: int = 1) -> list[str]:
    """The argv one chat turn runs. The task itself is in the file."""
    state = _sessions[session_id]
    runtime = _runtime()
    cmd = [_dsh_bin(), "--profile", _profile(), *_patch_args(),
           *_conversation_flags(state["conversation_id"])]
    if objective_path is not None:
        cmd += ["--goal-rounds", str(rounds),
                "--goal-objective-file", objective_path]
        if runtime.get("stop_on_failed_call") is True:
            cmd.append("--stop-on-failed-call")
    cmd += ["--task-file", task_path]
    return cmd


#: The image types dsh's read_image opens, by the extension it reads them by.
_IMAGE_SUFFIXES = {"image/jpeg": ".jpg", "image/png": ".png",
                   "image/webp": ".webp", "image/gif": ".gif"}


def _save_attached_images(images: list[dict]) -> tuple[list[Path], list[str]]:
    """Write each attached image to a file the dsh process can open.

    Returns the saved paths and, for each image that could not be saved, the
    reason in words. A failure is per image: one unreadable attachment does not
    cost the others.
    """
    saved: list[Path] = []
    failures: list[str] = []
    directory = _dsh_home() / "attachments"
    for index, image in enumerate(images, start=1):
        if not isinstance(image, dict):
            failures.append(f"image {index} arrived in a shape this mind cannot read")
            continue
        media_type = str(image.get("media_type") or "image/jpeg").lower()
        suffix = _IMAGE_SUFFIXES.get(media_type)
        if suffix is None:
            failures.append(f"image {index} is {media_type}, which read_image cannot open")
            continue
        try:
            data = base64.b64decode(image.get("data") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            failures.append(f"image {index} arrived as unreadable data")
            continue
        if not data:
            failures.append(f"image {index} arrived empty")
            continue
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handle, raw_path = tempfile.mkstemp(prefix="image-", suffix=suffix, dir=directory)
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
        except OSError as exc:
            failures.append(f"image {index} could not be written ({exc.strerror or exc})")
            continue
        saved.append(Path(raw_path))
    return saved, failures


async def _model_takes_images(model: str) -> bool | None:
    """Whether the inference proxy says this model reads pictures.

    True, False, or None when the proxy does not say or cannot be read. Only
    False withholds an image: almost no model declares the flag, and treating
    unknown as no would keep every attachment from minds that can see them.
    """
    import models_api  # the mind server's own; imported late, as the server is

    try:
        rows = await models_api.build_catalog(MIND_NAME, harness="dsh")
    except Exception:  # noqa: BLE001 — a listing that cannot be read says nothing
        return None
    for row in rows:
        if row.get("name") == model:
            flag = row.get("accepts_images")
            return flag if isinstance(flag, bool) else None
    return None


def _with_attachment_paths(content: str, paths: list[Path]) -> str:
    """The turn's text with every saved attachment named for read_image."""
    if not paths:
        return content
    lines = [f"[Attached image saved at {path} — open it with read_image to see it.]"
             for path in paths]
    return "\n\n".join([content, *lines]) if content else "\n\n".join(lines)


async def send(
    session_id: str,
    content: str,
    images: list[dict] | None = None,
    db: Any = None,
) -> AsyncGenerator[dict, None]:
    """Run one dsh turn and yield assistant + result events.

    The composed prompt rides in on the conversation's first turn, the way it
    does for codex: a system prompt submitted to nothing reaches no transcript.
    """
    del db
    state = _sessions.get(session_id)
    if state is None:
        log.error("No state for dsh session %s", session_id)
        yield {"type": "result", "is_error": True}
        return
    state["killed"] = False
    conversation_id = state["conversation_id"]
    if images:
        # dsh takes no inline image, but its read_image tool opens a file. Each
        # attachment is written where the dsh process can read it and the turn
        # names the path, so the model sees the picture rather than the
        # operator being told it never arrived.
        if await _model_takes_images(state["model"]) is False:
            saved, failures = [], [f"{state['model']} takes no image input, so"
                                   f" {'it was' if len(images) == 1 else 'they were'}"
                                   " not shown to it"]
            unsent = len(images)
        else:
            saved, failures = _save_attached_images(images)
            unsent = len(failures)
        content = _with_attachment_paths(content, saved)
        if failures:
            log.warning("dsh session %s: attachment(s) not saved: %s", session_id,
                        "; ".join(failures))
            yield _text_event(f"({unsent} attached image(s) did not reach the model: "
                              + "; ".join(failures) + ".)")
    resuming = session_persisted(conversation_id)
    task = content if resuming else f"{state['system_prompt']}\n\n---\n\n{content}"

    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    env.update(_provider_env(state.get("provider")))
    try:
        env.update(_model_env(state["model"], env, state.get("context_window")))
    except RuntimeError as exc:
        log.error("dsh session %s: %s", session_id, exc)
        yield _text_event(f"Error: {exc}")
        yield {"type": "result", "session_id": conversation_id, "stop_reason": "error",
               "is_error": True, "error_code": "MIND_MISCONFIGURED", "error": str(exc)}
        return
    env["DSH_HOME"] = str(_dsh_home())
    try:
        env.update(await asyncio.to_thread(_hooks_env, env))
    except (RuntimeError, OSError, ValueError) as exc:
        log.error("dsh session %s: %s", session_id, exc)
        yield _text_event(f"Error: {exc}")
        yield {"type": "result", "session_id": conversation_id, "stop_reason": "error",
               "is_error": True, "error_code": "MIND_MISCONFIGURED", "error": str(exc)}
        return
    env["DSH_PERMISSION_MODE"] = _permission_mode()
    env["MIND_NAME"] = MIND_NAME
    env["HIVE_SESSION_ID"] = session_id
    env.update(_window_env(state.get("context_window"),
                           state.get("rotation_threshold")))
    # HIVE_SURFACE is set, or cleared: never one inherited from the mind's
    # own environment.
    env.pop("HIVE_SURFACE", None)
    for key, name in (("client_ref", "CLIENT_REF"), ("surface", "SURFACE"),
                      ("surface_id", "SURFACE_ID"), ("hive_surface", "HIVE_SURFACE")):
        if state.get(key):
            env[name] = state[key]

    runtime = _runtime()
    handle, task_path = tempfile.mkstemp(prefix="dsh-turn-", suffix=".txt")
    objective_path: str | None = None
    lines: list[str] = []
    stderr = b""
    #: Every completed message already sent to the surface this turn, in
    #: order. The turn report repeats the last of them, and yielding it again
    #: would have the surface deliver the mind's closing words twice.
    streamed: list[str] = []
    returncode: int | None = None
    timed_out = False
    stopped_because = ""
    # This harness's dispatch has no line saying what it reports, and needs
    # none: the runner that first wrote a command's start in this mode is the
    # one that first wrote its end, so a start seen here is one whose end
    # will follow.
    progress = TurnProgress(turn_timeout(runtime), reports_done=True)
    reading: asyncio.Task[bytes] | None = None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(task)
        # Asked for by this dispatch only; the next one asks again or not.
        rounds = _goal_rounds(runtime, state.pop("goal_rounds", None))
        if rounds > 1:
            # The objective travels apart from the task: the first turn is the
            # composed prompt and the message together, and the round driver
            # quotes the objective into every round.
            obj_handle, objective_path = tempfile.mkstemp(prefix="dsh-goal-", suffix=".txt")
            with os.fdopen(obj_handle, "w", encoding="utf-8") as fh:
                fh.write(content)
        cmd = turn_command(session_id, task_path, objective_path, rounds)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024,
                env=env,
                cwd=str(_spawn_dir()),
                start_new_session=True,
            )
        except OSError as exc:
            # A spawn that never started is its own failure: a stream ending
            # with no frames reads at the gateway as a quiet model.
            log.error("dsh session %s: could not spawn %s: %s", session_id, cmd[0], exc)
            yield _text_event(f"The harness could not be started: {exc}")
            yield {"type": "result", "session_id": conversation_id,
                   "stop_reason": "not-spawned", "is_error": True,
                   "error_code": "HARNESS_NOT_SPAWNED", "error": str(exc)}
            return
        state["proc"] = proc
        try:
            if proc.stdout is not None:
                # One read kept across the waits rather than started again on
                # each: a readline cancelled mid-line loses the line.
                while True:
                    if reading is None:
                        reading = asyncio.ensure_future(proc.stdout.readline())
                    done, _ = await asyncio.wait(
                        {reading}, timeout=_wait_for_progress(progress))
                    if not done:
                        if progress.stalled():
                            raise TimeoutError
                        continue
                    raw = reading.result()
                    reading = None
                    if not raw:
                        break
                    line = raw.decode(errors="replace")
                    lines.append(line)
                    call = tool_call(line)
                    ended = tool_done(line) if call is None else None
                    if call is not None:
                        progress.call(call)
                    elif ended is not None:
                        progress.done(ended)
                    elif _line_object(line) is not None:
                        # Only what the runner wrote. Node's own chatter on
                        # this stream is not the turn doing anything.
                        progress.output()
                    # Yielded here rather than collected: the gateway
                    # relays each event to the surface as it arrives, so
                    # this is the whole difference between the mind being
                    # read while it works and being read when it stops.
                    message = streamed_message(line)
                    if message is not None:
                        streamed.append(message)
                        yield _text_event(message)
            # The output has ended, so what is left is the process letting
            # go. One that never does is silent in the same sense.
            progress.ended()
            async with asyncio.timeout(progress.limit):
                if proc.stderr is not None:
                    stderr = await proc.stderr.read()
                returncode = await proc.wait()
        except TimeoutError:
            if parse_report(lines) is not None:
                # The turn was reported and only the process lingered: a
                # child holding the pipe open, say. The report is the answer,
                # and discarding it would call a finished turn a stalled one.
                log.warning("dsh session %s: the turn was reported and the process then"
                            " did not exit; the report stands", session_id)
            else:
                timed_out = True
                stopped_because = progress.describe()
                log.error("dsh session %s: %s", session_id, stopped_because)
        except ValueError as exc:
            log.error("dsh session %s: unreadable dsh output: %s", session_id, exc)
            stderr = str(exc).encode()
        # Every turn, not only abandoned ones: the leader exiting does not take
        # its tool children with it.
        await _reap_proc(proc)
        state["proc"] = None
    finally:
        if reading is not None and not reading.done():
            # A turn abandoned mid-read - stalled, or its reader gone - leaves
            # this task holding the pipe with nobody to take its result.
            reading.cancel()
        for path in (task_path, objective_path):
            if path is not None:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    if timed_out:
        yield _text_event(stopped_because)
        yield {"type": "result", "session_id": conversation_id, "stop_reason": "timeout",
               "is_error": True, "error_code": "TURN_TIMEOUT"}
        return

    report = parse_report(lines)
    if report is None and state.get("killed"):
        yield {"type": "result", "session_id": conversation_id, "stop_reason": "stopped",
               "is_error": False}
        return
    if report is None:
        # A process that wrote no report did not complete a turn, whatever its
        # exit status says.
        detail = stderr.decode(errors="replace").strip()[-2000:]
        log.error("dsh session %s: no turn report (rc=%s) %s", session_id, returncode, detail)
        yield _text_event(f"The harness exited without reporting a turn (exit {returncode})."
                          + (f"\n\n{detail}" if detail else ""))
        yield {"type": "result", "session_id": conversation_id, "stop_reason": "no-report",
               "is_error": True}
        return

    text = str(report.get("text") or "")
    if streamed:
        # The report's text is the last message the surface already carried.
        # Anything else is a turn whose closing words never streamed, which is
        # worth sending rather than dropping on a bookkeeping rule.
        if text and text != streamed[-1]:
            yield _text_event(text)
    else:
        yield _text_event(text if text else _no_text_diagnostic(report))
    yield turn_result(report, conversation_id)


def turn_result(report: dict, conversation_id: str) -> dict:
    """The result event for one dsh turn report.

    Two outcomes are the gateway's to act on rather than the user's to read.
    An overflow is coded ``CONTEXT_WINDOW_EXCEEDED`` whatever words the
    provider used, because the gateway rotates on the code. A goal run that
    stopped because the conversation reached its rotation threshold is
    ``rotation_needed``: unfinished, not failed, and carrying the objective
    and the rounds left so the gateway can rotate once and re-dispatch it.
    dsh never rotates itself.
    """
    outcome = str(report.get("outcome") or "unknown")
    result: dict[str, Any] = {
        "type": "result",
        "session_id": str(report.get("sessionId") or conversation_id),
        "stop_reason": outcome,
        "traffic": report.get("traffic") or {},
        "is_error": outcome not in ("completed", "rotation_needed"),
    }
    if outcome == "rotation_needed":
        result["rotation_needed"] = True
        goal = report.get("goal")
        if isinstance(goal, dict):
            result["goal"] = goal
    error = report.get("error")
    if error:
        result["error_code"] = error.get("code")
        result["error"] = error.get("message")
        if context_overflow.is_overflow(error.get("code"), error.get("message")):
            result["error_code"] = context_overflow.CONTEXT_WINDOW_EXCEEDED
    return result


async def interrupt(session_id: str) -> bool:
    """Stop the turn in flight; the conversation lives on disk and survives."""
    state = _sessions.get(session_id)
    proc = (state or {}).get("proc")
    if proc is None or proc.returncode is not None:
        return False
    state["killed"] = True
    await _reap_proc(proc)
    return True


async def kill(session_id: str) -> None:
    """Reap any turn in flight and drop the session state."""
    state = _sessions.pop(session_id, None)
    if state is not None:
        state["killed"] = True
        await _reap_proc(state.get("proc"))
    log.info("dsh session %s killed", session_id)


# Browser terminal (tmux-backed), on the same socket as the other adapters: a
# session runs on one harness at a time, and one server keeps the options and
# lifetime of every pane this mind hosts in one place.
TMUX_SOCKET = f"{MIND_NAME}-terminal"

_TMUX_OPTIONS = [
    ["set", "-g", "exit-empty", "off"],
    ["set", "-g", "status", "off"],
    ["set", "-g", "prefix", "None"],
    ["set", "-g", "escape-time", "0"],
    ["set", "-g", "history-limit", "50000"],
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
    """Make the pty the child's controlling terminal, so SIGWINCH reaches it."""
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _tmux(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", "-L", TMUX_SOCKET, *args],
                          capture_output=True, text=True, env=env)


def pty_session_alive(session_id: str) -> bool:
    """True while this session's terminal is running. `=` is exact-match."""
    return _tmux("has-session", "-t", f"={tmux_session_name(session_id)}").returncode == 0


def refresh_pty_client(session_id: str) -> bool:
    """Redraw every attached client of this session's pane, in full."""
    listed = _tmux("list-clients", "-t", f"={tmux_session_name(session_id)}",
                   "-F", "#{client_tty}")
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
    if _tmux("kill-session", "-t", f"={name}").returncode != 0:
        return False
    log.info("Killed tmux session %s", name)
    return True


def _context_file(context: str) -> Path | None:
    """One process-owned opening context for the interactive runner.

    Whitespace is nothing: dsh refuses a context file it cannot make a turn
    out of, and a refusal is a dead pane. No file brings the pane up unseeded,
    which the session row can recover.
    """
    if not context.strip():
        return None
    directory = _dsh_home() / "terminal-context"
    directory.mkdir(parents=True, exist_ok=True)
    handle, raw_path = tempfile.mkstemp(prefix="context-", suffix=".txt", dir=directory)
    path = Path(raw_path)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(transcript_capped(context))
        path.chmod(0o600)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def transcript_capped(context: str) -> str:
    """An opening context no larger than any handover may be."""
    raw = context.encode("utf-8")
    if len(raw) <= transcript.MAX_HANDOVER_BYTES:
        return context
    return raw[-transcript.MAX_HANDOVER_BYTES:].decode("utf-8", errors="ignore")


def terminal_argv(conversation_id: str, context_file: Path | None = None, *,
                  context_as_turn: bool = False) -> list[str]:
    """The persistent dsh prompt loop hosted by one tmux pane.

    ``context_as_turn`` is how a handover or a staged rotation's seed gets
    answered: the runner queues an opening context by default, which would
    leave the user's question in the transcript with no reply coming.
    """
    cmd = [_dsh_bin(), "--profile", _profile(), *_patch_args(),
           *_conversation_flags(conversation_id), "--interactive"]
    if context_file is not None:
        cmd += ["--context-file", str(context_file)]
        if context_as_turn:
            cmd.append("--context-as-turn")
    return cmd


def _pane_env(model: str, registry: Any, client_ref: str | None, surface: str | None,
              surface_id: str | None, session_id: str, context_window: int | None,
              rotation_threshold: int | None = None) -> dict[str, str]:
    provider = _resolve_provider(registry, model)
    mind_key.refresh()
    merged = dict(os.environ)
    merged.update(_provider_env(provider))
    env = _provider_env(provider)
    env.update(_model_env(model, merged, context_window))
    env["DSH_HOME"] = str(_dsh_home())
    env.update(_hooks_env(merged, timeout=3.0))
    env["DSH_PERMISSION_MODE"] = _permission_mode()
    env["HIVE_SURFACE"] = "terminal"
    env["HIVE_SESSION_ID"] = session_id
    env["MIND_NAME"] = MIND_NAME
    env.update(_window_env(context_window, rotation_threshold))
    if client_ref:
        env["CLIENT_REF"] = client_ref
    if surface:
        env["SURFACE"] = surface
    if surface_id:
        env["SURFACE_ID"] = surface_id
    return env


def _start_pane(name: str, cmd: list[str], overrides: dict[str, str], cols: int,
                rows: int) -> None:
    args: list[str] = []
    for option in _TMUX_OPTIONS:
        args.extend([*option, ";"])
    args.extend(["new-session", "-d", "-s", name, "-c", _spawn_cwd(),
                 "-x", str(cols), "-y", str(rows)])
    for key, value in overrides.items():
        args.extend(["-e", f"{key}={value}"])
    args.append("--")
    args.extend(cmd)
    result = _tmux(*args, env=dict(os.environ, **overrides))
    if result.returncode != 0:
        raise RuntimeError(f"tmux refused to start the terminal {name}: "
                           f"{(result.stderr or result.stdout).strip()}")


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
    """Attach a pty to this session's interactive dsh, starting it if needed.

    The prompt loop lives in a tmux session named for the hive session and
    outlives every viewer; what this returns is a tmux client in a pty of the
    caller's geometry. ``opening_turn`` — a harness switch's handover or a
    carry-forward comms still holds — reaches only a pane being started, and
    enters as the conversation's first user turn.
    """
    del harness_sid, mcp_config, config_obj, mind_id, mind_name
    _require_home()
    opening_turn = kwargs.pop("opening_turn", None) or kwargs.pop("system_prompt", None) or ""
    context_window = kwargs.pop("context_window", None)
    rotation_threshold = kwargs.pop("rotation_threshold", None)
    if not resume_sid:
        raise ValueError(
            f"spawn_pty for session {session_id} got no conversation id — "
            "the gateway mints one at session creation and must pass it"
        )
    state = _sessions.get(session_id)
    if state is not None and state.get("proc") is not None:
        raise RuntimeError("a chat turn is still running for this conversation")

    name = tmux_session_name(session_id)
    overrides = _pane_env(model, registry, client_ref, surface, surface_id,
                          session_id, context_window, rotation_threshold)
    if not pty_session_alive(session_id):
        context_file = _context_file(opening_turn)
        try:
            _start_pane(name, terminal_argv(resume_sid, context_file,
                                            context_as_turn=context_file is not None),
                        overrides, cols, rows)
        except Exception:
            if context_file is not None:
                context_file.unlink(missing_ok=True)
            raise
        log.info("Started tmux session %s (model=%s, conversation=%s)", name, model, resume_sid)

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen(
        ["tmux", "-L", TMUX_SOCKET, "attach-session", "-d", "-t", name],
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        env=dict(os.environ, **overrides, TERM=_CLIENT_TERM),
        cwd=_spawn_cwd(),
        preexec_fn=_take_controlling_tty,
        close_fds=True,
    )
    os.close(slave_fd)
    return proc, master_fd


def rotate_pty_session(
    session_id: str,
    new_conversation_id: str,
    model: str = "",
    system_prompt: str = "",
    user_prompt: str = "",
    registry: Any = None,
    client_ref: str | None = None,
    surface: str | None = None,
    surface_id: str | None = None,
    **kwargs: Any,
) -> bool:
    """Respawn a live pane onto a fresh gateway-owned dsh conversation.

    The pane runs the model it is handed. A staged rotation's seed carries the
    user's own message, so it enters as the successor's opening turn.
    """
    context_window = kwargs.pop("context_window", None)
    rotation_threshold = kwargs.pop("rotation_threshold", None)
    if not pty_session_alive(session_id):
        return False
    if not model:
        log.warning("Refusing to rotate session %s: no model to carry over", session_id)
        return False
    overrides = _pane_env(model, registry, client_ref, surface, surface_id,
                          session_id, context_window, rotation_threshold)
    context_file = _context_file(user_prompt or system_prompt)
    cmd = terminal_argv(new_conversation_id, context_file,
                        context_as_turn=bool(user_prompt) and context_file is not None)
    args = ["respawn-pane", "-k", "-t", tmux_session_name(session_id), "-c", _spawn_cwd()]
    for key, value in overrides.items():
        args.extend(["-e", f"{key}={value}"])
    args.append("--")
    args.extend(cmd)
    result = _tmux(*args, env=dict(os.environ, **overrides))
    if result.returncode != 0:
        if context_file is not None:
            context_file.unlink(missing_ok=True)
        raise RuntimeError(f"tmux refused to respawn the pane for session {session_id}: "
                           f"{(result.stderr or result.stdout).strip()}")
    log.info("Rotated dsh terminal %s onto %s", session_id, new_conversation_id)
    return True
