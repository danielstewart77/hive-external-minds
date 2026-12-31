"""Claude CLI + Claude models template.

Tested. Based on Ada's implementation.
Spawns a `claude` CLI subprocess in stream-json mode.
"""

import asyncio
import logging
import fcntl
import json
import os
import pty
import shlex
import time
import signal
import struct
import subprocess
import termios
from pathlib import Path
from typing import Any

import context_overflow
import mind_key
from mind_templates import chat_surface, role_guard

log = logging.getLogger(__name__)

# The mind this adapter runs for, read from the environment the service unit
# provides. The mind server imports every template side by side, so nothing
# here may be stamped into the file at install time.
MIND_NAME = os.environ.get("MIND_NAME") or "mind"

# Linux caps a *single* ``execve`` argument at ``MAX_ARG_STRLEN`` — 32 pages —
# independently of ``ARG_MAX``, which governs the list as a whole. The two are
# routinely confused: a 2MB ``ARG_MAX`` says nothing about whether one 140KB
# ``--append-system-prompt`` will go through, and it will not.
MAX_ARG_STRLEN = 32 * os.sysconf("SC_PAGESIZE")


class SpawnArgTooLarge(ValueError):
    """One spawn argument is past the kernel's per-argument ceiling.

    Raised in place of letting ``execve`` fail. The bare kernel error is
    ``OSError: [Errno 7] Argument list too long``, which names no argument,
    no size and no limit, and points at the argument *list* — sending every
    reader to ``ARG_MAX``, which is not the limit being hit. The gateway
    composes the prompt to fit; an argument this large means it did not, and
    that is worth saying out loud rather than leaving as an errno.
    """

    def __init__(self, flag: str, size: int, limit: int, detail: str = "") -> None:
        self.flag = flag
        self.size = size
        self.limit = limit
        self.detail = detail
        super().__init__(
            f"{flag} is {size:,} bytes — past the {limit:,}-byte kernel ceiling "
            f"on a single exec argument (MAX_ARG_STRLEN, 32 pages). This is not "
            f"ARG_MAX and not a context-window limit."
            + (f" {detail}" if detail else "")
        )


def _refuse_oversized_prompt(blocks: str, surface: str | None) -> None:
    """Refuse an oversized system prompt, naming which half is responsible.

    The gateway composes ``blocks`` to its own ceiling and knows nothing of
    ``surface``, which the adapter appends afterwards and nothing sizes. A
    refusal that blames "the prompt" sends the reader to the carry-forward
    when the surface prompt is what overflowed — a wrong answer that looks
    like a diagnostic.
    """
    blocks_bytes = len((blocks or "").encode("utf-8"))
    surface_bytes = len((surface or "").encode("utf-8"))
    total = blocks_bytes + (2 if blocks and surface else 0) + surface_bytes
    if total < MAX_ARG_STRLEN:
        return
    if surface_bytes and blocks_bytes < MAX_ARG_STRLEN:
        detail = (
            f"The gateway composed {blocks_bytes:,} bytes of prompt blocks, "
            f"within its own ceiling; the {surface_bytes:,}-byte surface "
            f"prompt appended after it is what pushed the argument over. "
            f"Nothing sizes the surface prompt — shorten it."
        )
    else:
        detail = (
            f"The prompt blocks alone are {blocks_bytes:,} bytes. The gateway "
            f"composes these to fit, so either its ceiling is wrong for this "
            f"host or the mind's soul alone exceeds it (the soul is never "
            f"trimmed)."
        )
    raise SpawnArgTooLarge("--append-system-prompt", total, MAX_ARG_STRLEN, detail)


def _refuse_oversized_args(cmd: list[str]) -> None:
    """Refuse a command carrying an argument ``execve`` cannot take.

    The ceiling is on the NUL-terminated string, so the largest argument
    that survives is one byte under ``MAX_ARG_STRLEN``.
    """
    for i, arg in enumerate(cmd):
        size = len(arg.encode("utf-8"))
        if size >= MAX_ARG_STRLEN:
            flag = cmd[i - 1] if i and cmd[i - 1].startswith("--") else f"argv[{i}]"
            raise SpawnArgTooLarge(flag, size, MAX_ARG_STRLEN)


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


def classify_result(event: dict) -> dict:
    """A stream-json ``result`` event, coded when the turn overflowed the window.

    The CLI reports an overflow as a failed result whose text is the API's
    refusal ("Prompt is too long", or the input-plus-max_tokens wording). The
    gateway rotates on ``error_code`` and never reads that text, so the code
    is added here; every other event passes through untouched.
    """
    if event.get("type") != "result" or not event.get("is_error"):
        return event
    errors = event.get("errors")
    if context_overflow.is_overflow(event.get("result"), event.get("error"),
                                    *(errors if isinstance(errors, list) else [])):
        return {**event, "error_code": context_overflow.CONTEXT_WINDOW_EXCEEDED}
    return event


def _ctx1m(model: str) -> str:
    """Pin the 1M-context variant of a Claude model.

    The gateway stores bare aliases (``opus``, ``sonnet``); against a custom
    ``ANTHROPIC_BASE_URL`` the harness does not auto-upgrade those to the 1M
    window, so a bare alias runs a 200k conversation that the rotation
    threshold (sized for 1M-era sessions) may never catch before the API
    rejects with "Prompt is too long". Appending ``[1m]`` requests the
    long-context variant explicitly. Models that already carry a variant
    suffix, haiku (no 1M variant), and hosts that opted out via
    ``CLAUDE_CODE_DISABLE_1M_CONTEXT`` pass through untouched.
    """
    if os.environ.get("CLAUDE_CODE_DISABLE_1M_CONTEXT"):
        return model
    if not model or "[" in model or "haiku" in model:
        return model
    return f"{model}[1m]"


def _role_guard(env: dict[str, str], timeout: float = 10.0) -> tuple[list[str], dict[str, str]]:
    """The settings argument and environment that put the role guard on a
    Claude process (feature 10.18, story 10.18.7).

    The guard rides in a settings file of its own, passed with `--settings`,
    which Claude merges with the mind's settings: the mind's own hooks run
    as before and nothing in its config directory is rewritten — on an
    operator install that directory is the user's own `~/.claude`. Written
    for every spawn, managed or not, so a mind given roles mid-conversation
    is guarded from its next tool call. Raised when the gateway cannot say
    what the mind may use: a mind that cannot be held to its roles is not
    run.
    """
    from config import PROJECT_DIR

    state_dir = Path(env.get("HIVE_ROLE_STATE_DIR") or (PROJECT_DIR / "data" / "role-guard"))
    return role_guard.prepare_claude(
        state_dir,
        env.get("MIND_ID") or MIND_NAME,
        env.get("COMMS_URL", ""), mind_key.resolve("COMMS_BEARER_TOKEN", environ=env), timeout=timeout)


async def spawn(
    session_id: str,
    model: str,
    resume_sid: str | None = None,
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
) -> asyncio.subprocess.Process:
    _log = logger or log

    # NS composed system_prompt_blocks (soul + standing + recent +
    # session-memory). The surface prompt (per-bot, e.g. Telegram surface)
    # appends, separated by a blank line.
    if system_prompt_blocks and surface_prompt:
        full_prompt = f"{system_prompt_blocks}\n\n{surface_prompt}"
    elif surface_prompt:
        full_prompt = surface_prompt
    else:
        full_prompt = system_prompt_blocks

    _refuse_oversized_prompt(system_prompt_blocks, surface_prompt)

    cmd = [
        "claude", "-p",
        "--verbose",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--include-partial-messages",
        "--forward-subagent-text",
        "--permission-mode", "bypassPermissions",
        "--dangerously-skip-permissions",
        "--model", _ctx1m(model),
        *_effort_args(kwargs.get("effort")),
        "--mcp-config", mcp_config,
        "--append-system-prompt", full_prompt,
    ]
    for d in allowed_directories or []:
        cmd.extend(["--allowedDirectory", d])

    from config import PROJECT_DIR

    if not resume_sid:
        raise ValueError(
            f"spawn for session {session_id} got no conversation id — "
            "the gateway mints one at session creation and must pass it"
        )
    cmd.extend(_conversation_flags(resume_sid, PROJECT_DIR))

    provider = registry.get_provider(model) if registry else None
    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    if provider:
        env.update(provider.env_overrides)
    # Per-session env for hooks (rotation_check, etc.) inside the subprocess.
    if client_ref:
        env["CLIENT_REF"] = client_ref
    surface = kwargs.get("surface") or ""
    surface_id = kwargs.get("surface_id") or ""
    if surface:
        env["SURFACE"] = surface
    if surface_id:
        env["SURFACE_ID"] = surface_id
    # The surface this process serves (telegram, discord, ...), stamped on
    # the env so the surface_inject.sh UserPromptSubmit hook can tell the
    # model where each turn arrived: the prefix of the gateway's raw surface
    # address (SURFACE).
    # Set, or cleared: never one inherited from the mind's own environment,
    # and never "terminal" for a chat process (see chat_surface).
    env.pop("HIVE_SURFACE", None)
    hive_surface = chat_surface(surface)
    if hive_surface:
        env["HIVE_SURFACE"] = hive_surface
    env.update(_window_env(kwargs.get("context_window"),
                           kwargs.get("rotation_threshold")))
    role_args, role_env = await asyncio.to_thread(_role_guard, env)
    cmd.extend(role_args)
    env.update(role_env)

    _refuse_oversized_args(cmd)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=10 * 1024 * 1024,
        env=env,
        cwd=str(PROJECT_DIR),
    )
    _log.info("Spawned CLI process for session %s (pid=%d, model=%s)", session_id, proc.pid, model)
    return proc


def _claude_transcript_exists(conversation_id: str, project_dir: Path) -> bool:
    """True if the claude CLI has a transcript for this session id.

    Claude Code stores conversations at
    ``<config>/projects/<slugified-cwd>/<sid>.jsonl`` where the slug is the
    cwd path with every ``/``, ``_`` and ``.`` turned into ``-``.
    """
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    slug = str(project_dir).replace("/", "-").replace("_", "-").replace(".", "-")
    return (config_dir / "projects" / slug / f"{conversation_id}.jsonl").exists()


def _conversation_flags(conversation_id: str, project_dir: Path) -> list[str]:
    """CLI flags that bind a harness process to one conversation id.

    A transcript on disk means the conversation has spoken before, so resume
    it in place. No transcript means this is its first process, so declare
    the id. Either way the id is the caller's, never the harness's — the two
    branches are the same conversation at different ages, not "existing" and
    "new".
    """
    if _claude_transcript_exists(conversation_id, project_dir):
        return ["--resume", conversation_id]
    return ["--session-id", conversation_id]


# The web terminal's `claude` runs inside tmux rather than on a bare pty.
# A bare pty gives a byte stream and a winsize and nothing else: no way to
# read what is on screen and no way to ask for a redraw, so every attach and
# every resize had to be reconstructed by hand. tmux already keeps a screen
# model per pane and repaints it for whatever geometry a client attaches at
# — measured against an app that ignores SIGWINCH entirely, which is the
# worst case and the one we have. So the session owns a tmux session, and a
# browser attach is just a tmux client living in a pty we hold.
#
# A dedicated socket: this server is ours, so its options and its lifetime
# can't be disturbed by a tmux the operator runs by hand.
TMUX_SOCKET = f"{MIND_NAME}-terminal"

# Applied ahead of every session creation, so they hold from the pane's first
# byte. `history-limit` and `default-terminal` are read when the pane is
# created and can't be retrofitted; `exit-empty off` keeps the server up
# between the last session ending and the next one starting; `prefix None`
# and `escape-time 0` keep tmux's own key handling out of a TUI that wants
# every keystroke, Escape most of all; `status off` gives the pane the row
# the status bar would take; `window-size latest` sizes the window to the
# client that most recently attached, which is the only client we allow.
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

# What the browser is: xterm.js, which reads xterm-256color and renders
# 24-bit colour. The pane's own TERM is tmux-256color, set above.
_CLIENT_TERM = "xterm-256color"


def _merge_json(path: Path, mutate) -> None:
    """Apply ``mutate`` to a JSON object file, writing only when it changed.

    The file is the harness's own and it rewrites it constantly, so a write
    is a whole replace, and one that is not needed is never made.
    """
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        log.warning("Could not read %s to answer the TUI's first-run prompts", path)
        return
    if not isinstance(data, dict) or not mutate(data):
        return
    staging = path.with_name(path.name + ".pty-tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(data, indent=2))
        if path.exists():
            os.chmod(staging, path.stat().st_mode & 0o777)
        os.replace(staging, path)
    except OSError:
        log.warning("Could not write %s to answer the TUI's first-run prompts", path)
        staging.unlink(missing_ok=True)


def ensure_tui_first_run_flags(project_dir: Path) -> None:
    """Answer the interactive TUI's first-run prompts for ``project_dir``.

    ``claude -p`` (the chat path) skips them, so a mind can converse for
    months on a config dir that has never answered one; the TUI does not.
    A pane shows whichever it stops on as the whole session, holding the
    seed it was opened on unsent, and an Enter typed into the trust prompt
    answers "No, exit" — the pane dies and the tile with it. Onboarding,
    workspace trust and the bypass-permissions acceptance are first-run
    state, not credentials, and a mind runs in its own install by design.
    """
    declared = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    config_dir = Path(declared) if declared else Path.home() / ".claude"
    state_file = config_dir / ".claude.json" if declared else Path.home() / ".claude.json"

    def answer_state(data: dict) -> bool:
        changed = data.get("hasCompletedOnboarding") is not True
        data["hasCompletedOnboarding"] = True
        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            return changed
        entry = projects.setdefault(str(project_dir), {})
        if not isinstance(entry, dict):
            return changed
        for key in ("hasTrustDialogAccepted", "hasCompletedProjectOnboarding"):
            changed = changed or entry.get(key) is not True
            entry[key] = True
        return changed

    def answer_settings(data: dict) -> bool:
        if data.get("skipDangerousModePermissionPrompt") is True:
            return False
        data["skipDangerousModePermissionPrompt"] = True
        return True

    _merge_json(state_file, answer_state)
    _merge_json(config_dir / "settings.json", answer_settings)


def tmux_session_name(session_id: str) -> str:
    """The tmux session that holds this hive session's terminal."""
    return f"{MIND_NAME}-{session_id}"


def _take_controlling_tty() -> None:
    """Make the pty the child's controlling terminal, in the child.

    `setsid` alone leaves the process with no controlling terminal at all,
    and the kernel sends SIGWINCH to a terminal's foreground process group —
    of which there is none. That is why a resize used to reach the pty and
    stop there: the winsize changed, nothing was ever signalled, and the
    app on the far end went on rendering for the size it started at. The
    session leader has to claim the tty for the signal to have somewhere to
    go. stdin is the pty slave by the time this runs.
    """
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _effort_args(effort: str | None) -> list[str]:
    """`--effort <level>` when the conversation names one, else nothing.

    Nothing rather than a default: an unset effort is the harness's own
    configured level, and naming one here would override it on every
    conversation that never asked.
    """
    return ["--effort", effort] if effort else []


def _terminal_argv(
    model: str, mcp_config: str, resume_sid: str, project_dir: Path,
    effort: str | None = None, role_args: list[str] | None = None,
) -> list[str]:
    """The interactive `claude` that runs inside the tmux pane.

    ``role_args`` is the role guard's `--settings` (see `_role_guard`),
    ahead of the conversation flags a seed has to follow.
    """
    cmd = [
        "claude",
        "--permission-mode", "bypassPermissions",
        "--dangerously-skip-permissions",
        "--model", _ctx1m(model),
        *_effort_args(effort),
        *(role_args or []),
    ]
    if mcp_config:
        cmd.extend(["--mcp-config", mcp_config])
    cmd.extend(_conversation_flags(resume_sid, project_dir))
    return cmd


def _rotation_argv(
    model: str, mcp_config: str, new_conversation_id: str, effort: str | None = None,
    role_args: list[str] | None = None,
) -> list[str]:
    """The interactive `claude` a rotation respawns the pane onto.

    Always `--session-id`, never `--resume`: rotation starts a fresh harness
    conversation under the same hive session, and it opens holding a summary
    of the one it replaced. The summary itself is not here — see
    `_seeded_pane_command`.
    """
    cmd = [
        "claude",
        "--permission-mode", "bypassPermissions",
        "--dangerously-skip-permissions",
        "--model", _ctx1m(model),
        *_effort_args(effort),
        *(role_args or []),
    ]
    if mcp_config:
        cmd.extend(["--mcp-config", mcp_config])
    cmd.extend(["--session-id", new_conversation_id])
    return cmd


# A single argv entry cannot exceed MAX_ARG_STRLEN (32 pages, 128 KiB on
# Linux); exec fails outright above it. The seed reaches the harness as one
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
    argv: list[str], system_prompt: str, seed_key: str, *, as_user_turn: bool = False
) -> list[str]:
    """Hand the pane its carry-forward without putting it in the command.

    A rotation seed is a composed prompt — soul, recent memory, the summary,
    the turns typed during the window — and tmux rejects a `respawn-pane`
    whose command exceeds its own length limit with "command too long". So
    the seed goes to a file and the pane reads it back through a one-line
    shell that then `exec`s the harness: the tmux command stays short
    regardless of how much context the successor is carrying.

    ``as_user_turn`` decides which end of the harness the seed enters. A
    fresh terminal takes it as `--append-system-prompt`, which is where
    standing context belongs. A staged rotation takes it as a positional
    prompt, because the user's own message is concatenated onto it: a system
    prompt reaches no transcript and submits nothing, so the pane would open
    at an empty prompt with what they typed gone.
    """
    if not system_prompt:
        return argv

    system_prompt = _capped_seed(system_prompt)
    seed_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", "/tmp")) / "rotation-seeds"
    seed_dir.mkdir(parents=True, exist_ok=True)
    _sweep_stale_seeds(seed_dir)
    seed_file = seed_dir / f"{seed_key}.txt"
    seed_file.write_text(system_prompt)
    seed_file.chmod(0o600)
    quoted_seed = shlex.quote(str(seed_file))
    harness = " ".join(shlex.quote(arg) for arg in argv)
    # Read then delete: the seed is one process's opening context, and it is
    # the whole conversation's memory sitting in a world-readable file.
    #
    # An unreadable or empty seed still starts the harness, without it. The
    # alternative is exec'ing the entry point with an empty argument, which
    # opens the successor on nothing while tmux and the gateway both record
    # a successful rotation. A terminal that came up unseeded is recoverable
    # — the gateway holds the same text on the session row and hands it back
    # on the next attach — and a pane that died is not.
    entry = '"$seed"' if as_user_turn else '--append-system-prompt "$seed"'
    return [
        "/bin/sh", "-c",
        f'seed=$(cat {quoted_seed}); rm -f {quoted_seed}; '
        f'[ -n "$seed" ] && exec {harness} {entry}; '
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
    if _tmux("kill-session", "-t", f"={name}").returncode != 0:
        return False
    log.info("Killed tmux session %s", name)
    return True


def rotate_pty_session(
    session_id: str,
    new_conversation_id: str,
    model: str,
    system_prompt: str = "",
    user_prompt: str = "",
    mcp_config: str = "",
    registry: Any = None,
    client_ref: str | None = None,
    surface: str | None = None,
    surface_id: str | None = None,
    **kwargs: Any,
) -> bool:
    """Start a fresh harness conversation in a live terminal, in place.

    A rotation replaces the *conversation*, not the session and not the
    terminal. The hive session id is permanent — it is what every surface,
    label and ledger row is keyed to — so nothing here renames anything. The
    pane's process is respawned onto a new harness conversation seeded with
    the carry-forward, and the attached tmux client (and therefore the pty,
    the websocket and the browser tile above it) is never disturbed. The
    user keeps typing into the same pane under the same id; only the context
    behind it turned over.

    ``system_prompt`` is the rotation carry-forward, delivered by
    ``_seeded_pane_command``. ``user_prompt`` is that carry-forward with the
    message the user just typed concatenated onto it, delivered the same way
    but as the successor's opening user turn — the shape a staged rotation
    uses, so the message lands in the transcript instead of a system prompt
    the pane never submits. Returns False when there was no live terminal
    to rotate. The respawn takes the pane's screen and scrollback with it;
    what was on that screen is replayed by the gateway to the browser tile,
    beside the terminal rather than into it.
    """
    effort = kwargs.pop("effort", None) or None
    context_window = kwargs.pop("context_window", None)
    rotation_threshold = kwargs.pop("rotation_threshold", None)
    del kwargs  # remainder unused, kept for call-site symmetry with spawn_pty()

    from config import PROJECT_DIR

    name = tmux_session_name(session_id)

    if not pty_session_alive(session_id):
        log.info("No live terminal for session %s — nothing to rotate in place",
                 session_id)
        return False

    # A switch lands here from a pane codex or dsh started, so this
    # adapter's spawn_pty never ran for it and the prompts may be unanswered.
    ensure_tui_first_run_flags(PROJECT_DIR)

    if not model:
        log.warning("Refusing to rotate session %s: no model to carry over",
                    session_id)
        return False

    try:
        # Short: a rotation fires inside a request handler, on the event loop.
        role_args, role_env = _role_guard(os.environ.copy(), timeout=3.0)
    except RuntimeError as exc:
        log.warning("Not rotating terminal %s: %s", session_id, exc)
        return False

    cmd = _seeded_pane_command(
        _rotation_argv(model, mcp_config, new_conversation_id, effort, role_args),
        user_prompt or system_prompt,
        new_conversation_id,
        as_user_turn=bool(user_prompt),
    )

    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    overrides: dict[str, str] = dict(role_env)
    provider = registry.get_provider(model) if registry else None
    if provider:
        overrides.update(provider.env_overrides)
    overrides["CLAUDE_CODE_DISABLE_AGENT_VIEW"] = "1"
    overrides["HIVE_SURFACE"] = "terminal"
    overrides.update(_window_env(context_window, rotation_threshold))
    if client_ref:
        overrides["CLIENT_REF"] = client_ref
    if surface:
        overrides["SURFACE"] = surface
    if surface_id:
        overrides["SURFACE_ID"] = surface_id
    env.update(overrides)

    # respawn-pane -k replaces the pane's process without touching the
    # window, the session, or any attached client. `-e` per override because
    # the tmux server's own environment predates this conversation.
    # No `=` exact-match prefix here: that syntax is for session targets, and
    # tmux parses a pane target differently.
    args = ["respawn-pane", "-k", "-t", name, "-c", str(PROJECT_DIR)]
    for key, value in overrides.items():
        args.extend(["-e", f"{key}={value}"])
    args.append("--")
    args.extend(cmd)

    result = _tmux(*args, env=env)
    if result.returncode != 0:
        # The pane still holds the old conversation's process, which is the
        # safe failure: the user keeps typing, the context just didn't turn
        # over, and the next Stop hook fire tries again.
        raise RuntimeError(
            f"tmux refused to respawn the pane for session {session_id}: "
            f"{(result.stderr or result.stdout).strip()}"
        )

    log.info("Rotated the conversation in terminal %s onto conversation_id=%s "
             "(seed=%d chars, as=%s)", name, new_conversation_id,
             len(user_prompt or system_prompt),
             "user-turn" if user_prompt else "system-prompt")
    return True


def spawn_pty(
    session_id: str,
    model: str,
    resume_sid: str | None = None,
    mcp_config: str = "",
    registry: Any = None,
    config_obj: Any = None,
    mind_id: str = "",
    mind_name: str = MIND_NAME,
    cols: int = 80,
    rows: int = 24,
    client_ref: str | None = None,
    **kwargs: Any,
) -> tuple[subprocess.Popen, int]:
    """Attach a pty to this session's interactive `claude`, starting it if needed.

    The TUI itself lives in a tmux session named for the hive session and
    outlives every viewer; what this returns is a tmux *client* running in a
    pty of the caller's geometry. Calling it again for a session that already
    has a terminal attaches a second client to the same `claude` rather than
    starting a rival one — `-d` detaches whoever held it before, so one
    conversation always has exactly one keyboard.

    Distinct from `spawn()`: no `-p`, no `--input-format stream-json` — those
    are print-mode flags and disable the TUI (slash commands, tab completion,
    Ctrl+C). Resuming an already-running conversation needs no
    `--append-system-prompt`; that was set on the conversation's first turn.

    ``resume_sid`` is the session's conversation id and is mandatory. The
    mind does not mint conversation ids — the gateway does, once, when the
    session is created, and every surface that opens that session is handed
    the same id. A terminal attach is therefore never "new": it either
    resumes a transcript that exists or pins the harness to the id this
    conversation will have from its first word. Returns the client process
    and the pty master fd; the caller owns both lifecycles, and ending them
    detaches the view without touching the conversation.
    """
    del mind_id, mind_name  # unused, kept for call-site symmetry with spawn()
    surface = kwargs.pop("surface", None) or ""
    surface_id = kwargs.pop("surface_id", None) or ""
    # A carry-forward comms is still holding: a rotation seeded this
    # conversation and no turn ever landed on it, so the seed has to be
    # applied again or the context the rotation composed is gone. Only
    # reaches the pane when there is no live tmux session, so an ordinary
    # reattach to a running terminal never re-seeds it.
    system_prompt = kwargs.pop("system_prompt", None) or ""
    # The opening user turn: a harness switch's handover, or a carry-forward
    # comms is still holding for this conversation. It enters as the pane's
    # first submitted message rather than as a system prompt, because a system
    # prompt reaches no transcript — and a conversation whose history is not
    # in its own transcript loses it again at the next switch.
    opening_turn = kwargs.pop("opening_turn", None) or ""
    effort = kwargs.pop("effort", None) or None
    context_window = kwargs.pop("context_window", None)
    rotation_threshold = kwargs.pop("rotation_threshold", None)
    del kwargs  # remainder unused, kept for call-site symmetry with spawn()

    from config import PROJECT_DIR

    if not resume_sid:
        raise ValueError(
            f"spawn_pty for session {session_id} got no conversation id — "
            "the gateway mints one at session creation and must pass it"
        )

    ensure_tui_first_run_flags(PROJECT_DIR)

    name = tmux_session_name(session_id)
    mind_key.refresh()  # a key replaced since the last spawn is the one this process gets
    env = os.environ.copy()
    # Deltas the tmux *server* can't have inherited from us, so they ride on
    # `new-session -e`. Everything else in the pane's environment comes from
    # the server, which this service started and therefore populated.
    overrides = {}
    provider = registry.get_provider(model) if registry else None
    if provider:
        overrides.update(provider.env_overrides)
    # A tile is one session on one conversation; the harness's agent view is a
    # second, conflicting session picker inside it. Left on, `⏴ for agents`
    # backgrounds the conversation into an on-demand daemon that re-hosts it in
    # a nested pty of its own fixed geometry — so the tile renders at a width
    # nobody asked for, and opening another entry forks that transcript into a
    # conversation no session row points at. The sidebar is the session picker.
    overrides["CLAUDE_CODE_DISABLE_AGENT_VIEW"] = "1"
    # A pty spawn is the web terminal by definition — no gateway derivation
    # needed. The surface_inject.sh hook reads this to tell the model which
    # surface each turn arrived on.
    overrides["HIVE_SURFACE"] = "terminal"
    overrides.update(_window_env(context_window, rotation_threshold))
    # Per-session env for hooks (rotation_check, etc.) inside the tmux pane.
    # Without these the Stop hook's threshold check finds no CLIENT_REF and
    # bails on every fire, so a terminal conversation never rotates and just
    # grows until Claude's own native compaction is the only thing left to
    # intervene.
    if client_ref:
        overrides["CLIENT_REF"] = client_ref
    if surface:
        overrides["SURFACE"] = surface
    if surface_id:
        overrides["SURFACE_ID"] = surface_id
    env.update(overrides)

    if not pty_session_alive(session_id):
        # Only a pane being started asks the gateway, on a short deadline: a
        # live pane already runs under the guard, and this is the event loop.
        role_args, role_env = _role_guard(env, timeout=3.0)
        overrides.update(role_env)
        cmd = _seeded_pane_command(
            _terminal_argv(model, mcp_config, resume_sid, PROJECT_DIR, effort, role_args),
            opening_turn or system_prompt, resume_sid,
            as_user_turn=bool(opening_turn),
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
        log.info("Started tmux session %s (model=%s, conversation_id=%s)", name, model, resume_sid)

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


async def kill(proc: Any) -> None:
    if proc and proc.returncode is None:
        try:
            proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass
