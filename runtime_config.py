"""The mind's `runtime.yaml` — read at every boot, writable at runtime.

`minds/<name>/runtime.yaml` is the durable truth about what a mind is. The
broker's `minds` row is a cache of it: the mind re-registers from this file
on every start, so a rebuilt broker database, a redeploy onto a fresh
volume, or a hand-edit of the file all converge on the file's values rather
than on whatever was true at install time.

Editing goes the other way through `mind_server`'s `PATCH /runtime`, which
lands here — the console writes the file first, then refreshes the broker
row, so the two can't diverge across a restart.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

import mind_key
import runtime_settings

PROJECT_DIR = Path(__file__).resolve().parent

log = logging.getLogger("hive-edge.runtime")

# The file this mind used to make for itself as a second secret. Never read,
# never written, never made; one found beside runtime.yaml is deleted when the
# mind runs on its one key (`retire_session_token_file`).
LEGACY_SESSION_TOKEN_FILENAME = "session_token"

# Same shape the console validates against: an alias (`opus`), an Ollama tag
# (`qwen3:30b-a3b-instruct-2507-q4_K_M`), or a vendor id (`gpt-5.4`).
_MODEL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")
_MIND_NAME_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")

#: The speech engines that exist. Chatterbox clones a reference recording;
#: Kokoro speaks one of its own catalogued voices. Which one a mind uses is a
#: property of the mind, so it lives here rather than in the environment of
#: whichever caller is holding a voice-server URL.
VOICE_ENGINES: tuple[str, ...] = ("chatterbox", "kokoro")

#: What a mind falls back to when its file names no engine. Chatterbox,
#: because that is what the voice server itself has always defaulted to — so
#: deploying this field changes no mind's voice.
DEFAULT_VOICE_ENGINE = "chatterbox"

# A voice is a Kokoro voice name under Kokoro and a clip filename under
# Chatterbox, so the pattern has to admit both. A leading underscore is
# allowed because real clips have one; a separator is not, because this value
# arrives over HTTP and is then resolved against a directory.
_VOICE_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")

# What `GET /runtime` is willing to say about a mind. runtime.yaml holds no
# secrets today, but it is reachable over the LAN and an allowlist keeps a
# future field from leaking by default.
PUBLIC_FIELDS = (
    "name",
    "mind_id",
    "description",
    "profile",
    "role",
    "deployment",
    "harness",
    "provider",
    "default_model",
    "mind_server_port",
    "gateway_url",
    "surfaces",
    "soul_file",
    "voice",
    "voice_engine",
)


def runtime_path(mind_name: str) -> Path:
    """Path to a mind's runtime.yaml. Raises on a name that isn't one."""
    if not _MIND_NAME_RE.fullmatch(mind_name or ""):
        raise ValueError("Invalid mind name")
    return PROJECT_DIR / "minds" / mind_name / "runtime.yaml"


def load_runtime(mind_name: str) -> dict[str, Any]:
    """This mind's runtime.yaml as a dict. Raises if absent or malformed."""
    path = runtime_path(mind_name)
    try:
        loaded = yaml.safe_load(path.read_text()) or {}
    except OSError as exc:
        raise ValueError(f"No runtime configuration at {path}") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"Runtime configuration is invalid: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("Runtime configuration must be a mapping")
    return loaded


def public_runtime(mind_name: str) -> dict[str, Any]:
    """The allowlisted view of runtime.yaml served to the console."""
    loaded = load_runtime(mind_name)
    return {k: loaded[k] for k in PUBLIC_FIELDS if k in loaded}


#: Fields the console may write, and the pattern each value must match. A
#: provider is a name in the proxy's providers table; a model is a deployment
#: name from that provider's listing.
WRITABLE_FIELDS = {
    "default_model": _MODEL_NAME_RE,
    # The harness new conversations start on, by template basename. A running
    # conversation keeps its own; this is the default for the next one.
    "harness": re.compile(r"(claude|codex|dsh)_cli"),
    "provider": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"),
    "voice": _VOICE_NAME_RE,
    # Checked against the enumeration as well as the pattern: a misspelled
    # engine names a voice server nothing is listening on, and the mind would
    # go silent rather than refuse the save.
    "voice_engine": re.compile(r"[a-z]{1,32}"),
    # Not a setting anybody types: the window belongs to the model, and this
    # is the cached copy of the default model's, written beside it.
    "model_context_window": re.compile(r"[0-9]{1,9}"),
}

#: Fields a mind may not have a line for yet. A missing `default_model` means
#: a malformed file and is refused; a missing `context_window` only means this
#: mind was installed before the window was cached, and refusing that would
#: make it unsettable on every mind already running.
CREATABLE_FIELDS: tuple[str, ...] = (
    "model_context_window",
    "voice",
    "voice_engine",
)

#: Written above a field created on a mind that had no line for it.
_FIELD_COMMENTS: dict[str, tuple[str, ...]] = {
    "voice": (
        "# Which voice this mind is spoken in: a Kokoro voice name under the",
        "# kokoro engine, or the filename of a reference clip in this mind's"
        " own",
        "# directory under chatterbox. The voice server reads it from the"
        " broker",
        "# row, which this file is the truth for.",
    ),
    "voice_engine": (
        "# Which speech engine speaks this mind: chatterbox (clones the"
        " reference",
        "# clip named above) or kokoro (one of its own catalogued voices)."
        " Each",
        "# surface resolves the voice server from this rather than from its"
        " own",
        "# environment.",
    ),
    "model_context_window": (
        "# The chosen model's own context window, as the inference proxy"
        " reports it.",
        "# Written when the model is written; a copy for display, never"
        " typed here.",
    ),
}


#: The subset a `PATCH /runtime` body may name. `model_context_window` is
#: writable by the route — it writes it beside the model it belongs to — but
#: never by its caller: a window taken off a request is a number nobody
#: measured.
CONSOLE_FIELDS: tuple[str, ...] = (
    "default_model",
    "harness",
    "provider",
    "voice",
    "voice_engine",
)


def update_runtime_fields(mind_name: str, fields: dict[str, str]) -> dict[str, Any]:
    """Rewrite the given fields in place, atomically, preserving the rest.

    Line-level substitution rather than a YAML round-trip: dumping the parsed
    document back would strip the comments that explain each field to whoever
    opens the file next. Every field lands in one write, so a mind is never
    left holding a provider that does not host the model beside it.
    """
    if not fields:
        raise ValueError("Nothing to write")
    unknown = sorted(set(fields) - set(WRITABLE_FIELDS))
    if unknown:
        raise ValueError(f"Not a writable field: {', '.join(unknown)}")
    for field, value in fields.items():
        if not WRITABLE_FIELDS[field].fullmatch(value or ""):
            raise ValueError(f"{field} contains unsupported characters")
    engine = fields.get("voice_engine")
    if engine is not None and engine not in VOICE_ENGINES:
        raise ValueError(
            f"{engine} is not a speech engine: " + ", ".join(VOICE_ENGINES)
        )

    return _substitute_lines(mind_name, fields, CREATABLE_FIELDS, _FIELD_COMMENTS)


def _substitute_lines(
    mind_name: str,
    rendered: dict[str, str],
    creatable: tuple[str, ...],
    comments: dict[str, tuple[str, ...]],
) -> dict[str, Any]:
    """Replace each field's line with the already-rendered scalar, atomically.

    Every caller renders its own values: this knows how to put one line where
    another was, and nothing about what a value means.
    """
    path = runtime_path(mind_name)
    load_runtime(mind_name)  # reject a malformed file before touching it
    updated = path.read_text()
    for field, value in rendered.items():
        updated, count = re.subn(
            rf"^{field}\s*:.*$",
            f"{field}: {value}",
            updated,
            count=1,
            flags=re.MULTILINE,
        )
        if count != 1:
            if field not in creatable:
                raise ValueError(f"Runtime configuration has no {field} field")
            block = [""] + list(comments.get(field, ())) + [f"{field}: {value}"]
            if not updated.endswith("\n"):
                block.insert(0, "")
            updated = updated + "\n".join(block) + "\n"

    # Parsed before it lands, not after. A value this writer rendered into
    # something YAML cannot read would otherwise be reported as a refused
    # write by a route that had already replaced the file — leaving a mind
    # whose every boot and config read fails on a file nobody edited.
    try:
        reparsed = yaml.safe_load(updated)
    except yaml.YAMLError as exc:
        raise ValueError(f"That would make runtime.yaml unreadable: {exc}") from None
    if not isinstance(reparsed, dict):
        raise ValueError("That would make runtime.yaml unreadable")
    # Substitution is one line, and the document it produces is not always the
    # document intended: a folded value keeps its continuation lines, and a
    # file carrying a key twice has its first replaced and its last read. Both
    # parse cleanly, so what the reparsed document says is compared against
    # what was asked for.
    for field, value in rendered.items():
        if not _scalars_agree(reparsed.get(field), value):
            raise ValueError(
                f"{field} could not be rewritten in place: this file states it"
                " in a form one-line substitution cannot replace."
            )

    fd, temporary = tempfile.mkstemp(prefix="runtime-", suffix=".yaml", dir=path.parent)
    try:
        # The original's mode, not the temporary file's 0600.
        try:
            os.chmod(temporary, path.stat().st_mode & 0o7777)
        except OSError:
            pass
        with os.fdopen(fd, "w") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return load_runtime(mind_name)



def _scalars_agree(parsed: Any, rendered: str) -> bool:
    """Whether a reparsed value is the scalar that was rendered for it.

    Compared as YAML rather than as text: the renderer writes `true`, `3600`
    and `"a: b"`, and the parser hands back a bool, an int and a str.
    """
    try:
        intended = yaml.safe_load(rendered)
    except yaml.YAMLError:
        return False
    return parsed == intended


def update_settings(mind_name: str, values: dict[str, Any]) -> dict[str, Any]:
    """Write the settings panel's values into this mind's file.

    Every value is rendered and range-checked before anything is written, so
    one bad field refuses the whole save rather than landing half of it. A
    setting the file has no line for is created with its comment above it —
    the alternative is a control the operator can see and cannot use on any
    mind scaffolded before that setting existed.
    """
    if not values:
        raise ValueError("Nothing to write")
    loaded = load_runtime(mind_name)
    allowed = {
        setting.key
        for setting in runtime_settings.settings_for_harness(
            str(loaded.get("harness") or "")
        )
    }
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise ValueError(
            "This Mind's harness has no such setting: " + ", ".join(unknown)
        )
    rendered = {key: runtime_settings.render_value(key, values[key]) for key in values}
    comments = {
        setting.key: setting.comment
        for setting in runtime_settings.SETTINGS
        if setting.comment
    }
    return _substitute_lines(mind_name, rendered, tuple(allowed), comments)


def registration_payload(mind_name: str) -> dict[str, str]:
    """The broker registration this mind's runtime.yaml describes."""
    loaded = load_runtime(mind_name)
    missing = [
        field
        for field in ("mind_id", "gateway_url", "default_model", "harness")
        if not str(loaded.get(field) or "").strip()
    ]
    if missing:
        raise ValueError(f"runtime.yaml is missing: {', '.join(missing)}")
    payload = {
        "mind_id": str(loaded["mind_id"]).strip(),
        "name": str(loaded.get("name") or mind_name).strip(),
        "gateway_url": str(loaded["gateway_url"]).strip(),
        "model": str(loaded["default_model"]).strip(),
        "harness": str(loaded["harness"]).strip(),
    }
    # The voice and its engine travel the same path as the model: the file is
    # the truth, the broker row is the cache every speaking surface reads.
    # Omitted when unset, so a mind that has picked neither leaves the
    # gateway's copy alone rather than clearing it on every boot.
    for field in ("voice", "voice_engine"):
        value = str(loaded.get(field) or "").strip()
        if value:
            payload[field] = value
    # The user this mind belongs to. Comms holds ownership, keyed by mind_id,
    # and refuses a mind it has never seen that names none; a known mind that
    # omits it keeps the stored owner. Omitted when unset rather than sent
    # empty, so a mind whose file predates the field registers as it did.
    owner = str(loaded.get("owner") or "").strip()
    if owner:
        payload["owner"] = owner
    # Nothing secret rides in it: the gateway works out what it shows this
    # mind from the key this registration is made with.
    return payload


def session_token(mind_name: str = "") -> str:
    """What the gateway must show this mind: made from the mind's one key.

    Worked out on every call from the key the mind holds now (`mind_key`
    re-reads its key file when it changed), so a replaced key is the key this
    is made from on the next request. "" when the mind holds no key: then every
    caller from outside is refused, never is the door open.
    """
    mind_key.refresh()
    held = mind_key.resolve("COMMS_BEARER_TOKEN")
    return mind_key.gateway_credential(held) if held else ""


def retire_session_token_file(mind_name: str) -> bool:
    """Delete the old second secret's file once this mind runs on its one key.

    True when a file went. One that cannot be removed is logged and left:
    nothing reads it.
    """
    mind_key.refresh()
    if not mind_key.resolve("COMMS_BEARER_TOKEN"):
        return False
    path = runtime_path(mind_name).parent / LEGACY_SESSION_TOKEN_FILENAME
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("The old session_token file %s could not be removed (%s); "
                    "nothing reads it", path, exc)
        return False
    log.info("Removed the old session_token file: this mind runs on its one key")
    return True


def tokens_match(presented: str, expected: str) -> bool:
    """Constant-time compare of two credentials, on bytes.

    `compare_digest` raises `TypeError` on a `str` holding anything outside
    ASCII, and the presented value is a raw client-supplied header — so on
    `str` a single stray byte is a 500 instead of a clean 401, and on the
    WebSocket handshake the gateway reads that 500 as "this mind has no
    terminal route" and sends the operator off to rebuild an image.
    """
    return secrets.compare_digest(
        presented.encode("utf-8", "surrogateescape"),
        expected.encode("utf-8", "surrogateescape"),
    )
