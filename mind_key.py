"""A mind's one key: the single value it presents to every hive service.

One value is the mind's inference key at the proxy, its gateway credential,
its memory-store credential and its tools credential. The hive services hold
it as that mind; nothing here invents, stores or sends it. `setup.sh` writes it
once to a file of its own (mode 0600, in a folder only this mind reads, named
by `MIND_KEY_FILE` in `.env`), never into `.env` itself.

The file is read again at each request and at each spawn (`refresh`: one `stat`,
the file read only when it changed), so a key replaced on the hive console and
placed in the file by whoever runs this machine is this mind's key on its next
request, with no restart. A file that is not there when the mind starts falls
back to `MIND_KEY` in the environment (an install made before key files). After
a good key has been read, a file that is unreadable, garbled (not the shape of
a key) or empty keeps the last good key and is logged once, never with the key.
A person places the file here by hand: the console cannot write another
machine's disk.

The rule every reader follows: `MIND_KEY` first, then the old per-service
variable, so an install made before the one key keeps working until the
operator runs the move-over step (docs/setup/one-key-move-over.md). The old
names go when the hive retires the old keys; no reader falls back to an admin
value through this module.

The same rule is written inline, in three lines, in the files that cannot
import this one: the staged hooks and the skill scripts run from copies under
a mind's own folder, and the shell scripts read it as
`${MIND_KEY:-${OLD_NAME:-}}`.

Standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import threading
from collections.abc import Mapping, MutableMapping

#: The variable `setup.sh` writes and every reader looks at first.
KEY = "MIND_KEY"

#: Names the file the key is read from.
KEY_FILE = "MIND_KEY_FILE"
#: The shape of a key (what the hive console accepts when one is pasted).
KEY_SHAPE = re.compile(r"[A-Za-z0-9._~+/=-]{8,4096}")

_log = logging.getLogger("mind-server.mind_key")
_STATE: dict = {}
_STATE_LOCK = threading.Lock()

#: The old names, by what they are for.
GATEWAY = ("COMMS_BEARER_TOKEN", "HIVEMIND_BROKER_TOKEN")
MEMORY = ("LUCENT_BEARER_TOKEN",)
TOOLS = ("HIVE_TOOLS_TOKEN",)
#: What the harness binaries read. The launcher sets each from the one key so
#: the binaries need no change; a codex mind additionally needs a proxy profile
#: in its CODEX_HOME config (docs/setup/one-key-move-over.md).
INFERENCE = ("MIND_PROXY_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "DSH_API_KEY")
GENERIC_NAMES = GATEWAY + MEMORY + TOOLS + INFERENCE
#: Each inference name is set only when the endpoint its harness reads is named
#: too; otherwise the harness would send the key to its vendor's own endpoint.
INFERENCE_ENDPOINTS = {
    "ANTHROPIC_AUTH_TOKEN": ("ANTHROPIC_BASE_URL",),
    "OPENAI_API_KEY": ("OPENAI_BASE_URL",),
    "DSH_API_KEY": ("DSH_PROXY_BASE_URL", "OLLAMA_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"),
    "MIND_PROXY_KEY": ("INFERENCE_PROXY_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"),
}


def _examine(path: str, state: dict) -> None:
    """Look at the file again only when it changed, and record what is in it.
    Never raises and never logs a key."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        state.update(stamp=None, problem="the key file is not there")
        return
    except OSError as exc:
        state.update(stamp=None, problem=f"the key file cannot be read ({exc.strerror or exc})")
        return
    stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
    if stamp == state.get("stamp"):
        return
    try:
        with open(path, encoding="utf-8") as stream:
            text = stream.read(8192)
    except (OSError, UnicodeDecodeError) as exc:
        state.update(stamp=None, problem=f"the key file cannot be read ({type(exc).__name__})")
        return
    value = text.strip()
    state["stamp"] = stamp
    if not value:
        state["problem"] = "the key file is empty"
    elif not KEY_SHAPE.fullmatch(value):
        state["problem"] = "the key file does not hold a key (wrong shape)"
    else:
        state.update(good=value, problem="")


#: The fixed label what the gateway shows a mind is made under. The same value
#: is in hive-mind's `core/mind_key.py`; a test holds the two together.
GATEWAY_CREDENTIAL_LABEL = b"hive-mind: what the gateway shows this mind, v1"


def gateway_credential(mind_key_value: str) -> str:
    """What the gateway shows this mind on every call, made from its one key.

    HMAC-SHA256 of a fixed label under the key, as hex: one way, different for
    every key, and not the fingerprint the services keep to recognise the key.
    The gateway works out the same value when it sees the key; nothing is
    stored on this machine.
    """
    return hmac.new(str(mind_key_value).strip().encode("utf-8"),
                    GATEWAY_CREDENTIAL_LABEL, hashlib.sha256).hexdigest()


def refresh(environ: MutableMapping[str, str] | None = None) -> str:
    """Bring this mind's key up to date from its key file, and return it.

    With no `MIND_KEY_FILE` nothing changes. With one, a good key in the file
    is set as `MIND_KEY` and re-applied to every old name when it differs from
    what the environment holds, so the next request or spawn presents it.
    """
    target = os.environ if environ is None else environ
    path = str(target.get(KEY_FILE) or "").strip()
    if not path:
        return key(target)
    with _STATE_LOCK:
        state = _STATE.setdefault(path, {})
        _examine(path, state)
        problem, good = state.get("problem", ""), state.get("good", "")
        if problem and state.get("logged") != problem:
            state["logged"] = problem
            if good:
                _log.error("%s: keeping the last good key", problem)
            elif key(target):
                _log.warning("%s: using MIND_KEY from the environment", problem)
            else:
                _log.error("%s and MIND_KEY is not set: this mind has no key", problem)
        elif not problem:
            state["logged"] = ""
    if good and key(target) != good:
        target[KEY] = good
        apply_environment(target)
    return key(target)


def key(environ: Mapping[str, str] | None = None) -> str:
    """This mind's one key, or "" when it was started without one."""
    source = os.environ if environ is None else environ
    return str(source.get(KEY) or "").strip()


def resolve(*legacy: str, environ: Mapping[str, str] | None = None) -> str:
    """The one key if present, otherwise the first old variable that is set."""
    source = os.environ if environ is None else environ
    one = key(source)
    if one:
        return one
    for name in legacy:
        value = str(source.get(name) or "").strip()
        if value:
            return value
    return ""


def apply_environment(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Set every old per-service name from the one key, when there is one.

    Returns the names it set. With no `MIND_KEY` nothing is touched. With one
    it wins over whatever an old `.env` line still carries: a mind has one key,
    never an old and a new both working.
    """
    target = os.environ if environ is None else environ
    one = key(target)
    if not one:
        return []
    # The inference names are set only where an inference endpoint is named.
    # Without one a harness would send the key to its vendor's own endpoint,
    # and `harnesses.login_works` would call a mind with no proxy profile
    # logged in.
    names = GATEWAY + MEMORY + TOOLS + tuple(
        name for name, endpoints in INFERENCE_ENDPOINTS.items()
        if any(str(target.get(v) or "").strip() for v in endpoints)
    )
    for name in names:
        target[name] = one
    return list(names)
