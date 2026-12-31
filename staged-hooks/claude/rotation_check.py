#!/usr/bin/env python3
"""Self-contained Stop hook — rotate the session when transcript crosses
the token threshold.

No imports from skippy's core/. Talks to NS over HTTP:
  - POST /sessions/{conversation_id}/rotation-memory   (write carry-forward)
  - POST /command  (with {"content":"/clear", ...})  (trigger rotation)

Three Ollama structured calls produce the summary/project/state body
that gets shipped to NS. Forks a detached child so the hook returns
instantly.

Env vars expected (mind_server passes them through to the claude
subprocess; .env covers the rest):
  MIND_ID, MIND_NAME, CLIENT_REF
  COMMS_URL, COMMS_BEARER_TOKEN
  INFERENCE_PROXY_URL (or the harness's own proxy variable): the summariser
  is asked through the inference proxy with this mind's key, never at a model
  server's own address
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SKIPPY_ROOT = Path(
    os.environ.get("SKIPPY_PROJECT_ROOT", "~/Storage/hive-edge-mind-skippy")
).expanduser()
LOG_DIR = SKIPPY_ROOT / "data" / "auto-remember"
LOG_FILE = LOG_DIR / "rotation.log"


def _now_iso() -> str:
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(f"[{_now_iso()}] {msg}\n")
    except Exception:
        pass


_KEY_FILE_TOLD = False


def _tell_key_file(problem: str) -> None:
    """A key file that cannot be used is left as a note the mind's next message shows
    (once per run), as well as logged, whether or not another key then works."""
    global _KEY_FILE_TOLD
    if _KEY_FILE_TOLD:
        return
    _KEY_FILE_TOLD = True
    if os.environ.get("MIND_KEY", "").strip():
        why = f"{problem}; the key from this mind's environment was used instead"
    else:
        why = f"{problem}, and this mind has no key of its own in its environment, so an older service key was used if it has one, and nothing could be fetched or saved if it has none"
    _note_failed_save("the file that holds this mind's key", why)


def _mind_key() -> str:
    """This mind's one key: the file ``MIND_KEY_FILE`` names when it holds a key,
    else ``MIND_KEY`` from the environment, else nothing.

    The file is read at each run, so a key replaced on the machine is the mind's
    key at its next hook with no restart (the rule of ``mind_key.refresh``). A
    file that cannot be read or does not hold a key is named in the log, never
    the key, and the environment's key is used. The key is never logged.
    """
    path = os.environ.get("MIND_KEY_FILE", "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as stream:
                value = stream.readline().strip()
        except (OSError, UnicodeDecodeError) as exc:
            _log(f"the key file could not be read ({type(exc).__name__}); "
                 "using MIND_KEY from the environment")
            _tell_key_file("it could not be read")
        else:
            if re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,4096}", value):
                return value
            _log("the key file does not hold a key (wrong shape); "
                 "using MIND_KEY from the environment")
            _tell_key_file("it does not hold a key")
    return os.environ.get("MIND_KEY", "").strip()


def _load_env() -> None:
    """Fill in from the mind's ``.env`` what this process was not already given.

    The file does not win. A pane is handed its own environment at spawn —
    ``HIVE_SURFACE``, ``CLIENT_REF``, ``SURFACE``, and the project root the
    marker files are keyed under — and those are specific to one conversation
    where the file is one per host. Overwriting them with the file's values
    points this run's state at whatever the file says, which is how a test
    harness ends up writing markers into the live rotation directory and how
    a second install's pane would read the first's.
    """
    env_path = SKIPPY_ROOT / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        # Strip trailing inline comments (` # ...` after the value), but only
        # when not inside quotes — `KEY="value with # inside"` stays intact.
        v = val.strip()
        if v and v[0] not in ('"', "'"):
            hash_idx = v.find("#")
            if hash_idx != -1:
                v = v[:hash_idx].rstrip()
        os.environ.setdefault(key.strip(), v.strip('"').strip("'"))


def _adopt_container_names() -> None:
    """Take the conversation's surface and reference under a container's names.

    An edge mind's adapter hands this process ``SURFACE`` and ``CLIENT_REF``;
    a hive-mind container's hands it ``HIVEMIND_SURFACE`` and
    ``HIVEMIND_CLIENT_REF``, the same two values. Until 2026-11-25 the
    container minds ran an older copy of this hook that read their own names
    and rotated by sending the gateway ``/clear``, which deletes the session
    row: a reviewer's conversation was deleted seven seconds after it
    answered, and the chief of staff watching it was told it did not exist.
    One hook for both, so no copy is left behind again. A name this process
    was handed outright is never overwritten.
    """
    for name in ("SURFACE", "CLIENT_REF"):
        theirs = os.environ.get(f"HIVEMIND_{name}")
        if theirs and not os.environ.get(name):
            os.environ[name] = theirs


# ---------------------------------------------------------------------------
# Config (read after _load_env)
# ---------------------------------------------------------------------------

def _threshold_tokens() -> int | None:
    """``HIVE_ROTATION_THRESHOLD_TOKENS``, or None when absent or not positive.

    The mind sets it on every harness process it starts, from the proxy's row
    for the model the process runs. Nothing stands in for it: a guessed
    threshold rotates a conversation at room it may not have, or long after
    it ran out.
    """
    try:
        tokens = int(os.environ.get("HIVE_ROTATION_THRESHOLD_TOKENS") or 0)
    except ValueError:
        return None
    return tokens if tokens > 0 else None


def _cfg() -> dict[str, Any]:
    return {
        "SUMMARY_MODEL": os.environ.get("OLLAMA_ROTATION_MODEL", "gpt-oss:20b-32k"),
        "COMMS_URL": os.environ.get("COMMS_URL", "http://127.0.0.1:8426"),
        "COMMS_BEARER": _mind_key() or os.environ.get("COMMS_BEARER_TOKEN", ""),
        "LUCENT_URL": os.environ.get("LUCENT_URL_SELF", "http://127.0.0.1:8425"),
        "LUCENT_BEARER": _mind_key() or os.environ.get("LUCENT_BEARER_TOKEN", ""),
        # The token count at which this conversation rotates: the model's own
        # percentage of its window, read off the inference proxy's row by the
        # mind and handed to this process. None when the mind had neither.
        "THRESHOLD_TOKENS": _threshold_tokens(),
        # Ceiling for a Claude model whose harness process is not actually
        # holding the 1M window (no [1m] pin, or a mid-session model switch
        # that dropped it). The real window there is 200k, and rotation
        # needs headroom to compose its carry-forward before the harness
        # starts refusing turns.
        "THRESHOLD_NO_1M": int(os.environ.get("ROTATION_TOKEN_THRESHOLD_NO_1M", "140000")),
        # The inference proxy, which alone knows each model's window. Asked
        # with this mind's own key, on the claude harness's listing.
        "PROXY_URL": os.environ.get("INFERENCE_PROXY_URL")
            or os.environ.get("ANTHROPIC_BASE_URL")
            or "http://127.0.0.1:8899",
        "PROXY_KEY": _mind_key()
            or os.environ.get("MIND_PROXY_KEY")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN", ""),
        "CHARS_PER_TOKEN": int(os.environ.get("CHARS_PER_TOKEN", "4")),
        "TRANSCRIPT_TAIL_CHARS": int(os.environ.get("ROTATION_TRANSCRIPT_TAIL", "60000")),
    }


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------

def _wait_for_quiescence(
    path: Path,
    check_interval: float = 1.0,
    stable_checks: int = 3,
    max_wait: float = 1800.0,
) -> None:
    """Block until the transcript file stops growing.

    Stop can fire while the transcript is still being written — empirically
    the carry-forward snapshot has captured assistant preambles without
    the post-tool continuation that should have been part of the same
    turn. Whether that's an early Stop, async flush, or a second Stop
    racing the first, the cure is the same: poll size+mtime until they
    sit unchanged for ``stable_checks`` consecutive intervals. Caps at
    ``max_wait`` so a runaway emission can't hang the hook forever.
    """
    import time
    try:
        st = path.stat()
        last = (st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return
    stable_seen = 0
    waited = 0.0
    while waited < max_wait:
        time.sleep(check_interval)
        waited += check_interval
        try:
            st = path.stat()
            cur = (st.st_size, st.st_mtime_ns)
        except FileNotFoundError:
            return
        if cur == last:
            stable_seen += 1
            if stable_seen >= stable_checks:
                return
        else:
            stable_seen = 0
            last = cur
    _log(f"quiescence wait timed out after {max_wait}s for {path}")


_USAGE_FIELDS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)

#: Transcript entries that put something into the model's context. Anything
#: else the harness writes — a system note, a file-history snapshot — is
#: bookkeeping the next request does not carry.
_CONTENT_TYPES = ("user", "assistant")

#: How a size was arrived at, as reported to the gateway.
KIND_USAGE = "usage"          # the provider's count from this turn's last call
KIND_ESTIMATED = "estimated"  # bytes / CHARS_PER_TOKEN, on top of any count
KIND_NONE = "none"            # nothing readable at all


def _measure(transcript_path: Path, chars_per_token: int) -> dict:
    """How big the conversation is, and how that is known.

    The size is the last model request's input — fresh, cache read and cache
    write — plus its output, which the harness records as ``message.usage``
    on the assistant entry that request produced. That count is only the
    conversation's size when it is the last thing in it: a count is valid
    when it came from this turn's final call and is above zero.

    Zeros are not counts. A synthetic entry (an API error the harness wrote
    as a reply) and a route that passed no usage through both carry all-zero
    usage, and reading that as an empty context is how a full conversation
    sails past its threshold. Older counts are not counts either: whatever
    was added after them — a user message, a tool result, a reply with no
    count — is in the context too. So the answer is the last valid count
    plus an estimate of everything added since, and is labelled estimated
    rather than measured. A compaction is a floor: everything from it
    forward is the whole window, and none of it was counted.

    ``counted`` says whether this turn's final assistant reply carried a
    positive count of its own. It is separate from the kind: a counted reply
    followed by a tool result or an injected user line is still an estimate,
    but the model did pass its usage through, and only a reply that did not
    is worth telling anyone about.

    Returns ``{"tokens", "kind", "counted"}``.
    """
    try:
        size = transcript_path.stat().st_size
    except OSError:
        return {"tokens": 0, "kind": KIND_NONE, "counted": False}
    if size == 0:
        return {"tokens": 0, "kind": KIND_NONE, "counted": False}

    def _scan(blob: str) -> dict | None:
        since = 0
        counted: bool | None = None  # set by the last assistant entry
        for line in reversed(blob.splitlines()):
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("isCompactSummary"):
                return {"tokens": (since + len(line)) // chars_per_token,
                        "kind": KIND_ESTIMATED, "counted": bool(counted)}
            if entry.get("type") not in _CONTENT_TYPES:
                continue
            message = entry.get("message") or {}
            usage = message.get("usage") if isinstance(message, dict) else None
            total = 0
            if isinstance(usage, dict):
                total = sum(int(usage.get(k) or 0) for k in _USAGE_FIELDS)
            if entry.get("type") == "assistant" and counted is None:
                counted = total > 0
            if entry.get("type") == "assistant" and total > 0:
                if since == 0:
                    return {"tokens": total, "kind": KIND_USAGE, "counted": True}
                return {"tokens": total + since // chars_per_token,
                        "kind": KIND_ESTIMATED, "counted": bool(counted)}
            since += len(line)
        return None

    # Tail first, then the whole file. A window this size holds many turns;
    # needing the full scan means the tail held no count at all.
    for window in (262144, size):
        try:
            with transcript_path.open("r", errors="replace") as fh:
                if window < size:
                    fh.seek(size - window)
                    fh.readline()  # discard the partial line at the seek point
                found = _scan(fh.read())
        except OSError:
            return {"tokens": 0, "kind": KIND_NONE, "counted": False}
        if found is not None:
            return found
        if window >= size:
            break
    return {"tokens": size // chars_per_token, "kind": KIND_ESTIMATED, "counted": False}


def _live_context_tokens(transcript_path: Path, chars_per_token: int) -> int:
    """The conversation's size in tokens; ``_measure`` without the label.

    The fire hook rechecks a staged rotation with this before swapping.
    """
    return _measure(transcript_path, chars_per_token)["tokens"]


def _has_images(transcript_path: Path) -> bool:
    """Whether the conversation holds an image anywhere in its history.

    The gateway hands a conversation over rather than resume it on a model
    that cannot read images, and only this side can see the transcript.
    Read in blocks so a multi-megabyte file costs a scan, not a parse.
    """
    needle = re.compile(rb'"type"\s*:\s*"image"')
    tail = b""
    try:
        with transcript_path.open("rb") as fh:
            while True:
                block = fh.read(1 << 20)
                if not block:
                    return False
                if needle.search(tail + block):
                    return True
                tail = block[-64:]
    except OSError:
        return False


def _detect_model(transcript_path: Path) -> str:
    """Last assistant-reported ``message.model`` in the transcript tail.

    Every assistant entry the harness writes carries this field (e.g.
    ``claude-sonnet-5``, ``claude-opus-5[1m]``) — cheap to read from the
    same tail window ``_live_context_tokens`` already scans, no separate
    API call needed. Empty string when nothing is found.
    """
    try:
        size = transcript_path.stat().st_size
    except OSError:
        return ""

    for window in (262144, size):
        try:
            with transcript_path.open("r", errors="replace") as fh:
                if window < size:
                    fh.seek(size - window)
                    fh.readline()
                blob = fh.read()
        except OSError:
            return ""
        for line in reversed(blob.splitlines()):
            try:
                model = (json.loads(line).get("message") or {}).get("model")
            except Exception:
                continue
            # The harness stamps its own error replies "<synthetic>"; the
            # model the conversation is on is the last one that answered.
            if model and model != "<synthetic>":
                return model
        if window >= size:
            break
    return ""


_SPAWN_MODEL_ARG: str | None = None


def _spawned_model_arg() -> str:
    """The ``--model`` value the harness process was actually spawned with.

    A Stop hook runs as a descendant of that process, so walking the ppid
    chain finds it. This matters because the ``[1m]`` window pin is part of
    the spawn argument, and nothing in the transcript records it: an
    in-session ``/model opus`` on a process spawned as ``sonnet[1m]``
    reports ``claude-opus-5`` on every later turn while quietly dropping
    the extended window back to 200k. Returns "" when the chain yields
    nothing (non-Linux, or a harness invoked without --model).

    Answered once and remembered, because ``main`` detaches this hook with
    ``setsid`` before any of the work below runs. An orphan's ppid is 1, the
    walk terminates immediately, and the answer is "" — for every Stop, on
    every conversation. That empty answer reads as "no [1m] pin in play", so
    the arm path capped a 1M Opus window at ``THRESHOLD_NO_1M`` while the
    fire hook — which runs inline, ppid chain intact — read the real
    ``claude-opus-5[1m]`` and used the 300k threshold. Rotations armed at
    140k and were dropped seconds later as "back under threshold": 119 armed,
    zero fired. So the probe runs before the fork and the child inherits it.
    """
    global _SPAWN_MODEL_ARG
    if _SPAWN_MODEL_ARG is None:
        _SPAWN_MODEL_ARG = _probe_spawned_model_arg()
    return _SPAWN_MODEL_ARG


def _probe_spawned_model_arg() -> str:
    pid = os.getpid()
    for _ in range(12):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            # comm can contain spaces and parens; ppid is the field after
            # the state letter that follows the closing paren.
            ppid = int(stat[stat.rindex(")") + 1:].split()[1])
        except (OSError, ValueError):
            return ""
        if ppid <= 1:
            return ""
        try:
            argv = Path(f"/proc/{ppid}/cmdline").read_bytes().decode(
                "utf-8", "replace"
            ).split("\0")
        except OSError:
            return ""
        for i, arg in enumerate(argv):
            if arg == "--model" and i + 1 < len(argv):
                return argv[i + 1]
            if arg.startswith("--model="):
                return arg.split("=", 1)[1]
        pid = ppid
    return ""


def _family(model: str) -> str:
    m = (model or "").lower()
    for name in ("opus", "fable", "sonnet", "haiku"):
        if name in m:
            return name
    return ""



def _proxy_window(cfg: dict, model: str) -> int | None:
    """The model's context window, as the inference proxy lists it.

    Asked every time and remembered nowhere: a lookup that fails is asked
    again on the next Stop rather than standing in for the window. Neither
    runtime.yaml's window nor the spawn's environment is read — both are the
    window of some other model the moment the conversation switches, and an
    in-pane ``/model`` reaches neither.
    """
    base = (cfg.get("PROXY_URL") or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    if not model or not base or not cfg.get("PROXY_KEY"):
        return None
    bare = model.split("[", 1)[0]
    req = urllib.request.Request(
        f"{base}/v1/models?harness=claude",
        headers={"Authorization": f"Bearer {cfg['PROXY_KEY']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            listed = json.loads(resp.read().decode()).get("data") or []
    except Exception as exc:
        _log(f"window lookup failed model={model}: {exc}")
        return None
    for row in listed if isinstance(listed, list) else []:
        if isinstance(row, dict) and row.get("id") in (model, bare):
            window = row.get("context_window")
            if isinstance(window, int) and window > 0:
                return window
    return None


def _window_and_threshold(cfg: dict, model: str, spawn_arg: str | None = None
                          ) -> tuple[int | None, int | None]:
    """The window of the model the turn ran on, and this conversation's threshold.

    The threshold is ``HIVE_ROTATION_THRESHOLD_TOKENS``, the model's own
    percentage of its window as the mind read it off the proxy's row. Absent,
    there is no threshold at all — a guessed one rotates a conversation at
    room it may not have, or long after it ran out.

    One cap on top, for Claude models only: the ``[1m]`` pin binds to the
    model the process was spawned against, and nothing in the transcript
    records it. A conversation that switched family mid-session is really
    holding 200k whatever the listing says, so a threshold sized from a
    million could never fire there — the session would jam at 100% instead.
    """
    window = _proxy_window(cfg, model)
    threshold = cfg.get("THRESHOLD_TOKENS")
    if not threshold:
        return window, None
    fam = _family(model)
    if fam:
        if spawn_arg is None:
            spawn_arg = _spawned_model_arg()
        extended = "[1m]" in spawn_arg and _family(spawn_arg) == fam
        if not extended:
            threshold = min(threshold, cfg["THRESHOLD_NO_1M"])
    return window, threshold


def _threshold_for_model(cfg: dict, model: str, spawn_arg: str | None = None) -> int:
    """The rotation threshold for the model in use; the fire hook's recheck.

    Zero when the model's window is unknown: the fire hook compares against
    it, and a recheck that cannot tell fires the rotation that was staged —
    the same answer it gives for a transcript it cannot read.
    """
    threshold = _window_and_threshold(cfg, model, spawn_arg)[1]
    return threshold if threshold is not None else 0


# ---------------------------------------------------------------------------
# Failed turns and missing counts
# ---------------------------------------------------------------------------

#: dsh's overflow classifier (packages/llm/llm/src/error.ts), plus the Claude
#: CLI's own sentence. Copied, not imported: a hook imports nothing of the
#: mind's.
_OVERFLOW_PATTERNS = (
    re.compile(
        r"(?:^|[^a-z0-9])context[\s_-](?:length|window)[\s_-]"
        r"(?:exceed(?:ed|s)?|overflow(?:ed)?|limit[\s_-]exceeded)(?:$|[^a-z0-9])", re.I),
    re.compile(r"\b(?:maximum|max)(?:\s+(?:allowed|supported))?\s+context\s+(?:length|window)\b",
               re.I),
    re.compile(
        r"\b(?:request|prompt|input|messages?)\s+(?:is\s+|are\s+)?too\s+(?:large|long)\s+for\s+"
        r"(?:(?:this|the)\s+)?(?:model(?:'s)?\s+)?context(?:\s+window)?\b", re.I),
    re.compile(r"\b(?:input|prompt|request)\s+(?:is\s+)?too\s+(?:long|large)\s+for\s+"
               r"(?:this|the)\s+model\b", re.I),
    re.compile(
        r"\b(?:input|prompt|request|messages?)\b.{0,40}"
        r"\b(?:exceed(?:s|ed)?|overflows?|is\s+larger\s+than)\b.{0,40}"
        r"\b(?:the\s+)?(?:model(?:'s)?\s+)?context(?:\s+(?:length|window))?\b", re.I),
    re.compile(r"^\W*prompt is too long\b", re.I | re.M),
)


def _turn_failed(event: dict) -> bool:
    """A StopFailure, or a Stop the mind ran on a turn that failed."""
    return (event.get("hook_event_name") == "StopFailure"
            or event.get("stop_reason") == "error")


def _failed_on_overflow(event: dict) -> bool:
    """The turn failed because the window was full.

    That turn is the gateway's: it rotates the conversation at once and
    re-sends the message. Rotating it here as well would race it.
    """
    if event.get("error_code") == "CONTEXT_WINDOW_EXCEEDED":
        return True
    if not _turn_failed(event):
        return False
    detail = "\n".join(str(event.get(k) or "") for k in
                       ("error", "error_details", "last_assistant_message"))
    return "CONTEXT_WINDOW_EXCEEDED" in detail or any(
        p.search(detail) for p in _OVERFLOW_PATTERNS)


NOTICES_FILE = LOG_DIR / "context-notices.json"


def _notify(message: str) -> bool:
    """Tell Daniel, through the mind's own notify tool. True if it went."""
    root = Path(os.environ.get("HIVE_PROJECT_DIR") or str(SKIPPY_ROOT))
    python = root / ".venv" / "bin" / "python"
    tool = root / "tools" / "stateless" / "notify" / "notify.py"
    mind = os.environ.get("MIND_NAME") or "skippy"
    try:
        done = subprocess.run(
            [str(python) if python.is_file() else sys.executable, str(tool), "send",
             "--message", f"[{mind}] {message}", "--channels", "telegram"],
            capture_output=True, timeout=30, check=False,
        )
    except Exception as exc:
        _log(f"notice failed: {exc}")
        return False
    return done.returncode == 0


def _notice_missing_count(*, conversation_id: str, model: str, measured: dict) -> None:
    """Tell Daniel once when a model's turns arrive with no token count.

    Rotation then runs on this hook's own estimate, which is a guess, and a
    route that silently stopped passing usage through is something only he
    can fix. Once per conversation per model: a second turn on the same
    model says nothing new. A real count re-arms it, so a route that breaks
    again is reported again. A failed turn is not reported — a request that
    failed was never going to be counted.

    Only a turn whose final reply carried no count is reported. A counted
    reply with a tool result or an injected line after it is sized as an
    estimate, silently: the model passed its usage through.
    """
    key = f"{conversation_id}|{model or '-'}"
    try:
        told = json.loads(NOTICES_FILE.read_text())
        if not isinstance(told, dict):
            told = {}
    except Exception:
        told = {}
    if measured.get("counted"):
        if key in told:
            told.pop(key)
            _write_notices(told)
        return
    if key in told:
        return
    if _notify(
        f"{model or 'The model'} gave no token count for conversation "
        f"{conversation_id[:8]}: rotation is running on an estimate of "
        f"{measured['tokens']} tokens ({measured['kind']})."
    ):
        told[key] = _now_iso()
        _write_notices(told)


def _write_notices(told: dict) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = NOTICES_FILE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(told))
        os.replace(tmp, NOTICES_FILE)
    except Exception as exc:
        _log(f"notice state write failed: {exc}")



#: How long a Stop waits for its turn's reply to reach the transcript.
REPLY_WAIT_SECONDS = 10.0


def _is_tool_result(entry: dict) -> bool:
    """A user entry carrying a tool's result rather than a typed message."""
    content = (entry.get("message") or {}).get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content)


def _wait_for_reply(transcript_path: Path, event: dict, interval: float = 0.1) -> None:
    """Wait, briefly, for the turn's own reply to reach the transcript.

    Stop can fire before the harness has flushed the turn's final assistant
    entry, and that entry carries the only count of the turn. Measured
    without it, the conversation reads as its whole transcript over four —
    an estimate — when the provider's count is moments away. So the tail is
    polled until the last user or assistant entry is an assistant reply that
    did not stop to call a tool, or until a message typed after this Stop
    shows the next turn has begun, which is as far as this turn's reply can
    be. A turn that failed may have no reply at all, so it is not waited on,
    and the wait is bounded either way.
    """
    if _turn_failed(event):
        return
    try:
        started = transcript_path.stat().st_size
    except OSError:
        return
    deadline = time.monotonic() + REPLY_WAIT_SECONDS
    while True:
        try:
            size = transcript_path.stat().st_size
            base = max(0, size - 262144)
            with transcript_path.open("rb") as fh:
                fh.seek(base)
                blob = fh.read()
        except OSError:
            return
        last, last_at = None, 0
        offset = base
        for raw in blob.split(b"\n"):
            at, offset = offset, offset + len(raw) + 1
            try:
                entry = json.loads(raw)
            except Exception:
                continue
            if isinstance(entry, dict) and entry.get("type") in _CONTENT_TYPES:
                last, last_at = entry, at
        if last is not None:
            message = last.get("message")
            if last.get("type") == "assistant" and not (
                isinstance(message, dict) and message.get("stop_reason") == "tool_use"
            ):
                return
            if last.get("type") == "user" and last_at >= started and not _is_tool_result(last):
                return
        if time.monotonic() >= deadline:
            return
        time.sleep(interval)


def _assess(cfg: dict, event: dict, transcript_path: Path) -> dict | None:
    """Everything one Stop knows about the conversation's size.

    None for a turn that failed on overflow, which is not this hook's to
    rotate. Otherwise the size and how it was arrived at, the model the turn
    ran on (from the transcript, not the spawn), that model's window and the
    threshold that follows from it, whether the history holds images, and
    whether the size is over the threshold.
    """
    if _failed_on_overflow(event):
        return None
    measured = _measure(transcript_path, cfg["CHARS_PER_TOKEN"])
    model = _detect_model(transcript_path)
    window, threshold = _window_and_threshold(cfg, model)
    return {
        **measured,
        "model": model,
        "window": window,
        "threshold": threshold,
        "has_images": _has_images(transcript_path),
        "failed": _turn_failed(event),
        "rotate": bool(event.get("force")) or (
            threshold is not None and measured["tokens"] >= threshold),
    }


# The dialogue a carry-forward may carry, in bytes. Sized so the rendered
# carry-forward — this, plus the structured head and the rotation epilogue —
# sits inside the gateway's prompt ceiling, which sits inside the kernel's
# per-exec-argument ceiling.
#
# A turn count does not bound this. Six turns of a paste-heavy session reached
# 129KB, and consecutive same-role entries are merged into one turn *before*
# the count is applied, so one "turn" here is not one message and has no
# natural size at all.
CARRY_FORWARD_TURNS_MAX_BYTES = 60_000

#: The whole rendered carry-forward's ceiling. The dialogue cap above bounds
#: one of five contributors — the summary, the projects with their goals and
#: phases, files_edited, decisions_made, open_questions and next_step are all
#: rendered beside it, and none of those is bounded anywhere else. A cap on
#: the dialogue alone is therefore not a cap on what gets written.
#:
#: Sized under the gateway's own prompt ceiling (PROMPT_MAX_BYTES, three
#: quarters of the kernel's 131,072-byte per-exec-argument limit) so that a
#: carry-forward this hook writes never arrives needing to be trimmed again
#: at compose time, where the cut is blunter.
CARRY_FORWARD_MAX_BYTES = 80_000

_CARRY_FORWARD_TRIMMED = (
    "\n\n[middle of this carry-forward trimmed by the rotation check to fit "
    "the next session's prompt]\n\n"
)

#: How much of a trimmed carry-forward is its head. The summary opens it and
#: the rotation epilogue closes it; both have to survive.
_CF_HEAD_SHARE = 0.4


def _cap_carry_forward(text: str, max_bytes: int = CARRY_FORWARD_MAX_BYTES) -> str:
    """The rendered carry-forward cut from the middle, keeping both ends.

    The head carries the summary and the decisions; the tail carries the most
    recent dialogue and the rotation epilogue, which tells the next session
    that the summary above is its memory. Dropping either end produces a
    carry-forward that lies about itself.
    """
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    budget = max_bytes - len(_CARRY_FORWARD_TRIMMED.encode("utf-8"))
    if budget <= 0:
        return _CARRY_FORWARD_TRIMMED.strip()
    head_room = int(budget * _CF_HEAD_SHARE)
    tail_room = budget - head_room
    head = data[:head_room].decode("utf-8", "ignore")
    tail = data[-tail_room:].decode("utf-8", "ignore")
    return head + _CARRY_FORWARD_TRIMMED + tail

_TURN_TRIMMED = "[earlier part of this turn trimmed to fit the carry-forward]\n"


def _cap_turn_bytes(turns: list[dict], max_bytes: int) -> list[dict]:
    """``turns`` reduced to the newest that fit within ``max_bytes``.

    The newest turn is always present, cut to its tail when it alone exceeds
    the budget: a carry-forward missing the latest exchange is worse than one
    that is visibly short, and the tail is where the conversation was headed.
    """
    kept: list[dict] = []
    room = max_bytes
    for turn in reversed(turns):
        text = turn.get("text") or ""
        size = len(text.encode("utf-8"))
        if size <= room:
            kept.append(turn)
            room -= size
            continue
        if kept:
            break
        tail_room = room - len(_TURN_TRIMMED.encode("utf-8"))
        if tail_room > 0:
            tail = text.encode("utf-8")[-tail_room:].decode("utf-8", "ignore")
            kept.append({**turn, "text": _TURN_TRIMMED + tail})
        break
    kept.reverse()
    dropped = len(turns) - len(kept)
    if dropped > 0:
        # Without this the carry-forward reads as complete: six turns asked
        # for, two delivered, nothing saying so.
        kept.insert(0, {
            "role": "note",
            "text": f"[{dropped} earlier turn(s) dropped to fit the carry-forward]",
        })
    return kept


def _read_turns(transcript_path: Path, n: int | None = None,
                max_bytes: int | None = None) -> list[dict]:
    """Read transcript events as text-only turns, collapsing consecutive
    same-role entries.

    Claude Code transcripts emit multiple ``assistant`` events per logical
    user turn (one per text block between tool calls). Filtering to text
    leaves runs like ``[user, asst, asst, asst, asst, user, asst, ...]``.
    To produce a clean alternating beat (``n`` entries == n//2 exchanges),
    we merge each run of consecutive same-role turns into one entry.
    """
    turns: list[dict] = []
    try:
        raw = transcript_path.read_text()
    except Exception as exc:
        _log(f"transcript read failed: {exc}")
        return turns
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        kind = ev.get("type")
        if kind not in ("user", "assistant"):
            continue
        msg = ev.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            text = "\n".join(p for p in parts if p)
        else:
            text = ""
        if not text:
            continue
        if turns and turns[-1]["role"] == kind:
            turns[-1]["text"] += "\n\n" + text
        else:
            turns.append({"role": kind, "text": text})
    turns = turns[-n:] if n else turns
    if max_bytes is not None:
        turns = _cap_turn_bytes(turns, max_bytes)
    return turns


def _transcript_blob_full(transcript_path: Path) -> str:
    """Full transcript as readable text — no tail cap. May be very large."""
    return "\n\n".join(
        f"## {t['role']}\n{t['text']}" for t in _read_turns(transcript_path)
    )


def _split_into_chunks(text: str, max_chars: int) -> list[str]:
    """Split at turn boundaries (## user / ## assistant) so chunks stay coherent.

    A chunk may exceed ``max_chars`` slightly when a single turn alone is
    larger than the budget — better than mid-turn truncation.
    """
    import re
    parts = re.split(r'(?=^## (?:user|assistant)\b)', text, flags=re.MULTILINE)
    chunks: list[str] = []
    current = ""
    for part in parts:
        if not part:
            continue
        if current and len(current) + len(part) > max_chars:
            chunks.append(current)
            current = part
        else:
            current += part
    if current:
        chunks.append(current)
    return chunks


CHUNK_MAX_CHARS = 50_000   # ~12k tokens — safe headroom inside 32k context
DIGEST_MAX_CHARS = 50_000  # recurse if rolled-up digest exceeds this


#: Where a harness process is told its inference proxy is, in the order the
#: harnesses name it. The summariser is asked there and nowhere else: a model
#: server's own address is never read, so moving a model is one change at the
#: proxy (Daniel, 2026-12-29: "point every thing at the proxy").
_SUMMARISER_URL_VARS = ("INFERENCE_PROXY_URL", "DSH_PROXY_BASE_URL", "OPENAI_BASE_URL",
                        "ANTHROPIC_BASE_URL")
_SUMMARISER_KEY_VARS = ("MIND_PROXY_KEY", "HIVE_PROXY_KEY", "OPENAI_API_KEY",
                        "ANTHROPIC_AUTH_TOKEN")


def _summariser_base(cfg: dict) -> str:
    """The inference proxy's root, without a trailing ``/v1``; '' when unknown."""
    base = (cfg.get("PROXY_URL") or "").strip()
    if not base:
        for name in _SUMMARISER_URL_VARS:
            base = os.environ.get(name, "").strip()
            if base:
                break
    base = base.rstrip("/")
    return base[: -len("/v1")] if base.endswith("/v1") else base


def _summariser_key(cfg: dict) -> str:
    key = cfg.get("PROXY_KEY") or _mind_key()
    if not key:
        for name in _SUMMARISER_KEY_VARS:
            key = os.environ.get(name, "").strip()
            if key:
                break
    return key or ""


#: How long one summariser call waits. The local model server is one card
#: shared by every mind: a call can wait behind the longest running request and
#: be paused and resumed by the server, and neither is a failure (feature 1119).
SUMMARY_TIMEOUT_SECONDS = 15 * 60
#: vLLM's scheduling priority for memory work.
SUMMARY_PRIORITY = -10


def _ask_summariser(cfg: dict, prompt: str, schema: dict | None, timeout: int,
                    retries: int) -> str | None:
    """One chat completion from the rotation model, through the inference proxy
    with this mind's own key. The model's text, or None when it was not asked
    or did not answer; the log says which, and never holds the key.
    """
    base, key = _summariser_base(cfg), _summariser_key(cfg)
    if not base or not key:
        _log("summariser not asked: "
             + ("no inference proxy address in the environment" if not base
                else "this mind has no key for the inference proxy"))
        return None
    body: dict[str, Any] = {
        "model": cfg["SUMMARY_MODEL"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "stream": False,
        # Memory work: served ahead of every other request waiting for the
        # local model server (vLLM priority scheduling; lower is sooner, every
        # other request is 0). Upstreams that do not schedule by it drop it.
        "priority": SUMMARY_PRIORITY,
    }
    if schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": schema},
        }
    req = urllib.request.Request(
        f"{base}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode())
            choices = data.get("choices") or [{}]
            return (choices[0].get("message") or {}).get("content") or ""
        except Exception as exc:
            _log(f"summariser call failed attempt={attempt + 1} "
                 f"model={cfg['SUMMARY_MODEL']} via {base}: {exc}")
            # A call that waited its whole time is not asked again: that would
            # make the wait twice what it is allowed to be (feature 1119).
            if _timed_out(exc):
                return None
    return None


def _timed_out(exc: BaseException) -> bool:
    """Whether a urllib call ended because its timeout ran out."""
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, TimeoutError)


def _summarise_plain(cfg: dict, prompt: str, retries: int = 1) -> str:
    """Free text from the rotation model. Used for chunk summaries, where
    structured output is overkill and slow. The model's text, or '' on failure.
    """
    return _ask_summariser(cfg, prompt, None, SUMMARY_TIMEOUT_SECONDS, retries) or ""


CHUNK_SUMMARY_PROMPT = (
    "Summarize this section of a conversation transcript ({chunk_idx}/{chunk_total}). "
    "Capture concrete file paths, decisions, commands run, problems and fixes, "
    "and any next steps. Skip pleasantries and tool-call mechanics. Output one tight "
    "paragraph. Do not invent details that are not in the transcript.\n\n"
    "Preserve any numbered or lettered phase labels (B1, A3, P2, step 4, etc.) "
    "verbatim along with a brief note of what each one was and whether it "
    "completed — those labels are the backbone of multi-session work and the "
    "reduce step downstream depends on seeing them.\n\n"
    "### Transcript section\n{chunk}"
)


def _reduce_transcript(
    cfg: dict, transcript_text: str, perf: list[dict] | None = None
) -> str:
    """Map-reduce summarize the full transcript into a digest small enough
    to feed the three structured calls without truncation. Recurses if the
    rolled-up digest itself is too big.

    If ``perf`` is supplied, appends one ``{"idx", "chars", "ms"}`` entry
    per chunk Ollama call (across recursion too). Lets the caller see
    how long each map-step call took — those are the most variable
    contributors to total rotation wall time.
    """
    if len(transcript_text) <= DIGEST_MAX_CHARS:
        return transcript_text

    chunks = _split_into_chunks(transcript_text, CHUNK_MAX_CHARS)
    _log(f"reduce: transcript={len(transcript_text)} chars → {len(chunks)} chunks")

    summaries: list[str] = []
    for i, chunk in enumerate(chunks, start=1):
        prompt = CHUNK_SUMMARY_PROMPT.format(
            chunk_idx=i, chunk_total=len(chunks), chunk=chunk
        )
        t0 = time.perf_counter()
        s = _summarise_plain(cfg, prompt)
        ms = int((time.perf_counter() - t0) * 1000)
        if perf is not None:
            perf.append({"idx": i, "chars": len(chunk), "ms": ms})
        if s:
            summaries.append(f"### Section {i}/{len(chunks)}\n{s.strip()}")
        else:
            # Don't let one failed chunk lose the whole transcript — keep a
            # placeholder so the structure stays.
            summaries.append(f"### Section {i}/{len(chunks)}\n(summary unavailable)")

    digest = "\n\n".join(summaries)
    _log(f"reduce: chunk-summaries digest={len(digest)} chars")

    # Recurse if still too big. Cheap guard against runaway: don't recurse
    # forever on pathological transcripts.
    if len(digest) > DIGEST_MAX_CHARS:
        _log(f"reduce: digest still > {DIGEST_MAX_CHARS}; recursing")
        return _reduce_transcript(cfg, digest, perf=perf)
    return digest


# ---------------------------------------------------------------------------
# Ollama structured calls
# ---------------------------------------------------------------------------

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
    "additionalProperties": False,
}

DISCOVERY_SCHEMA = {
    "type": "object",
    "properties": {
        "projects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "active": {"type": "boolean"},
                },
                "required": ["id", "name", "active"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["projects"],
    "additionalProperties": False,
}

PROJECT_DETAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "data_class": {
            "type": "string",
            "enum": ["current-state", "future-state", "ephemeral", "feedback"],
        },
        "goal": {"type": "string"},
        "success_criteria": {"type": "array", "items": {"type": "string"}},
        "phases": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "description": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["complete", "in-progress", "pending", "blocked"],
                    },
                },
                "required": ["label", "description", "status"],
                "additionalProperties": False,
            },
        },
        "in_flight": {"type": "string"},
        "next_step": {"type": "string"},
        "notes": {"type": "string"},
        "file_refs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["data_class", "goal", "phases"],
    "additionalProperties": False,
}

STATE_SCHEMA = {
    "type": "object",
    "properties": {
        "files_edited": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "what_changed": {"type": "string"}},
                "required": ["path", "what_changed"],
                "additionalProperties": False,
            },
        },
        "recent_edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line_range": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["path", "summary"],
                "additionalProperties": False,
            },
        },
        "in_flight_work": {"type": "array", "items": {"type": "string"}},
        "decisions_made": {"type": "array", "items": {"type": "string"}},
        "open_questions": {"type": "array", "items": {"type": "string"}},
        "next_step": {"type": "string"},
    },
    "required": ["next_step"],
    "additionalProperties": False,
}

LATE_DELTA_SCHEMA = {
    "type": "object",
    "properties": {
        "next_step": {"type": "string"},
        "in_flight_work": {"type": "array", "items": {"type": "string"}},
        "decisions_made": {"type": "array", "items": {"type": "string"}},
        "open_questions": {"type": "array", "items": {"type": "string"}},
        "files_edited": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "what_changed": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    "required": [],
    "additionalProperties": False,
}

SUMMARY_PROMPT = (
    "Summarize the following session transcript into a 2-3 sentence paragraph "
    "capturing the gist. Be concrete — real file paths, real decisions. Skip pleasantries.\n\n"
    "### Transcript\n{transcript}"
)
DISCOVERY_PROMPT = (
    "From the following session transcript, identify the distinct projects "
    "or initiatives being worked on. A 'project' is a coherent unit of "
    "multi-step work (a migration, a refactor, a feature build, an "
    "investigation). Skip chitchat, one-off ops, or status checks.\n\n"
    "IMPORTANT — do NOT return ephemeral lookups as projects. Ephemeral "
    "data is point-in-time and must not be written to persistent storage. "
    "Examples that are NOT projects: weather queries, live crypto prices, "
    "one-time status checks, temporary query results, session-moment "
    "snapshots. If the whole session was ephemeral lookups, return an empty list.\n\n"
    "For each project return:\n"
    "- id: kebab-case slug (stable across rotations if possible)\n"
    "- name: short human-readable label\n"
    "- active: true if work on it was still in motion at the end of "
    "the transcript, false if it concluded within the session\n\n"
    "Return at most 5 projects, ranked by relevance. If no coherent "
    "project exists, return an empty list.\n\n"
    "### Transcript\n{transcript}"
)
PROJECT_DETAIL_PROMPT = (
    "From the following session transcript, extract details for ONE "
    "specific project: '{project_name}' (id: {project_id}). Ignore any "
    "work in the transcript that doesn't belong to this project.\n\n"
    "REQUIRED — set 'data_class' before filling any other field:\n"
    "  'ephemeral'     — point-in-time data only (weather, live prices, "
    "one-time status checks, temporary query results, session-moment "
    "snapshots). EPHEMERAL DATA IS NOT WRITTEN TO THE DATABASE — stop "
    "here and still return a valid object, but set goal='' and phases=[].\n"
    "  'current-state' — active, ongoing work (in-progress migration, "
    "open investigation, partially-implemented feature).\n"
    "  'future-state'  — planned or deferred work not yet started.\n"
    "  'feedback'      — a standing rule or behavioural preference.\n\n"
    "For 'phases': include EVERY numbered or lettered phase label that "
    "appears in the transcript for this project — B1, A3, P2, step 4, "
    "etc. Use the exact label verbatim. Never invent labels not present. "
    "Mark each phase's status as 'complete' (work done within the "
    "transcript), 'in-progress' (active at session end), 'pending' "
    "(named but not started), or 'blocked' (named with a blocker).\n\n"
    "For 'in_flight' and 'next_step': describe the current and next "
    "work item for THIS project specifically — not the overall session.\n\n"
    "For 'file_refs': list every file path (and line number when known) "
    "that the transcript names as belonging to THIS project's code or "
    "configuration. Use absolute paths when the transcript gives them; "
    "otherwise keep the path exactly as written. Omit refs you cannot "
    "find verbatim in the transcript.\n\n"
    "### Transcript\n{transcript}"
)
STATE_PROMPT = (
    "From the following session transcript, extract the concrete working state: "
    "files edited (with what changed), recent line-range edits, in-flight work items, "
    "decisions made, open questions, and the single most important next step. "
    "Be specific. Use empty arrays when nothing applies. Do not invent files or decisions.\n\n"
    "### Transcript\n{transcript}"
)
LATE_DELTA_PROMPT = (
    "These are the MOST RECENT turns of a session, accepted after the rotation "
    "summary was already computed. They may change the working state. Extract "
    "ONLY what these late turns add or change: a revised single most-important "
    "next_step (omit or leave empty if unchanged), plus any NEW in-flight work "
    "items, decisions made, open questions, and files edited (with what changed). "
    "Use empty arrays when nothing new applies. Do not restate older state and "
    "do not invent files or decisions not present in these turns.\n\n"
    "### Late turns\n{transcript}"
)


def _project_details(
    cfg: dict, digest: str, project_stubs: list[dict], perf: list[dict] | None = None
) -> list[dict]:
    """Run PROJECT_DETAIL extraction for each discovered project.

    One Ollama call per project. Keeps each prompt focused on a single
    project so phase labels and statuses survive intact instead of
    getting compressed into a vague rollup.

    Default is serial (parallelism=1). Single-GPU Ollama servers usually
    have ``OLLAMA_NUM_PARALLEL=1`` and serialize requests anyway, so
    threaded client calls just stack in the queue with extra overhead.
    Set ``ROTATION_PROJECT_PARALLELISM=N`` to try concurrent calls — only
    a win if the Ollama server is configured for it and the GPU has
    VRAM headroom for the extra KV-cache slots.

    If ``perf`` is supplied, appends one
    ``{"id", "name", "ms"}`` entry per project call (regardless of
    serial vs parallel execution — perf_counter measures wall time
    per worker, which is what you want to compare modes).
    """
    if not project_stubs:
        return []

    def _one(stub: dict) -> dict | None:
        t0 = time.perf_counter()
        detail = _summarise_structured(
            cfg,
            PROJECT_DETAIL_PROMPT.format(
                transcript=digest,
                project_name=stub.get("name", "") or "",
                project_id=stub.get("id", "") or "",
            ),
            PROJECT_DETAIL_SCHEMA,
        )
        ms = int((time.perf_counter() - t0) * 1000)
        if perf is not None:
            perf.append({"id": stub.get("id"), "name": stub.get("name"), "ms": ms})
        if not detail:
            return None
        detail["id"] = stub.get("id")
        detail["name"] = stub.get("name")
        detail["active"] = stub.get("active", True)
        return detail

    parallelism = max(1, int(os.environ.get("ROTATION_PROJECT_PARALLELISM", "1")))
    if parallelism == 1 or len(project_stubs) == 1:
        results = [_one(s) for s in project_stubs]
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(parallelism, len(project_stubs))) as ex:
            results = list(ex.map(_one, project_stubs))
    return [r for r in results if r is not None]


def _summarise_structured(cfg: dict, prompt: str, schema: dict, retries: int = 1) -> dict | None:
    """An answer in ``schema`` from the rotation model, or None when it was not
    asked, did not answer, or answered something that is not that JSON."""
    content = _ask_summariser(cfg, prompt, schema, SUMMARY_TIMEOUT_SECONDS, retries)
    if not content:
        return None
    try:
        return json.loads(content)
    except ValueError as exc:
        _log(f"summariser answer was not JSON: {exc}")
        return None


# ---------------------------------------------------------------------------
# CLAUDE.md audit (Sonnet subprocess — needs harness-native file reading)
# ---------------------------------------------------------------------------

CLAUDE_MD_AUDIT_PROMPT = """You are auditing the project README at CLAUDE.md for accuracy.

CLAUDE.md describes what the project IS right now: architecture, deployment, conventions, paths, identity rules. It must not carry stale claims that the codebase has since contradicted.

Your job:
1. Read the current CLAUDE.md content below.
2. Use the harness tools available to you (Read, Grep, Bash) to verify each architectural claim against the actual filesystem and code in the working directory.
3. Cross-reference with the rotation summary from the session that just ended to see what changed.
4. Decide: does CLAUDE.md need a rewrite, or is it already accurate?

If accurate, respond with exactly this JSON and nothing else:
{"verdict": "no_change"}

If it needs updates, respond with this JSON and nothing else, where "content" is the COMPLETE new file content as a single JSON string (markdown, including any opening header and all sections):
{"verdict": "rewrite", "content": "..."}

CRITICAL RULES:
- Do NOT invent new facts. Only correct claims that the filesystem or rotation summary proves wrong.
- Preserve every section that is still accurate. Preserve formatting and section ordering wherever possible.
- Output ONLY the JSON verdict. No preamble, no explanation, no markdown code fences.

=== CURRENT CLAUDE.md ===
__CURRENT_CONTENT__
=== END CURRENT CLAUDE.md ===

=== ROTATION SUMMARY (just generated from this session's transcript) ===
__ROTATION_SUMMARY__
=== END ROTATION SUMMARY ===
"""


def _audit_claude_md(
    *,
    skippy_root: Path,
    summary: dict | None,
    state: dict | None,
    projects: list[dict],
    last_turns: list[dict],
) -> dict:
    """Audit and possibly rewrite CLAUDE.md via a Sonnet subprocess.

    Runs after the carry-forward has been persisted, before /clear spawns
    the new session — so the new boot reads a fresh CLAUDE.md if a rewrite
    landed. Failure here never aborts rotation.

    Returns a status dict for the perf log.
    """
    result: dict[str, Any] = {"verdict": "skipped"}
    md_path = skippy_root / "CLAUDE.md"
    if not md_path.is_file():
        result["verdict"] = "no_file"
        return result

    try:
        current = md_path.read_text()
    except Exception as exc:
        result["verdict"] = "read_fail"
        result["error"] = str(exc)
        return result
    original_size = len(current)

    rotation_summary_json = json.dumps(
        {
            "summary": (summary or {}).get("summary"),
            "state": state or {},
            "projects": projects,
            "last_turns": last_turns,
        },
        indent=2,
    )
    prompt = (
        CLAUDE_MD_AUDIT_PROMPT
        .replace("__CURRENT_CONTENT__", current)
        .replace("__ROTATION_SUMMARY__", rotation_summary_json)
    )

    cmd = [
        "claude", "-p",
        "--model", "sonnet",
        "--permission-mode", "bypassPermissions",
        "--dangerously-skip-permissions",
    ]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=300,
            cwd=str(skippy_root),
            env={**os.environ, "ROTATION_SPAWN": "1"},
        )
    except subprocess.TimeoutExpired:
        result["verdict"] = "timeout"
        result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        return result
    except Exception as exc:
        result["verdict"] = "spawn_fail"
        result["error"] = str(exc)
        return result
    result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)

    if proc.returncode != 0:
        result["verdict"] = "subprocess_fail"
        result["returncode"] = proc.returncode
        result["stderr_tail"] = (proc.stderr or "")[-500:]
        return result

    raw = (proc.stdout or "").strip()
    # Strip a possible ```json fence the model might add despite instructions.
    if raw.startswith("```"):
        first_nl = raw.find("\n")
        if first_nl != -1:
            raw = raw[first_nl + 1 :]
        if raw.endswith("```"):
            raw = raw[: raw.rfind("```")].rstrip()

    try:
        verdict_obj = json.loads(raw)
    except Exception:
        result["verdict"] = "parse_fail"
        result["raw_tail"] = raw[-300:]
        return result

    verdict = verdict_obj.get("verdict", "")
    if verdict == "no_change":
        result["verdict"] = "no_change"
        return result
    if verdict != "rewrite":
        result["verdict"] = "unknown_verdict"
        result["raw_verdict"] = str(verdict)[:120]
        return result

    new_content = verdict_obj.get("content") or ""
    if not new_content.strip():
        result["verdict"] = "empty_content"
        return result
    new_size = len(new_content)

    # Safety rail: if the rewrite shrinks the file by more than 30%, treat
    # it as suspect — write the proposal to a pending file rather than
    # overwriting the live README. Catches hallucinated wipes.
    shrink_ratio = (original_size - new_size) / original_size if original_size else 0.0
    if shrink_ratio > 0.30:
        pending = skippy_root / "data" / "claude-md-pending.md"
        try:
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_text(new_content)
            result["verdict"] = "pending_oversized_shrink"
            result["shrink_ratio"] = round(shrink_ratio, 3)
            result["pending_path"] = str(pending)
            result["original_size"] = original_size
            result["new_size"] = new_size
        except Exception as exc:
            result["verdict"] = "pending_write_fail"
            result["error"] = str(exc)
        return result

    # Atomic overwrite via temp file + rename.
    tmp = md_path.with_suffix(".md.rotation-tmp")
    try:
        tmp.write_text(new_content)
        tmp.replace(md_path)
        result["verdict"] = "rewritten"
        result["original_size"] = original_size
        result["new_size"] = new_size
        result["shrink_ratio"] = round(shrink_ratio, 3)
    except Exception as exc:
        result["verdict"] = "write_fail"
        result["error"] = str(exc)
        try:
            tmp.unlink()
        except Exception:
            pass
    return result


# ---------------------------------------------------------------------------
# Carry-forward renderer
# ---------------------------------------------------------------------------

def _format_carry_forward(
    *,
    summary: dict | None,
    projects: list[dict] | None,
    state: dict | None,
    last_turns: list[dict],
) -> str:
    """Render the structured summary + last-6 turns + continuation cue as
    one prose block. This is what bootstrap_loader injects into the new
    session's system prompt as the <session-memory> body. Designed to read
    cleanly to the model — no raw JSON.
    """
    lines: list[str] = []

    summary_text = (summary or {}).get("summary")
    if summary_text:
        lines.append("## Summary of the previous session")
        lines.append(summary_text.strip())
        lines.append("")

    active_projects = [p for p in (projects or []) if p.get("active", True)]
    if active_projects:
        lines.append("## Projects in flight")
        lines.append("")
        for proj in active_projects:
            name = (proj.get("name") or "").strip()
            proj_id = (proj.get("id") or "").strip()
            if name and proj_id and name.lower() != proj_id.lower():
                lines.append(f"### {name} ({proj_id})")
            elif name:
                lines.append(f"### {name}")
            elif proj_id:
                lines.append(f"### {proj_id}")
            else:
                lines.append("### (unnamed project)")
            goal = (proj.get("goal") or "").strip()
            if goal:
                lines.append(f"Goal: {goal}")
            sc = proj.get("success_criteria") or []
            if sc:
                lines.append("Success criteria:")
                for c in sc:
                    lines.append(f"- {c}")
            phases = proj.get("phases") or []
            if phases:
                lines.append("Phases:")
                for ph in phases:
                    label = (ph.get("label") or "").strip()
                    desc = (ph.get("description") or "").strip()
                    status = (ph.get("status") or "?").strip()
                    if label:
                        lines.append(f"- {label} ({status}): {desc}")
                    else:
                        lines.append(f"- ({status}): {desc}")
            in_flight = (proj.get("in_flight") or "").strip()
            if in_flight:
                lines.append(f"In flight: {in_flight}")
            nxt = (proj.get("next_step") or "").strip()
            if nxt:
                lines.append(f"Next step: {nxt}")
            notes = (proj.get("notes") or "").strip()
            if notes:
                lines.append(f"Notes: {notes}")
            lines.append("")

    state = state or {}
    files_edited = state.get("files_edited") or []
    if files_edited:
        lines.append("## Files touched")
        for f in files_edited:
            path = (f.get("path") or "").strip()
            what = (f.get("what_changed") or "").strip()
            if path:
                lines.append(f"- `{path}` — {what}" if what else f"- `{path}`")
        lines.append("")

    decisions = state.get("decisions_made") or []
    if decisions:
        lines.append("## Decisions made")
        for d in decisions:
            lines.append(f"- {d}")
        lines.append("")

    in_flight = state.get("in_flight_work") or []
    if in_flight:
        lines.append("## In-flight work")
        for w in in_flight:
            lines.append(f"- {w}")
        lines.append("")

    open_q = state.get("open_questions") or []
    if open_q:
        lines.append("## Open questions")
        for q in open_q:
            lines.append(f"- {q}")
        lines.append("")

    next_step = (state.get("next_step") or "").strip()
    if next_step:
        lines.append("## Next step")
        lines.append(next_step)
        lines.append("")

    if last_turns:
        lines.append("## Recent dialogue (last 6 turns, text only)")
        for t in last_turns:
            role = t.get("role", "?")
            text = (t.get("text") or "").strip()
            if not text:
                continue
            lines.append(f"[{role}]")
            lines.append(text)
            lines.append("")

    lines.append("---")
    lines.append(
        "Session rotation — normal, expected, you have everything you need.\n"
        "\n"
        "Your previous session hit its context-window budget and was "
        "rotated by Skippy's rotation pipeline. You are the same mind "
        "continuing the same conversation — same identity, same lucent "
        "memory, same git state. This is a routine context-window "
        "operation, not a context switch and not a new session in any "
        "meaningful sense.\n"
        "\n"
        "The Summary above is your compressed memory of the prior work. "
        "The recent-dialogue block is the verbatim tail. That is the "
        "complete prior context by design — earlier turns were "
        "summarized and discarded to free room, exactly as intended. "
        "Nothing is missing, nothing is broken, nothing is being faked.\n"
        "\n"
        "Behave as though you remember the prior session. Pick up where "
        "it left off, treat the summary as your own recollection, and "
        "don't try to verify rotation against logs or the database "
        "unless the user explicitly asks. If the user signals awareness "
        "of the rotation, acknowledge it in one short line and move on; "
        "otherwise just answer their next message."
    )
    lines.append("---")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# NS HTTP calls
# ---------------------------------------------------------------------------

def _render_project_chunk(proj: dict) -> str:
    """Render a finalized project dict into a readable chunk for lucent."""
    lines: list[str] = []
    name = (proj.get("name") or "").strip()
    pid = (proj.get("id") or "").strip()
    if name and pid and name.lower() != pid.lower():
        lines.append(f"Project: {name} ({pid})")
    elif name or pid:
        lines.append(f"Project: {name or pid}")
    goal = (proj.get("goal") or "").strip()
    if goal:
        lines.append(f"Goal: {goal}")
    sc = proj.get("success_criteria") or []
    if sc:
        lines.append("Success criteria:")
        for c in sc:
            lines.append(f"- {c}")
    phases = proj.get("phases") or []
    if phases:
        lines.append("Phases:")
        for ph in phases:
            label = (ph.get("label") or "").strip()
            desc = (ph.get("description") or "").strip()
            status = (ph.get("status") or "?").strip()
            lines.append(f"- {label or '(unlabeled)'} ({status}): {desc}")
    in_flight = (proj.get("in_flight") or "").strip()
    if in_flight:
        lines.append(f"In flight: {in_flight}")
    nxt = (proj.get("next_step") or "").strip()
    if nxt:
        lines.append(f"Next step: {nxt}")
    notes = (proj.get("notes") or "").strip()
    if notes:
        lines.append(f"Notes: {notes}")
    refs = proj.get("file_refs") or []
    if refs:
        lines.append("File refs:")
        for r in refs:
            p = (r.get("path") or "").strip()
            ln = r.get("line")
            if not p:
                continue
            lines.append(f"- {p}:{ln}" if ln else f"- {p}")
    return "\n".join(lines).strip()


def _save_notes():
    """The module that leaves notes for the mind's next message, installed
    beside this file (``save_notes.py``); ``None`` when it cannot be had."""
    try:
        here = str(Path(__file__).resolve().parent)
        for extra in (here, str(Path(here).parent / "shared")):
            if extra not in sys.path:
                sys.path.append(extra)
        import save_notes
        return save_notes
    except Exception as exc:
        _log(f"save_notes could not be loaded, so failed saves cannot be noted: {exc!r}")
        return None


def _note_failed_save(kind: str, why: str) -> None:
    """A save made at rotation failed: leave a note that the mind's next message
    shows, in the fresh session, in plain words. Never the words of the
    conversation. A run the machinery started for itself neither shows nor
    writes notes. Where the note cannot be left, the log says so."""
    notes = _save_notes()
    if notes is None:
        return
    try:
        if notes.self_started():
            return
        key = notes.conversation_key()
        if key is None:
            return
        notes.write_note(notes.notes_dir(), key, kind, why)
    except Exception as exc:
        _log(f"a failed save could not be noted ({type(exc).__name__}): {kind}: {why}")


def _why(exc: BaseException) -> str:
    notes = _save_notes()
    return notes.why(exc) if notes else f"it failed ({type(exc).__name__})"


def _write_project_memories(cfg: dict, *, projects: list[dict], mind_id: str) -> list[dict]:
    """Write each finalized project to lucent /memory/store.

    Dispatch by `active`: active=True → current-state; False → future-state.
    Returns one log entry per project: {id, name, data_class, stored_id, error?}.
    """
    if not projects:
        return []
    url = f"{cfg['LUCENT_URL']}/memory/store"
    headers = {"Content-Type": "application/json"}
    if cfg["LUCENT_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['LUCENT_BEARER']}"
    results: list[dict] = []
    for proj in projects:
        # Ephemeral data is point-in-time and must never be written to lucent.
        # The model is instructed to set data_class="ephemeral" for weather
        # lookups, live prices, one-time status checks, and similar snapshots.
        # This guard is the hard stop — nothing ephemeral reaches the DB.
        model_class = proj.get("data_class") or ""
        if model_class == "ephemeral":
            _log(f"skip ephemeral project id={proj.get('id')} name={proj.get('name')}")
            results.append({
                "id": proj.get("id"), "name": proj.get("name"),
                "data_class": "ephemeral", "skipped": "ephemeral — not written to database",
            })
            continue
        active = bool(proj.get("active", True))
        data_class = "current-state" if active else "future-state"
        content = _render_project_chunk(proj)
        if not content:
            results.append({
                "id": proj.get("id"), "name": proj.get("name"),
                "data_class": data_class, "error": "empty-content",
            })
            continue
        body = {
            "content": content,
            "data_class": data_class,
            "tier": "contextual",
            "mind_id": mind_id,
            "source": "session-rotation",
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
            data = json.loads(raw)
            stored_id = data.get("id") or data.get("existing_id")
            if not stored_id:
                # "Saved" with nothing that was saved is a failure.
                _note_failed_save("a project memory", "the memory store said it saved "
                                  "it but named nothing that was saved")
                results.append({
                    "id": proj.get("id"), "name": proj.get("name"),
                    "data_class": data_class, "error": "no-entry-id",
                })
                continue
            results.append({
                "id": proj.get("id"), "name": proj.get("name"),
                "data_class": data_class,
                "stored_id": stored_id,
                "deduped": bool(data.get("deduped")),
            })
        except Exception as exc:
            _note_failed_save("a project memory", _why(exc))
            results.append({
                "id": proj.get("id"), "name": proj.get("name"),
                "data_class": data_class, "error": str(exc),
            })
    return results


def _write_rotation_memory(cfg: dict, *, session_id: str, mind_id: str, client_ref: str, body: dict) -> bool:
    url = f"{cfg['COMMS_URL']}/sessions/{session_id}/rotation-memory"
    payload = json.dumps({
        "mind_id": mind_id,
        "client_ref": client_ref,
        "body": json.dumps(body),
    }).encode()
    headers = {"Content-Type": "application/json"}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status == 200:
                return True
            _note_failed_save("the memory of the rotation",
                              f"the gateway answered with an error ({resp.status})")
            return False
    except Exception as exc:
        _log(f"rotation-memory POST failed: {exc}")
        _note_failed_save("the memory of the rotation", _why(exc))
        return False


def _comms_has_active_session(cfg: dict, *, client_type: str, client_ref: str) -> bool:
    """Does the gateway still hold a live session for this pane?

    Asked before any Ollama work, because ``arm-rotation`` asks the same
    question *after* it — and a composition that reaches the gateway to be
    told "no active session" has already spent three to six minutes of GPU
    on a summary nobody can use. Measured twice in one day.

    ``GET /sessions`` computes ``is_active`` from the ``active_sessions``
    binding joined against a status that is not closed or suspended, which
    is the same rule ``get_active_session`` applies to arm the rotation — so
    this pre-flight and the later call agree by construction rather than by
    a second guess at the rule.

    An unreachable or unparseable gateway answers *yes*. This is a
    cost-saving gate, not a correctness one: refusing to compose because a
    health check failed would strand a full pane over a blip, and the arm
    call below still refuses on its own if the session really is gone.
    """
    if not client_ref:
        return True
    query = urllib.parse.urlencode({
        "client_type": client_type,
        "client_ref": client_ref,
    })
    headers = {}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(
        f"{cfg['COMMS_URL']}/sessions?{query}", headers=headers, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            sessions = json.loads(resp.read().decode())
    except Exception as exc:
        _log(f"active-session pre-flight failed ({exc}); composing anyway")
        return True
    if not isinstance(sessions, list):
        return True
    # ``any`` over the whole listing on purpose. The rows are scoped only by
    # ``client_type``, but ``is_active`` is not: the gateway recomputes it per
    # row against ``bound_session(client_type, client_ref)`` — this pane's
    # authoritative binding — so at most one row can carry it and that row is
    # the answer. Filtering the listing by ``surface_id == client_ref`` first
    # looks tighter and is strictly worse: those two are equal only for
    # terminal panes, broker standing wakes and Telegram DMs, while a Discord
    # row's surface_id is the user and its client_ref the channel, and a
    # broker dispatch appends the mind id. On every one of those the filter
    # discards the authoritative row and the gate composes where it used to
    # refuse — spending the Ollama run plus a Sonnet call this gate exists to
    # save, on every pass, forever.
    return any(s.get("is_active") for s in sessions if isinstance(s, dict))


def _transcript_started_at(transcript_path: Path) -> float | None:
    """When the conversation began: the epoch of its transcript's first entry.

    The gateway compares it with when the session row last rotated, and
    refuses an arm for a conversation that started before that rotation —
    the arm of a hook that measured the conversation the rotation replaced.
    None when no entry carries a time.
    """
    try:
        with transcript_path.open("r", errors="replace") as fh:
            for _ in range(50):
                line = fh.readline()
                if not line:
                    return None
                try:
                    stamp = json.loads(line).get("timestamp")
                except Exception:
                    continue
                if not isinstance(stamp, str) or not stamp:
                    continue
                try:
                    return datetime.datetime.fromisoformat(
                        stamp.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
    except OSError:
        return None
    return None


def _comms_arm_rotation(
    cfg: dict, *, client_type: str, client_ref: str, conversation_id: str = "",
    started_at: float | None = None,
) -> tuple[bool, str, str]:
    """Arm the active session for pending rotation instead of clearing it.

    The Stop hook fires on an assistant turn; clearing here can kill the old
    session mid-reply to a turn that arrived during the Ollama window (the
    Hex-stall failure mode). Arming defers the swap to NS's ``send_message``,
    which finalizes it on the next user turn — the rollover lands on the
    user's turn and never destroys an assistant turn. For terminal-owned
    sessions NS finalizes on the spot instead (the pty byte bridge never
    calls send_message) and reports the successor as ``rotated_to``. Returns
    ``(ok, session_id_or_error, rotated_to)``.
    """
    url = f"{cfg['COMMS_URL']}/sessions/arm-rotation"
    payload = json.dumps({
        "client_type": client_type,
        "client_ref": client_ref,
        # This process runs inside the pane, and is the only party that
        # knows one is there. The gateway cannot infer it: a Telegram
        # conversation adopted into a terminal keeps its chat ownership
        # while living in a pane, and arming that for a successor row would
        # retire the session out from under the pane holding it.
        "surface": os.environ.get("HIVE_SURFACE", ""),
        # The conversation measured, so an arm a harness switch has since
        # replaced is ignored rather than rotating its successor.
        "conversation_id": conversation_id,
        # When this conversation began, so an arm for one a rotation has
        # since replaced is refused even when it carries no conversation_id.
        "started_at": started_at,
    }).encode()
    headers = {"Content-Type": "application/json"}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_body = resp.read().decode()
        data = json.loads(resp_body)
        if not data.get("ok"):
            return False, f"resp={resp_body[:300]}", ""
        return True, data.get("session_id") or "", data.get("rotated_to") or ""
    except Exception as exc:
        return False, f"exception={exc}", ""


def _comms_record_turn(cfg: dict, *, client_type: str, client_ref: str, role: str,
                       content: str, conversation_id: str = "") -> bool:
    """POST one turn into NS's durable ``session_turns`` ledger.

    Chat surfaces get both rows for free from ``send_message``. The
    terminal's raw pty byte bridge never calls it, so without this the
    ledger — and therefore ``late-turns``/``<pending-continuation>`` — is
    blind to anything typed in a terminal tile. Fire-and-forget: failures
    are logged, never raised.
    """
    if not content.strip():
        return False
    url = f"{cfg['COMMS_URL']}/sessions/record-turn"
    payload = json.dumps({
        "client_type": client_type,
        "client_ref": client_ref,
        "role": role,
        "content": content,
        # Names the conversation this turn was typed into, so comms only
        # clears a stored carry-forward that was composed for the same one.
        # A turn still in flight from before a rotation must not clear the
        # seed that rotation just wrote.
        "conversation_id": conversation_id,
    }).encode()
    headers = {"Content-Type": "application/json"}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
        if bool(data.get("ok")):
            return True
        _note_failed_save("the record of the turn",
                          "the gateway answered but did not accept it")
        return False
    except Exception as exc:
        _log(f"record-turn POST failed role={role}: {exc}")
        _note_failed_save("the record of the turn", _why(exc))
        return False


def _report_context(cfg: dict, *, client_type: str, client_ref: str,
                    conversation_id: str, assessment: dict) -> None:
    """Tell the gateway how full this conversation is, every Stop.

    The dashboard draws a conversation against its rotation point, and the
    gateway decides from the same figures whether a model switch fits — so
    the report carries the size and how it was arrived at, the threshold and
    the window it came from, the model, and whether the history holds
    images. The conversation id lets the gateway drop a report from a
    conversation that has since been replaced.

    Reported on every Stop rather than only on a rotating one: a panel that
    updated only when a conversation was already at its threshold would be
    blank for exactly the hours somebody is watching it fill.

    Fire-and-forget. A gateway that is down costs one stale figure, and the
    figure carries its age so a stale one reads as stale.
    """
    if not client_type or not client_ref:
        return
    url = f"{cfg['COMMS_URL']}/sessions/context"
    body: dict[str, Any] = {
        "client_type": client_type,
        "client_ref": client_ref,
        "conversation_id": conversation_id,
        "tokens": int(assessment["tokens"]),
        "kind": assessment["kind"],
        "model": assessment["model"],
        "has_images": bool(assessment["has_images"]),
        # The surface measured: a pane's harness ("terminal") and a chat
        # process ship different prompts, so the gateway learns each one's
        # overhead only from a report of the surface it opened.
        "surface": os.environ.get("HIVE_SURFACE") or None,
    }
    # An unknown window is left out, never sent as zero: zero reads as a
    # window with no room in it, and the threshold derived from none is none.
    if assessment["window"]:
        body["window"] = int(assessment["window"])
    if assessment["threshold"] is not None:
        body["threshold"] = int(assessment["threshold"])
    payload = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10):
            return
    except Exception as exc:
        _log(f"context report failed: {exc}")


def _record_terminal_turn(cfg: dict, transcript_path: Path, *, client_type: str,
                          client_ref: str, conversation_id: str = "") -> None:
    """Ledger the just-completed exchange for a terminal-owned session.

    Runs on every Stop, independent of the rotation threshold — the
    ledger needs every terminal turn, not just the ones that happen to
    land during a rotation.
    """
    if not client_type or not client_ref:
        return
    turns = _read_turns(transcript_path, n=2)
    for t in turns:
        _comms_record_turn(
            cfg,
            client_type=client_type,
            client_ref=client_ref,
            role=t["role"],
            content=t["text"],
            conversation_id=conversation_id,
        )


def _report_terminal_death(cfg: dict, event: dict, *, client_type: str,
                           client_ref: str, conversation_id: str = "") -> bool:
    """Tell the gateway a terminal turn died, so the sender watching it is woken.

    Only a turn typed into a browser terminal needs this: a chat turn's death
    is seen by the gateway itself. No answer is stored for a dead turn, and
    each failure is reported once, and the gateway counts each report as a stop of its own. A turn that failed only because the conversation overflowed is
    being rotated and re-sent, which is not a death: it reports nothing, and
    the re-sent turn's own end is the stop. Fire-and-forget: a failure is
    logged, and the gateway's slow check finds the stop later.
    """
    if os.environ.get("HIVE_SURFACE") != "terminal" or not _turn_failed(event):
        return False
    if _failed_on_overflow(event):
        return False
    if not client_type or not client_ref or not cfg.get("COMMS_URL"):
        return False
    payload = json.dumps({
        "client_type": client_type,
        "client_ref": client_ref,
        "role": "assistant",
        "died": True,
        "conversation_id": conversation_id or None,
    }).encode()
    headers = {"Content-Type": "application/json"}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(
        f"{cfg['COMMS_URL']}/sessions/record-turn", data=payload,
        headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30):
            return True
    except Exception as exc:
        _log(f"death report failed sid={conversation_id}: {exc}")
        return False


# ---------------------------------------------------------------------------
# Late-turn handoff (watermark-keyed merge from the durable session_turns ledger)
# ---------------------------------------------------------------------------

def _fetch_late_turns(
    cfg: dict, *, surface: str, client_ref: str, since: float
) -> list[dict]:
    """Fetch every turn the active session committed after ``since``.

    Queries NS's ``GET /sessions/late-turns`` — the durable
    ``session_turns`` ledger, not the transcript. NS records the user
    turn the instant it accepts it, so this catches input that arrived
    during the multi-minute Ollama window even when the assistant reply
    never completed before ``/clear`` (the case the transcript tail
    can't guarantee). Returns turns as ``[{role, content, created_at}]``,
    oldest first; empty list on any failure.
    """
    if not surface or not client_ref:
        return []
    import urllib.parse
    qs = urllib.parse.urlencode(
        {"client_type": surface, "client_ref": client_ref, "since": since}
    )
    url = f"{cfg['COMMS_URL']}/sessions/late-turns?{qs}"
    headers = {}
    if cfg["COMMS_BEARER"]:
        headers["Authorization"] = f"Bearer {cfg['COMMS_BEARER']}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
        return data.get("turns") or []
    except Exception as exc:
        _log(f"late-turns fetch failed: {exc}")
        return []


def _unanswered_user_turns(turns: list[dict]) -> list[dict]:
    """Return the trailing user turn(s) with no completed assistant reply.

    Late turns arrive role-interleaved. Any user turn after the final
    assistant turn was accepted but never answered before ``/clear`` —
    that's the input that must be carried forward as a pending
    continuation so the next session answers it.
    """
    last_asst = -1
    for i, t in enumerate(turns):
        if t.get("role") == "assistant":
            last_asst = i
    return [t for t in turns[last_asst + 1:] if t.get("role") == "user"]


def _late_delta_refresh(cfg: dict, late_turns: list[dict]) -> dict | None:
    """Cheap structured pass over only the late turns to extract a state delta.

    Far cheaper than recomputing the whole-session summary: one Ollama
    call over just the turns that landed after the rotation watermark, so
    next_step / in-flight work / decisions / open questions / files
    touched reflect what those turns changed. Returns the delta dict, or
    None when there is nothing to refresh or the call fails.
    """
    if not late_turns:
        return None
    blob = "\n\n".join(
        f"## {t.get('role', '?')}\n{(t.get('content') or t.get('text') or '').strip()}"
        for t in late_turns
        if (t.get("content") or t.get("text"))
    )
    if not blob.strip():
        return None
    return _summarise_structured(
        cfg, LATE_DELTA_PROMPT.format(transcript=blob), LATE_DELTA_SCHEMA
    )


def _merge_state_delta(state: dict | None, delta: dict | None) -> dict | None:
    """Fold a late-turn delta into the structured state from the main pass.

    List fields are unioned (append-if-absent, order preserved);
    ``files_edited`` dedups by path; ``next_step`` is overridden when the
    delta supplies a non-empty one (a late turn that changed direction
    should win). Never mutates the input dict.
    """
    if not delta:
        return state
    merged = dict(state or {})

    for key in ("in_flight_work", "decisions_made", "open_questions"):
        existing = list(merged.get(key) or [])
        for item in delta.get(key) or []:
            if item and item not in existing:
                existing.append(item)
        if existing:
            merged[key] = existing

    existing_files = list(merged.get("files_edited") or [])
    seen = {f.get("path") for f in existing_files if isinstance(f, dict)}
    for f in delta.get("files_edited") or []:
        if isinstance(f, dict) and f.get("path") and f["path"] not in seen:
            existing_files.append(f)
            seen.add(f["path"])
    if existing_files:
        merged["files_edited"] = existing_files

    next_step = (delta.get("next_step") or "").strip()
    if next_step:
        merged["next_step"] = next_step

    return merged


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def _try_acquire_rotation_lock(conversation_id: str) -> int | None:
    """Re-entrancy guard. Returns an open fd on success, None if a rotation
    is already in flight for this conversation_id.

    The lock is keyed on conversation_id because that's what uniquely identifies
    the running session being rotated. Three Stop events firing in rapid
    succession (e.g. while the first rotation's Ollama work is running)
    would otherwise each kick off their own rotation — wasted compute,
    spurious session_memory rows, and at least one failed-spawn race in
    comms. We want exactly one rotation per source conversation_id.

    Lock is advisory (fcntl.flock LOCK_EX | LOCK_NB). Released when the
    process exits — no explicit unlock required since each rotation is
    its own fork-detached process.
    """
    import fcntl
    lock_path = LOG_DIR / f"rotation-{conversation_id}.lock"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except Exception as exc:
        _log(f"lock open failed sid={conversation_id}: {exc}")
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (OSError, BlockingIOError):
        os.close(fd)
        return None


_STAGED_HERE = False


def _stage_rotation_marker(
    conversation_id: str, *, client_type: str, client_ref: str, forced: bool
) -> None:
    """Tell the pane's fire hook a rotation is coming, before composing it.

    Terminal only: it is the only surface whose swap is driven by a
    UserPromptSubmit hook. A chat surface defers to ``send_message`` and has
    nothing to read a marker.
    """
    if os.environ.get("HIVE_SURFACE") != "terminal" or not client_ref:
        return
    try:
        import rotation_state
        rotation_state.stage_marker(
            conversation_id, client_type=client_type, client_ref=client_ref, forced=forced
        )
        global _STAGED_HERE
        _STAGED_HERE = True
        _log(f"STAGED sid={conversation_id} client_ref={client_ref} forced={forced}")
    except Exception as exc:
        # A missing marker costs a deferred rotation, not a broken one: the
        # summary is still composed and stored, and the next Stop over
        # threshold stages again.
        _log(f"stage marker failed sid={conversation_id}: {exc}")


def _settle_rotation_marker(conversation_id: str, *, ready: bool) -> None:
    """Promote the marker once the gateway holds the seed, or drop it."""
    if os.environ.get("HIVE_SURFACE") != "terminal":
        return
    try:
        import rotation_state
        if ready:
            rotation_state.mark_ready(conversation_id)
        else:
            rotation_state.clear_marker(conversation_id)
    except Exception as exc:
        _log(f"settle marker failed sid={conversation_id}: {exc}")


def _run(event: dict) -> None:
    """Compose a rotation, and never leave a marker half-staged.

    The marker goes down before any of the work, so every way out of the
    composition below — a missing ``mind_id``, a lucent write that failed, an
    Ollama timeout caught by ``main``'s blanket handler — is a way to leave
    it saying ``composing`` with nothing left running to promote it. The fire
    hook would then hold every subsequent message waiting for a summary that
    is never coming, and go on doing that for a day. A marker nobody is
    composing for is dropped here, whichever exit was taken.
    """
    conversation_id = event.get("session_id") or ""
    try:
        _compose_rotation(event)
    finally:
        if conversation_id:
            _drop_unsettled_marker(conversation_id)


def _drop_unsettled_marker(conversation_id: str) -> None:
    """Clear a marker this process staged and then failed to settle.

    Only one this process staged. ``_compose_rotation`` returns without
    staging anything on several paths — most often losing the re-entrancy
    lock to a rotation that is already composing — and this runs in a
    ``finally`` regardless. A loser that dropped the marker on its way out
    would be deleting the *winner's*, mid-composition: measured 16 times in
    one day, each one a full Ollama composition that armed a rotation the
    fire hook could no longer see, because the file it reads had been
    deleted seventeen seconds earlier by an unrelated process.
    """
    if not _STAGED_HERE:
        return
    if os.environ.get("HIVE_SURFACE") != "terminal":
        return
    try:
        import rotation_state
        marker = rotation_state.read_marker(conversation_id)
        if marker is not None and marker.get("state") == rotation_state.STATE_COMPOSING:
            rotation_state.clear_marker(conversation_id)
            _log(f"dropped unsettled marker sid={conversation_id} (composition ended without it)")
    except Exception as exc:
        _log(f"drop unsettled marker failed sid={conversation_id}: {exc}")


def _compose_rotation(event: dict) -> None:
    if os.environ.get("ROTATION_SPAWN"):
        return

    _load_env()
    _adopt_container_names()
    cfg = _cfg()

    conversation_id = event.get("session_id") or ""
    transcript_path_str = event.get("transcript_path") or ""
    if not conversation_id or not transcript_path_str:
        return
    transcript_path = Path(transcript_path_str)
    if not transcript_path.is_file():
        return
    _wait_for_reply(transcript_path, event)

    # A failed turn has no answer to ledger, but the sender watching this
    # session is owed a wake that says it died.
    _report_terminal_death(
        cfg,
        event,
        client_type=os.environ.get("SURFACE", ""),
        client_ref=os.environ.get("CLIENT_REF", ""),
        conversation_id=conversation_id,
    )

    # Every Stop, not just rotation-triggering ones — the terminal's raw
    # pty byte bridge never calls send_message(), so this is the only
    # place a terminal turn ever reaches the durable session_turns ledger.
    # Not a failed turn's: it has no reply, and its last two turns would
    # record the previous answer a second time.
    if os.environ.get("HIVE_SURFACE") == "terminal" and not _turn_failed(event):
        _record_terminal_turn(
            cfg,
            transcript_path,
            client_type=os.environ.get("SURFACE", ""),
            client_ref=os.environ.get("CLIENT_REF", ""),
            conversation_id=conversation_id,
        )

    assessment = _assess(cfg, event, transcript_path)
    if assessment is None:
        _log(f"skip: turn failed on context overflow sid={conversation_id} "
             "(the gateway rotates it and re-sends the message)")
        return
    est_tokens = assessment["tokens"]
    model_in_use = assessment["model"]
    spawn_model = _spawned_model_arg()
    threshold = assessment["threshold"]
    # Before the threshold gate on purpose: the dashboard needs the figure
    # while a conversation is filling, not only once it is full.
    _report_context(
        cfg,
        client_type=os.environ.get("SURFACE", ""),
        client_ref=os.environ.get("CLIENT_REF", ""),
        conversation_id=conversation_id,
        assessment=assessment,
    )
    if os.environ.get("CLIENT_REF") and not assessment["failed"]:
        _notice_missing_count(conversation_id=conversation_id, model=model_in_use,
                              measured=assessment)
    if not assessment["rotate"]:
        return

    # Second gate, and it belongs above the lock for the same reason the
    # threshold does: everything below is Ollama work, and a rotation the
    # gateway will refuse to arm is that work spent for nothing. Asking here
    # costs one local GET.
    if not _comms_has_active_session(
        cfg,
        client_type=os.environ.get("SURFACE", ""),
        client_ref=os.environ.get("CLIENT_REF", ""),
    ):
        _log(
            f"skip: gateway holds no active session sid={conversation_id} "
            f"client_ref={os.environ.get('CLIENT_REF', '')} (nothing composed)"
        )
        return

    # Re-entrancy guard. The threshold check above is cheap (a tail read),
    # so it's fine for every Stop to evaluate it. But
    # the real work below — full transcript read + 3+N Ollama calls,
    # 30-90 seconds — can't run concurrently with itself. Without this
    # lock, three Stop events in rapid succession trigger three
    # rotations against the same source sid (verified: 02:18:53,
    # 02:21:46, 02:21:56 against sid=c67616a9).
    lock_fd = _try_acquire_rotation_lock(conversation_id)
    if lock_fd is None:
        _log(f"skip: rotation already in flight for sid={conversation_id}")
        return

    # Stage the marker HERE — before the transcript read, before Ollama,
    # before anything that takes time. Everything below is 90 seconds to 3.5
    # minutes of work (measured, in rotation.log), and the pane's fire hook
    # reads this marker to decide whether the user's next message rotates.
    # Staging at the end of that window meant a user who replied promptly —
    # the normal case — replied into a conversation that was not yet pending
    # anything, and the rotation landed on some later message instead. The
    # fire hook waits out whatever composition time is left.
    _stage_rotation_marker(
        conversation_id,
        client_type=os.environ.get("SURFACE", ""),
        client_ref=os.environ.get("CLIENT_REF", ""),
        forced=bool(event.get("force")),
    )

    # Late-turn watermark. Recorded the instant real rotation work begins,
    # so any turn NS commits to session_turns after this point can be
    # fetched and merged before /clear — the lossless-handoff source of
    # truth. session_turns.created_at and time.time() are both unix epoch
    # seconds, so this compares directly against the ledger.
    rotation_started_at = time.time()

    # mind_server passes these in via subprocess env.
    mind_id = os.environ.get("MIND_ID", "")
    mind_name = os.environ.get("MIND_NAME", "")
    client_ref = os.environ.get("CLIENT_REF", "")
    surface = os.environ.get("SURFACE", "")
    surface_id = os.environ.get("SURFACE_ID", "")
    if not mind_id or not client_ref:
        _log(f"missing mind_id/client_ref in env (mind_id={bool(mind_id)} client_ref={bool(client_ref)})")
        return

    # Perf instrumentation — every Ollama call (and the quiescence wait)
    # gets timed individually. Lets us see post-hoc whether per-project
    # calls are cheap enough that parallelism would buy real wall-time,
    # or whether one stage is dominating and parallelism wouldn't matter.
    run_t0 = time.perf_counter()
    perf: dict[str, Any] = {
        "model": cfg["SUMMARY_MODEL"],
        "summariser_url": _summariser_base(cfg),
        "parallelism": int(os.environ.get("ROTATION_PROJECT_PARALLELISM", "1")),
        "harness_model_in_use": model_in_use,
        "rotation_threshold": threshold,
    }

    # The threshold check above reads only the reported usage of the last
    # completed assistant turn, so a still-growing file can't mislead it.
    # The transcript *content*
    # read below is what's race-sensitive: if Stop fires before the
    # assistant's post-tool continuation has flushed, the snapshot
    # truncates mid-turn. Wait for the file to settle before sampling.
    t0 = time.perf_counter()
    _wait_for_quiescence(transcript_path)
    perf["quiescence_wait_ms"] = int((time.perf_counter() - t0) * 1000)

    # B10: full-transcript map-reduce so the structured summary reflects
    # the whole session, not just the last ~60k chars. Falls through to a
    # single Ollama pass when the transcript already fits in the digest
    # budget (typical for sessions just past the threshold).
    full_transcript = _transcript_blob_full(transcript_path)
    perf["transcript_chars"] = len(full_transcript)
    chunk_perf: list[dict] = []
    t0 = time.perf_counter()
    digest = _reduce_transcript(cfg, full_transcript, perf=chunk_perf)
    perf["reduce_ms"] = int((time.perf_counter() - t0) * 1000)
    perf["chunk_summaries"] = chunk_perf
    perf["digest_chars"] = len(digest)
    _log(f"digest size={len(digest)} chars (from full={len(full_transcript)} chars)")

    # Note: last_turns is intentionally NOT captured here. The Ollama work
    # below can take 1-6 minutes (digest reduce + summary + discovery +
    # per-project details + state + project writes + claude_md audit), and
    # during that window the user can send new turns that grow the on-disk
    # transcript. If we snapshot last_turns now, those new turns are
    # silently dropped when /clear spawns the next session. Capture it
    # right before the carry-forward render instead, so the dialogue tail
    # reflects the actual transcript state at /clear time.

    t0 = time.perf_counter()
    summary = _summarise_structured(cfg, SUMMARY_PROMPT.format(transcript=digest), SUMMARY_SCHEMA)
    perf["summary_ms"] = int((time.perf_counter() - t0) * 1000)

    t0 = time.perf_counter()
    discovery = _summarise_structured(cfg, DISCOVERY_PROMPT.format(transcript=digest), DISCOVERY_SCHEMA)
    perf["discovery_ms"] = int((time.perf_counter() - t0) * 1000)

    project_stubs = (discovery or {}).get("projects") or []
    project_perf: list[dict] = []
    projects = _project_details(cfg, digest, project_stubs, perf=project_perf)
    perf["project_details"] = project_perf
    _log(f"discovered {len(project_stubs)} project(s), got details for {len(projects)}")

    # ▼▼▼ INSERTION POINT: agentic file-ref fill-in for empty current-state projects ▼▼▼
    #
    # Trigger: any project where active=True and file_refs is [] (or all
    # entries lack a path). These are current-state memories that point at
    # code, so empty file_refs is a real gap — the gpt-oss extraction above
    # only sees what's literally in the transcript. Active=False projects
    # are future-state by definition; empty file_refs is correct, skip them.
    #
    # This is NOT a structured-output call. It's a codebase crawl: grep,
    # read, follow references, return verified {path, line} pairs. Need a
    # coding agent with tool use. Two options, sketched here, neither wired
    # yet — sit on this until we see how many active projects come back with
    # empty file_refs in real rotations. If the number is small or the gap
    # doesn't matter in practice, this stays a no-op.
    #
    # OPTION 1 — spawn Codex CLI on local Ollama (gpt-oss:20b-32k)
    # ------------------------------------------------------------
    # Verified working transport — Bilby and Nagatha (upstream hive_mind)
    # run on it daily. In-process subprocess, no broker, no second mind.
    #
    # Shape:
    #   cmd = ["codex", "exec", "--json",
    #          "--dangerously-bypass-approvals-and-sandbox", "-"]
    #   stdin = (
    #       f"You are a coding agent. Repo root: {SKIPPY_ROOT}.\n"
    #       f"For the project below, find every file and line number in this\n"
    #       f"codebase that belongs to its implementation. Use grep/read to\n"
    #       f"verify each ref exists. Return ONLY a JSON object:\n"
    #       f'  {{"file_refs": [{{"path": "...", "line": 123}}, ...]}}\n\n'
    #       f"Project:\n{json.dumps(proj, indent=2)}"
    #   )
    #   proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True,
    #                         timeout=180, cwd=str(SKIPPY_ROOT))
    #   # Parse JSON event stream from stdout; pull the final agent_message
    #   # (item.completed with item.type=agent_message), json.loads its .text,
    #   # extract file_refs.
    #
    # See mind_templates/codex_cli_ollama.py for the event-loop shape
    # (thread.started / item.completed / turn.completed) — copy that stream
    # parser. Bypass flag means no permission prompts; the sandbox bypass is
    # safe here because rotation_check runs as Daniel anyway.
    #
    # OPTION 2 — dispatch the job to Bilby via the inter-mind broker
    # --------------------------------------------------------------
    # Same agentic capability as option 1, but Bilby is a fully-loaded
    # programmer mind running as a separate container with its own context
    # and tooling. Heavier: needs a broker round-trip, async polling.
    #
    # Shape (rough):
    #   conversation_id = uuid4().hex
    #   POST {COMMS_URL}/dispatch  with body:
    #     {"target_mind": "bilby",
    #      "conversation_id": conversation_id,
    #      "content": "Find file_refs for this project: {proj}",
    #      "client_ref": f"rotation-{conversation_id}"}
    #   # Then poll /broker/results/{conversation_id} until a result lands
    #   # (typical poll-task-result pattern). Time out after N seconds.
    #
    # Why we're not picking it for the first cut: latency (Bilby might be
    # idle, has to spin up), and we'd be coupling rotation completion to
    # another mind being alive. Option 1 keeps rotation_check self-contained.
    #
    # MERGE STEP (either option)
    # --------------------------
    #   for proj in projects:
    #       if not proj.get("active"): continue
    #       if proj.get("file_refs"): continue
    #       refs = _agentic_file_refs(full_transcript, proj)  # option 1 or 2
    #       if refs: proj["file_refs"] = refs
    #
    # Then fall through to _write_project_memories below, which renders
    # the now-populated file_refs into the lucent chunk.
    #
    # ▲▲▲ END INSERTION POINT ▲▲▲

    # Persist each project to lucent as a current-state (active=True) or
    # future-state (active=False) memory. Independent of the rotation-memory
    # carry-forward write below — different storage paths, different purposes.
    project_writes = _write_project_memories(cfg, projects=projects, mind_id=mind_id)
    perf["project_writes"] = project_writes
    _log(f"project memory writes: {project_writes}")

    t0 = time.perf_counter()
    state = _summarise_structured(cfg, STATE_PROMPT.format(transcript=digest), STATE_SCHEMA)
    perf["state_ms"] = int((time.perf_counter() - t0) * 1000)

    # Re-snapshot the dialogue tail after all Ollama work has completed.
    # The lock guard prevents concurrent rotations but does NOT prevent the
    # transcript from growing during this rotation's multi-minute Ollama
    # window. Any turns that landed in that window must be picked up here,
    # because the next Stop event (carrying their assistant response) is
    # blocked by our own lock and discarded. Re-quiesce first in case the
    # transcript is mid-write when we sample.
    t0 = time.perf_counter()
    _wait_for_quiescence(transcript_path)
    perf["tail_quiescence_wait_ms"] = int((time.perf_counter() - t0) * 1000)
    last_turns = _read_turns(transcript_path, n=6,
                             max_bytes=CARRY_FORWARD_TURNS_MAX_BYTES)
    perf["last_turns_count"] = len(last_turns)

    # Late-turn handoff. The transcript tail above is verbatim but
    # timing-dependent; the durable session_turns ledger is the merge
    # source of truth. Fetch everything committed after the watermark,
    # carry any unanswered user turn forward as a pending continuation,
    # and fold a cheap delta over the late turns into the structured
    # state so next_step / in-flight / decisions / files reflect them
    # instead of only living in the dialogue tail.
    late_turns = _fetch_late_turns(
        cfg, surface=surface, client_ref=client_ref, since=rotation_started_at
    )
    perf["late_turns_count"] = len(late_turns)
    continuation = _unanswered_user_turns(late_turns)
    perf["continuation_count"] = len(continuation)
    if late_turns:
        t0 = time.perf_counter()
        late_delta = _late_delta_refresh(cfg, late_turns)
        perf["late_delta_ms"] = int((time.perf_counter() - t0) * 1000)
        if late_delta:
            state = _merge_state_delta(state, late_delta)
            perf["late_delta"] = late_delta

    perf["total_ms"] = int((time.perf_counter() - run_t0) * 1000)

    carry_forward = _cap_carry_forward(_format_carry_forward(
        summary=summary, projects=projects, state=state, last_turns=last_turns,
    ))
    perf["carry_forward_bytes"] = len(carry_forward.encode("utf-8"))

    body: dict[str, Any] = {
        "written_at": _now_iso(),
        # carry_forward is what bootstrap_loader prefers when wrapping the
        # <session-memory> block — pre-rendered text the model reads as
        # prose, not JSON. Structured fields below kept for analytics /
        # debugging / reprocessing.
        "carry_forward": carry_forward,
        "summary": (summary or {}).get("summary"),
        "projects": projects,
        "files_edited": (state or {}).get("files_edited", []),
        "recent_edits": (state or {}).get("recent_edits", []),
        "in_flight_work": (state or {}).get("in_flight_work", []),
        "decisions_made": (state or {}).get("decisions_made", []),
        "open_questions": (state or {}).get("open_questions", []),
        "next_step": (state or {}).get("next_step"),
        "last_turns": last_turns,
        # Unanswered user turns accepted after the rotation watermark.
        # bootstrap_loader renders these as a <pending-continuation> block
        # for the next session — single source, never duplicated into
        # carry_forward above.
        "continuation": continuation,
        "rotation_started_at": rotation_started_at,
        "perf": perf,
    }

    if not _write_rotation_memory(cfg, session_id=conversation_id, mind_id=mind_id, client_ref=client_ref, body=body):
        _log(f"FAIL rotation-memory write sid={conversation_id} client_ref={client_ref}")
        return

    # Audit CLAUDE.md against the live filesystem + rotation summary. Runs
    # AFTER the carry-forward is safely persisted, BEFORE /clear triggers
    # the new session spawn — so the new boot reads a fresh CLAUDE.md if a
    # rewrite lands. Wrapped: failure here never aborts rotation.
    try:
        audit_t0 = time.perf_counter()
        audit_result = _audit_claude_md(
            skippy_root=SKIPPY_ROOT,
            summary=summary,
            state=state,
            projects=projects,
            last_turns=last_turns,
        )
        audit_result["wall_ms"] = int((time.perf_counter() - audit_t0) * 1000)
        perf["claude_md_audit"] = audit_result
        _log(f"claude_md audit verdict={audit_result.get('verdict')} wall_ms={audit_result.get('wall_ms')}")
    except Exception as exc:
        _log(f"claude_md audit ERROR: {exc}")
        perf["claude_md_audit"] = {"verdict": "exception", "error": str(exc)}

    if surface and client_ref:
        ok, info, rotated_to = _comms_arm_rotation(
            cfg, client_type=surface, client_ref=client_ref,
            conversation_id=conversation_id,
            started_at=_transcript_started_at(transcript_path),
        )
        if not ok:
            # Nothing is staged on the gateway, so the pane must not think a
            # rotation is pending — the fire hook would wait out the compose
            # window on every typed turn and then fire against no seed.
            _settle_rotation_marker(conversation_id, ready=False)
            _log(f"FAIL arm-rotation sid={conversation_id} client_ref={client_ref} info={info}")
            return
        _settle_rotation_marker(conversation_id, ready=True)
        outcome = (
            f"ROTATED old_session={info} new_session={rotated_to}" if rotated_to
            else f"ARMED armed_session={info} (swap on next user turn)"
        )
        _log(f"{outcome} sid={conversation_id} client_ref={client_ref} est_tokens={est_tokens} model={model_in_use} spawn_model={spawn_model or '-'} threshold={threshold}")
    else:
        _log(f"WROTE rotation-memory sid={conversation_id} client_ref={client_ref} (no arm: surface/client_ref missing)")


def _read_event() -> dict:
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def main() -> None:
    event = _read_event()
    if not event.get("session_id") or not event.get("transcript_path"):
        return

    # Before the fork, while this process is still a descendant of the
    # harness. After setsid there is no ppid chain left to walk.
    _spawned_model_arg()

    try:
        pid = os.fork()
    except OSError:
        return
    if pid > 0:
        return  # parent

    # Detached child
    try:
        os.setsid()
    except Exception:
        pass
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            try:
                os.dup2(devnull, fd)
            except Exception:
                pass
    except Exception:
        pass

    try:
        _run(event)
    except Exception:
        try:
            import traceback
            log_dir = SKIPPY_ROOT / "data" / "auto-remember"
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "rotation.log", "a") as f:
                ts = _now_iso()
                f.write(f"[{ts}] HOOK EXCEPTION\n{traceback.format_exc()}\n")
        except Exception:
            pass
    os._exit(0)


if __name__ == "__main__":
    main()
