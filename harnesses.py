"""Which harnesses this mind can actually run a conversation on, and why not.

One mind server runs every adapter in ``mind_templates/``, and a conversation
names the harness it runs on. A harness is offered only when three things
are true on this machine: its CLI is installed, the mind's own hooks are
registered with it — memory capture, the rotation check and fire, the surface
label — and its login works. A conversation moved onto a harness missing any
of them would run, and would quietly stop remembering, stop rotating, or fail
its first model call; so each one missing is reported with the reason rather
than offered as a button.

Each check is a small function of the harness name, returning the reason it
fails or None. They read the filesystem and the environment at call time,
because the console asks while the operator is fixing exactly these things.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tomllib
from pathlib import Path
from typing import Callable

#: Every harness a conversation may name, by its bare name.
NAMES = ("claude", "codex", "dsh")

#: The hooks a conversation cannot do without, by the event they fire on. Named
#: by script stem, because each mind keeps its own copy under its own path.
REQUIRED_HOOKS: dict[str, tuple[str, ...]] = {
    "Stop": ("auto_remember", "rotation_check"),
    "UserPromptSubmit": ("surface_inject", "rotation_fire"),
}

Check = Callable[[str], "str | None"]


def normalise(name: str | None) -> str:
    """A harness's bare name: ``claude_cli`` and ``claude`` are both ``claude``.

    runtime.yaml names harnesses by their template basename and the wire
    names them bare; anything else is not a harness and comes back empty.
    """
    bare = str(name or "").strip().lower()
    if bare.endswith("_cli"):
        bare = bare[: -len("_cli")]
    return bare if bare in NAMES else ""


def template_name(name: str) -> str:
    """The template basename runtime.yaml stores: ``codex`` -> ``codex_cli``."""
    bare = normalise(name)
    if not bare:
        raise ValueError(f"Unknown harness: {name!r}")
    return f"{bare}_cli"


def cli_binary(name: str) -> str:
    """The executable that runs this harness."""
    if name == "dsh":
        import transcript

        return transcript.dsh_launcher()
    return name


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def _codex_home() -> Path | None:
    """This mind's own CODEX_HOME, resolved as the codex adapter resolves it."""
    import runtime_config
    import transcript

    return transcript.codex_home(os.environ.get("MIND_NAME", ""), runtime_config.PROJECT_DIR)


def _dsh_home() -> Path:
    """DSH_HOME, resolved exactly as the dsh adapter resolves it."""
    import runtime_config
    import transcript

    mind = os.environ.get("MIND_NAME", "")
    try:
        runtime = runtime_config.load_runtime(mind)
    except ValueError:
        runtime = {}
    return transcript.dsh_home(mind, runtime_config.PROJECT_DIR, runtime)


def declared_home(name: str) -> Path | None:
    """The home this mind declares for codex or dsh, or None when it declares none.

    One rule for every caller — the adapters, this listing and the skill
    render — so a home the adapter runs in is never one the render skips.
    """
    if name == "codex":
        return _codex_home()
    if name == "dsh":
        return None if home_declared("dsh") else _dsh_home()
    raise ValueError(f"No declared home for harness {name!r}")


def _dsh_hooks_file() -> Path:
    explicit = os.environ.get("DSH_HOOKS_CONFIG")
    return Path(explicit) if explicit else _dsh_home() / "hooks.json"


def cli_present(name: str) -> str | None:
    """The harness's CLI resolves on this mind's PATH, or names a real file."""
    binary = cli_binary(name)
    if os.sep in binary:
        if Path(binary).is_file():
            return None
        return f"{binary} does not exist"
    if shutil.which(binary):
        return None
    return f"the {binary} CLI is not installed"


def _registered_commands(name: str) -> dict[str, list[str]]:
    """Every hook command this harness will run, by event.

    Claude and dsh read Claude Code's ``hooks`` block from a JSON file; codex
    reads ``[[hooks.<Event>]]`` tables from its config.toml.
    """
    if name == "claude":
        path: Path | None = _claude_home() / "settings.json"
    elif name == "codex":
        home = _codex_home()
        path = home / "config.toml" if home else None
    else:
        path = _dsh_hooks_file()
    if path is None or not path.is_file():
        return {}
    try:
        raw = path.read_text()
        document = tomllib.loads(raw) if path.suffix == ".toml" else json.loads(raw)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return {}
    hooks = document.get("hooks") if isinstance(document, dict) else None
    out: dict[str, list[str]] = {}
    for event, groups in (hooks or {}).items() if isinstance(hooks, dict) else []:
        for group in groups if isinstance(groups, list) else []:
            for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
                command = hook.get("command") if isinstance(hook, dict) else None
                if isinstance(command, str):
                    out.setdefault(event, []).append(command)
    return out


def _script_exists(command: str) -> bool:
    """Whether the script a hook command runs is on disk.

    A registration naming a file that was never copied is a hook that fails
    on every turn, which is the same as having none.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    paths = [w for w in words if os.sep in w]
    return all(Path(os.path.expanduser(p)).exists() for p in paths) if paths else True


def home_declared(name: str) -> str | None:
    """The harness has a home of this mind's own to run in.

    codex's and dsh's are declared — the environment, runtime.yaml's
    ``runtime_config_dir`` for dsh, or the mind's own ``minds/<name>/.codex``
    or ``.dsh`` already there — and never the host user's: falling back to
    ~/.codex would run the mind on someone else's login, hooks and history.
    claude keeps its config home as the service unit sets it.
    """
    if name == "codex" and _codex_home() is None:
        return "no codex home declared for this mind"
    if name == "dsh":
        import runtime_config
        import transcript

        mind = os.environ.get("MIND_NAME", "")
        try:
            runtime = runtime_config.load_runtime(mind)
        except ValueError:
            runtime = {}
        if not transcript.dsh_home_declared(mind, runtime_config.PROJECT_DIR, runtime):
            return "no dsh home declared for this mind"
    return None


def hooks_present(name: str) -> str | None:
    """The mind's memory, rotation and surface hooks are registered and exist."""
    commands = _registered_commands(name)
    missing = []
    for event, stems in REQUIRED_HOOKS.items():
        registered = commands.get(event, [])
        for stem in stems:
            if not any(stem in command and _script_exists(command) for command in registered):
                missing.append(stem)
    if missing:
        return "missing hooks: " + ", ".join(missing)
    return None


def _provider_env() -> dict[str, str]:
    """The environment a spawn runs under: config.yaml's provider, then ours."""
    merged: dict[str, str] = {}
    try:
        import runtime_config
        from config import config as _config

        mind = os.environ.get("MIND_NAME", "")
        runtime = runtime_config.load_runtime(mind)
        declared = _config.providers.get(str(runtime.get("provider") or "")) or {}
        overrides = declared.get("env", {}) if isinstance(declared, dict) else {}
        merged.update({str(k): str(v) for k, v in overrides.items()})
    except Exception:
        pass
    merged.update({k: v for k, v in os.environ.items() if v})
    return merged


def login_works(name: str) -> str | None:
    """The harness has a credential it can make a model call with.

    claude and codex each keep a login of their own, and either can be routed
    through the inference proxy with a key instead. dsh has no login: it only
    ever talks to the proxy, so a proxy endpoint and key are the whole of it.
    """
    env = _provider_env()
    if name == "claude":
        if (_claude_home() / ".credentials.json").is_file():
            return None
        if env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY"):
            return None
        return "claude is not logged in and no proxy key is configured"
    if name == "codex":
        home = _codex_home()
        if (home is not None and (home / "auth.json").is_file()) or env.get("OPENAI_API_KEY"):
            return None
        return "codex is not logged in and no proxy key is configured"
    url = any(env.get(k) for k in ("DSH_PROXY_BASE_URL", "OLLAMA_BASE_URL", "OPENAI_BASE_URL",
                                    "ANTHROPIC_BASE_URL"))
    key = any(env.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DSH_API_KEY"))
    if url and key:
        return None
    return "dsh needs an inference proxy endpoint and key"


CHECKS: tuple[Check, ...] = (cli_present, home_declared, hooks_present, login_works)

#: What a spawn checks before it answers: enough to know the process can
#: start, cheap enough to run on every spawn. Hooks are the gateway's
#: question at switch time, not a reason a running conversation cannot spawn.
PREFLIGHT: tuple[Check, ...] = (cli_present, home_declared, login_works)


def availability(name: str, checks: tuple[Check, ...] = CHECKS) -> dict:
    """One harness's row: offered, or not and why — the first reason found."""
    for check in checks:
        reason = check(name)
        if reason:
            return {"name": name, "available": False, "reason": reason}
    return {"name": name, "available": True, "reason": ""}


def report(default: str, checks: tuple[Check, ...] | None = None) -> dict:
    """Every harness, offered or not, and this mind's default for new ones."""
    return {
        "harnesses": [availability(name, checks or CHECKS) for name in NAMES],
        "default": normalise(default),
    }
