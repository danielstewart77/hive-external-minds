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

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dsh_transcript  # noqa: E402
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


# ---------------------------------------------------------------------------
# Config (read after _load_env)
# ---------------------------------------------------------------------------

#: Present in every Docker container and nowhere else.
_DOCKERENV = Path("/.dockerenv")


def _cfg() -> dict[str, Any]:
    return {
        "SUMMARY_MODEL": os.environ.get("OLLAMA_ROTATION_MODEL", "gpt-oss:20b-32k"),
        "COMMS_URL": os.environ.get("COMMS_URL", "http://127.0.0.1:8426"),
        "COMMS_BEARER": _mind_key() or os.environ.get("COMMS_BEARER_TOKEN", ""),
        "LUCENT_URL": os.environ.get("LUCENT_URL_SELF", "http://127.0.0.1:8425"),
        "LUCENT_BEARER": _mind_key() or os.environ.get("LUCENT_BEARER_TOKEN", ""),
        # Ceiling for a Claude model on the claude harness whose process is
        # not actually holding the 1M window (no [1m] pin, or a mid-session
        # model switch that dropped it). The real window there is 200k, and
        # rotation needs headroom to compose its carry-forward before the
        # harness starts refusing turns. No other harness pins a window.
        "THRESHOLD_NO_1M": int(os.environ.get("ROTATION_TOKEN_THRESHOLD_NO_1M", "140000")),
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

#: The kinds of figure that measure a conversation. "none" is the harness
#: saying it had neither, which is not a size.
_MEASURED_KINDS = ("usage", "estimated")

#: dsh's code for a turn refused because the conversation no longer fits. Such
#: a turn is the overflow path's to recover, not this check's to arm.
CONTEXT_WINDOW_EXCEEDED = "CONTEXT_WINDOW_EXCEEDED"

#: "Not assessed yet", told apart from an assessment that found nothing.
_UNASSESSED: dict = {}


def _entries(transcript_path: Path) -> list[dict]:
    """Every entry in the translated transcript, in order."""
    try:
        raw = transcript_path.read_text(errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _usage_total(entry: dict) -> int:
    usage = (entry.get("message") or {}).get("usage") or {}
    return sum(int(usage.get(k) or 0) for k in _USAGE_FIELDS)


def _counted(figure: object) -> int:
    """The token count a context figure carries, or 0 when it carries none.

    Zero is not a count. A provider that reports nothing reports zeros, and a
    zero read as a size is a conversation that never rotates.
    """
    if not isinstance(figure, dict) or figure.get("kind") not in _MEASURED_KINDS:
        return 0
    try:
        tokens = int(figure.get("tokens") or 0)
    except (TypeError, ValueError):
        return 0
    return tokens if tokens > 0 else 0


def _added_chars(entries: list[dict]) -> int:
    """How much content these entries put into the context, in characters."""
    total = 0
    for entry in entries:
        content = (entry.get("message") or {}).get("content")
        if content:
            total += len(json.dumps(content)) if not isinstance(content, str) else len(content)
    return total


def _measure(event: dict, transcript_path: Path, chars_per_token: int) -> dict:
    """How big the conversation is after this turn, and on which model.

    The size is the turn's last model request: its input, cache reads and
    cache writes, plus its output. In order of trust:

    * the figure the harness hands this hook for the turn (``context`` on the
      Stop payload), when it is a count or the harness's own estimate;
    * the same figure as the harness logged it for this turn;
    * the usage on this turn's final model call;
    * after a failed turn only, the last real count in the conversation plus
      an estimate of everything added since — a failed call reports nothing,
      and the content it was refused over is still in the conversation.

    A count from an earlier turn is not a count for this one: a model that
    reports zeros would otherwise be measured forever at the size the
    conversation had on whichever model last reported. Neither is a zero.

    Returns ``{"tokens", "kind", "model"}``; ``model`` is the model the turn
    ran on, as the turn itself records it, which is what its window is looked
    up by. A turn nobody could measure has ``tokens`` None and kind "none".
    """
    failed = _turn_failed(event)
    given = event.get("context") if isinstance(event.get("context"), dict) else {}
    given_model = str(given.get("model") or "")
    if _counted(given):
        return {"tokens": _counted(given), "kind": given["kind"], "model": given_model}

    entries = _entries(transcript_path)
    start = 0
    for i in range(len(entries) - 1, -1, -1):
        if entries[i].get("type") == "turn_start":
            start = i + 1
            break
    this_turn = entries[start:]
    turn_model = given_model
    for entry in reversed(this_turn):
        if not turn_model and entry.get("type") == "assistant":
            turn_model = str((entry.get("message") or {}).get("model") or "")
        if not turn_model and entry.get("type") == "context":
            turn_model = str(entry["context"].get("model") or "")
    if not turn_model:
        turn_model = _detect_model(transcript_path)

    for entry in reversed(this_turn):
        if entry.get("type") == "context":
            if _counted(entry["context"]):
                return {"tokens": _counted(entry["context"]),
                        "kind": entry["context"]["kind"], "model": turn_model}
            break

    final_call = next(
        (e for e in reversed(this_turn)
         if e.get("type") == "assistant" and "usage" in (e.get("message") or {})),
        None,
    )
    if final_call is not None and _usage_total(final_call):
        return {"tokens": _usage_total(final_call), "kind": "usage", "model": turn_model}

    unmeasured = {"tokens": None, "kind": "none", "model": turn_model}
    if not failed:
        return unmeasured
    for i in range(len(entries) - 1, -1, -1):
        entry = entries[i]
        if entry.get("isCompactSummary"):
            # A compaction is a hard floor: everything from it forward is the
            # whole window, and the counts before it describe a conversation
            # that no longer exists.
            return {"tokens": _added_chars(entries[i:]) // chars_per_token,
                    "kind": "estimated", "model": turn_model}
        anchor = 0
        if entry.get("type") == "context":
            anchor = _counted(entry["context"])
        elif entry.get("type") == "assistant":
            anchor = _usage_total(entry)
        if anchor:
            added = _added_chars(entries[i + 1:]) // chars_per_token
            return {"tokens": anchor + added, "kind": "estimated", "model": turn_model}
    return unmeasured


def _has_images(transcript_path: Path) -> bool:
    """Whether the conversation holds a picture anywhere a model will read it.

    A text-only model it is switched to cannot, so the gateway needs to know
    before it resumes one onto such a model. Searched through tool results as
    well as user messages: a screenshot tool's output is a picture too.
    """
    def _walk(node: object) -> bool:
        if isinstance(node, dict):
            if node.get("type") == "image":
                return True
            return any(_walk(v) for v in node.values())
        if isinstance(node, list):
            return any(_walk(v) for v in node)
        return False

    return any(_walk((e.get("message") or {}).get("content"))
               for e in _entries(transcript_path) if e.get("type") == "user")


def _detect_model(transcript_path: Path) -> str:
    """Last assistant-reported ``message.model`` in the transcript tail.

    Every assistant entry the harness writes carries this field (e.g.
    ``claude-sonnet-5``, ``claude-opus-5[1m]``) — cheap to read from the
    tail, no separate API call needed. Empty string when nothing is found.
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
            if model:
                return model
        if window >= size:
            break
    return ""


_SPAWN_MODEL_ARG: str | None = None


def _spawned_model_arg() -> str:
    """The ``--model`` value the harness process was actually spawned with.

    A Stop hook runs as a descendant of that process, so walking the ppid
    chain finds it. This matters on the claude harness because the ``[1m]``
    window pin is part of the spawn argument, and nothing in the transcript
    records it: an in-session ``/model opus`` on a process spawned as
    ``sonnet[1m]`` reports ``claude-opus-5`` on every later turn while
    quietly dropping the extended window back to 200k. Returns "" when the
    chain yields nothing (non-Linux, or a harness invoked without --model).

    Answered once and remembered, because ``main`` detaches this hook with
    ``setsid`` before any of the work below runs. An orphan's ppid is 1, the
    walk terminates immediately, and the answer is "" — for every Stop. So the
    probe runs before the fork and the child inherits it.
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


def _is_claude_model(model: str) -> bool:
    m = (model or "").lower()
    return m.startswith("claude") or any(n in m for n in ("opus", "fable", "sonnet", "haiku"))


def _harness() -> str:
    """The harness this turn ran on, bare: the one whose listing sizes it.

    The mind server names it for every process it spawns; a process it did
    not name is this hook's own harness, which runs it.
    """
    name = os.environ.get("HIVE_HARNESS", "").strip() or "dsh"
    return name[: -len("_cli")] if name.endswith("_cli") else name


def _spawned_threshold() -> int | None:
    """The rotation threshold the mind server spawned this process with, or None.

    The share of a window a conversation fills before rotating belongs to the
    model, and the inference proxy's row for that model is the only place it
    is declared. The mind server reads it there with the window and hands this
    process the product as ``HIVE_ROTATION_THRESHOLD_TOKENS``. Absent when the
    proxy declared no window or no share for the model: then there is no
    threshold, and none is guessed.
    """
    try:
        threshold = int(os.environ.get("HIVE_ROTATION_THRESHOLD_TOKENS", "").strip())
    except ValueError:
        return None
    return threshold if threshold > 0 else None


_PROXY_URL_VARS = ("INFERENCE_PROXY_URL", "DSH_PROXY_BASE_URL", "OPENAI_BASE_URL",
                   "ANTHROPIC_BASE_URL")
_PROXY_KEY_VARS = ("MIND_KEY", "MIND_PROXY_KEY", "HIVE_PROXY_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def _first_env(names: tuple[str, ...]) -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _model_window(model: str, harness: str) -> int | None:
    """The window the inference proxy declares for this model on this harness.

    Asked of the proxy every time, with this mind's own key, because the
    proxy is the only thing that knows it — not the spawn environment, which
    names the model the process started on rather than the one an in-pane
    switch moved it to, and not runtime.yaml, which names the default model's.
    A failed lookup is None and nothing remembers it, so the next turn asks
    again rather than living with a miss.
    """
    base = _first_env(_PROXY_URL_VARS).rstrip("/")
    key = _mind_key() or _first_env(_PROXY_KEY_VARS)
    if not base or not key or not model:
        return None
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    query = urllib.parse.urlencode({"harness": harness})
    req = urllib.request.Request(
        f"{base}/v1/models?{query}", headers={"Authorization": f"Bearer {key}"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            listing = json.loads(resp.read().decode())
    except Exception as exc:
        _log(f"model listing failed ({exc}); window unknown for {model}")
        return None
    for row in (listing or {}).get("data") or []:
        if isinstance(row, dict) and row.get("id") == model:
            window = row.get("context_window")
            return window if isinstance(window, int) and window > 0 else None
    return None


def _threshold_for_model(
    cfg: dict, model: str, spawn_arg: str | None = None, *,
    window: int | None = None, harness: str | None = None,
) -> int | None:
    """The rotation threshold for the model this turn ran on, or None.

    The threshold the process was spawned with: the model's own share of its
    own window, both as the proxy declares them. None when the proxy declared
    no window or no share for it: a guessed threshold either never fires or
    fires on every turn — except on the claude harness, where a Claude model's ceiling
    without the ``[1m]`` pin is known. ``window`` is the turn's model's as the
    proxy lists it now; a model nobody has measured has no threshold either.

    One cap, and only where it is true: a Claude model on the claude harness
    whose process was not spawned with ``[1m]`` is really holding 200k
    whatever its nominal window, so its threshold is capped at
    ``THRESHOLD_NO_1M``. No other harness pins a window.
    """
    harness = harness or _harness()
    if window is None:
        window = _model_window(model, harness)
    claude_on_claude = harness == "claude" and _is_claude_model(model)
    threshold = _spawned_threshold() if window else None
    if threshold is None:
        # No window or no share, no threshold: a guessed one rotates a
        # conversation at room it may not have. Except a Claude model on the
        # claude harness, whose ceiling without the [1m] pin is known.
        return cfg["THRESHOLD_NO_1M"] if claude_on_claude else None
    if claude_on_claude:
        if spawn_arg is None:
            spawn_arg = _spawned_model_arg()
        if "[1m]" not in spawn_arg:
            threshold = min(threshold, cfg["THRESHOLD_NO_1M"])
    return threshold


def _notify(message: str) -> bool:
    """Tell Daniel through the mind's own notify tool. True when it went."""
    root = Path(os.environ.get("HIVE_PROJECT_DIR")
                or ("/usr/src/app" if _DOCKERENV.exists()
                    else "~/Storage/hive-edge-mind-skippy")).expanduser()
    tool = root / "tools" / "stateless" / "notify" / "notify.py"
    mind = os.environ.get("MIND_NAME") or "mind"
    try:
        done = subprocess.run(
            [sys.executable, str(tool), "send", "--message", f"[{mind}] {message}",
             "--channels", "telegram"],
            capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"notify failed: {exc}")
        return False
    return done.returncode == 0


def _unmeasured_path(conversation_id: str) -> Path:
    return LOG_DIR / "unmeasured" / f"{conversation_id}.json"


def _notice_unmeasured(conversation_id: str, model: str) -> None:
    """Tell Daniel a turn ended with no size, once per conversation per model.

    Once, because a model that reports nothing reports nothing on every turn,
    and a notice per turn is noise he learns to ignore. Per model, because a
    switch to another model that cannot be measured is a new fact. Recorded
    only once the notice went, so a notify that failed is tried again.
    """
    path = _unmeasured_path(conversation_id)
    try:
        told = set(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        told = set()
    if model in told:
        return
    if not _notify(
        f"Conversation {conversation_id[:8]} on {model or 'an unknown model'} finished a turn "
        "with no size: the provider sent no token count and the harness gave no "
        "estimate. It cannot rotate until one arrives."
    ):
        return
    told.add(model)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(told)))
    except OSError as exc:
        _log(f"could not record unmeasured notice sid={conversation_id}: {exc}")


def _rearm_unmeasured(conversation_id: str) -> None:
    """A real count arrived: the next turn with none is news again."""
    try:
        _unmeasured_path(conversation_id).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        _log(f"could not re-arm unmeasured notice sid={conversation_id}: {exc}")


def _read_turns(transcript_path: Path, n: int | None = None) -> list[dict]:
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
    return turns[-n:] if n else turns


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
            # Both names mark "a run the machinery started": the after-turn save
            # and the notes module skip ROTATION_SPAWN, the older programs skip
            # HIVEMIND_GROUP_SESSION.
            env={**os.environ, "HIVEMIND_GROUP_SESSION": "1", "ROTATION_SPAWN": "1"},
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
        "rotated by this mind's rotation pipeline. You are the same mind "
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
    for entry in _entries(transcript_path)[:50]:
        stamp = entry.get("timestamp")
        if isinstance(stamp, (int, float)) and stamp > 0:
            return float(stamp)
        if isinstance(stamp, str) and stamp:
            try:
                return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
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
        # When that conversation began, so an arm for one a rotation has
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
                    conversation_id: str, measured: dict, threshold: int | None,
                    window: int | None, has_images: bool) -> None:
    """Tell the gateway how full this conversation is, every Stop.

    The dashboard draws a conversation against its rotation point, and this
    is the only process that can measure either. Every figure the threshold
    was computed from travels with it — the window it was a share of and the
    model that window belongs to — so what the dashboard shows is what this
    check decided on. ``kind`` says whether the size is the provider's count
    or an estimate, and ``conversation_id`` names the conversation measured,
    so a report that lands after a rotation replaced it can be dropped.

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
        "tokens": int(measured["tokens"]),
        "kind": measured["kind"],
        "model": measured["model"],
        "has_images": bool(has_images),
        # The surface measured: a pane's harness ("terminal") and a chat
        # process ship different prompts, so the gateway learns each one's
        # overhead only from a report of the surface it opened.
        "surface": os.environ.get("HIVE_SURFACE") or None,
    }
    # An unknown window is left out, never sent as zero: zero reads as a
    # window with no room in it, and the threshold derived from none is none.
    if window:
        body["window"] = int(window)
    if threshold is not None:
        body["threshold"] = int(threshold)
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
    if event.get("error_code") == CONTEXT_WINDOW_EXCEEDED:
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


def _run(event: dict, assessed: dict | None = _UNASSESSED) -> None:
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
        _compose_rotation(event, assessed)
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


def _turn_failed(event: dict) -> bool:
    """A Stop for a turn that failed, as the harness or the adapter says."""
    return (event.get("stop_reason") == "error"
            or event.get("hook_event_name") == "StopFailure")


def _goal_run(event: dict) -> bool:
    """Whether this Stop ends a round of a goal-driven dispatch.

    Only there does the harness act on this hook's answer: it ends the goal
    run after the round, and the gateway carries the goal onto a fresh
    conversation. Anywhere else the turn is already over.
    """
    return os.environ.get("HIVE_GOAL_RUN") == "1" or bool(event.get("goal"))


def _assess(event: dict) -> dict | None:
    """Measure this turn, report it, and decide whether it rotates.

    Returns what was decided — the measurement, the window and threshold it
    was held against, and the verdict — or None when there is nothing to
    decide on: no conversation, nothing measured, or no threshold known for the
    model.

    A turn that failed because the conversation no longer fits is reported
    and never armed here. The overflow path rotates it and re-sends the
    message; a second rotation composed from this side would race it.
    """
    # A delegate's turn is not this mind's to rotate. dsh fires every hook for a
    # delegate with the mind's environment, so without this a large delegate log
    # would compose a handover and arm a rotation of the mind's live
    # conversation. Only a header that says so counts: an unreadable or missing
    # log is the mind's, so its own rotation never stops on it.
    _raw = str(event.get("transcript_path") or "")
    _reader = getattr(dsh_transcript, "session_header", None)
    _lines = getattr(dsh_transcript, "read_log_lines", None)
    if _raw and _reader and _lines:
        try:
            _header = _reader(_lines(Path(_raw)))
        except Exception as exc:  # an unreadable log is the mind's own, and said
            _log(f"could not tell whose turn this was ({type(exc).__name__}); "
                 "judged as the mind's")
            _header = {}
        if _header.get("origin") == "subagent" or _header.get("parentSession"):
            _log(f"skip delegate turn sid={event.get('session_id')}")
            return None
    elif _raw:
        _log("the transcript reader beside this hook cannot tell a delegate's turn "
             "from the mind's (install the current dsh_transcript.py); judged as the mind's")
    if os.environ.get("HIVEMIND_GROUP_SESSION") or os.environ.get("ROTATION_SPAWN"):
        return None

    _load_env()
    cfg = _cfg()

    conversation_id = event.get("session_id") or ""
    transcript_path_str = str(dsh_transcript.resolve(event) or "")
    if not transcript_path_str and conversation_id:
        # A conversation whose size cannot be measured is never rotated on size.
        # The reader says why (where it looked); the mind is told in its next
        # message, and the log keeps the line for the operator.
        problem = getattr(dsh_transcript, "LAST_PROBLEM", "")
        if problem:
            _log(f"the log could not be read sid={conversation_id}: {problem}")
            _note_failed_save("the size check of this conversation",
                              f"size not measured, record unreadable: {problem}")
    if not conversation_id or not transcript_path_str:
        return None
    transcript_path = Path(transcript_path_str)
    if not transcript_path.is_file():
        return None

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
    # Not a failed one: it has no answer to ledger, and the overflow path
    # re-sends its message.
    if os.environ.get("HIVE_SURFACE") == "terminal" and not _turn_failed(event):
        _record_terminal_turn(
            cfg,
            transcript_path,
            client_type=os.environ.get("SURFACE", ""),
            client_ref=os.environ.get("CLIENT_REF", ""),
            conversation_id=conversation_id,
        )

    measured = _measure(event, transcript_path, cfg["CHARS_PER_TOKEN"])
    if measured["tokens"] is None:
        # Neither a count nor an estimate. Rotating on a guess ejects a
        # conversation that may be nearly empty, and skipping in silence
        # leaves one that cannot rotate filling until it overflows — so
        # Daniel is told.
        _log(f"no size for sid={conversation_id} model={measured['model'] or '-'}; not rotating")
        _notice_unmeasured(conversation_id, measured["model"])
        return None
    _rearm_unmeasured(conversation_id)

    harness = _harness()
    window = _model_window(measured["model"], harness)
    spawn_model = _spawned_model_arg()
    threshold = _threshold_for_model(
        cfg, measured["model"], spawn_model, window=window, harness=harness)
    # Before the threshold gate on purpose: the dashboard needs the figure
    # while a conversation is filling, not only once it is full.
    _report_context(
        cfg,
        client_type=os.environ.get("SURFACE", ""),
        client_ref=os.environ.get("CLIENT_REF", ""),
        conversation_id=conversation_id,
        measured=measured,
        threshold=threshold,
        window=window,
        has_images=_has_images(transcript_path),
    )
    if threshold is None:
        _log(f"no threshold known for model={measured['model'] or '-'} harness={harness} "
             f"window={window or '-'}; tokens={measured['tokens']} not checked")
        return None
    overflowed = event.get("error_code") == CONTEXT_WINDOW_EXCEEDED
    if overflowed:
        _log(f"skip: sid={conversation_id} overflowed; the overflow path rotates it")
    rotate = not overflowed and (bool(event.get("force")) or measured["tokens"] >= threshold)
    return {
        "cfg": cfg,
        "conversation_id": conversation_id,
        "transcript_path": transcript_path,
        "measured": measured,
        "window": window,
        "threshold": threshold,
        "spawn_model": spawn_model,
        "rotate": rotate,
    }


def _hook_output(event: dict, assessed: dict | None) -> dict:
    """What this hook writes on stdout for the harness to read.

    ``rotate`` asks dsh to end a goal run after this round rather than start
    another on a conversation that is already over its threshold. Outside a
    goal run there is no next round to stop, and nothing is written.
    """
    if _goal_run(event) and assessed is not None and assessed["rotate"]:
        return {"rotate": True}
    return {}


def _compose_rotation(event: dict, assessed: dict | None = _UNASSESSED) -> None:
    if assessed is _UNASSESSED:
        assessed = _assess(event)
    if assessed is None or not assessed["rotate"]:
        return
    cfg = assessed["cfg"]
    conversation_id = assessed["conversation_id"]
    transcript_path = assessed["transcript_path"]
    est_tokens = assessed["measured"]["tokens"]
    model_in_use = assessed["measured"]["model"]
    spawn_model = assessed["spawn_model"]
    threshold = assessed["threshold"]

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
    client_ref = os.environ.get("CLIENT_REF", "")
    surface = os.environ.get("SURFACE", "")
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
    last_turns = _read_turns(transcript_path, n=6)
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

    carry_forward = _format_carry_forward(
        summary=summary, projects=projects, state=state, last_turns=last_turns,
    )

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
            conversation_id=conversation_id, started_at=_transcript_started_at(transcript_path),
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

    # A goal round waits on this answer, so it is decided before the fork:
    # the harness reads stdout, and a detached child has none to write to.
    # Every other Stop is answered instantly and decided in the background.
    assessed: dict | None = _UNASSESSED
    if _goal_run(event):
        try:
            assessed = _assess(event)
        except Exception as exc:
            _log(f"goal-round assessment failed: {exc}")
            assessed = None
        output = _hook_output(event, assessed)
        if output:
            sys.stdout.write(json.dumps(output) + "\n")
            sys.stdout.flush()
            # dsh ends the run and the gateway rotates it, carrying the goal
            # onto a fresh conversation. Composing a rotation here as well
            # would be minutes of Ollama for a second, competing one.
            return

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
        _run(event, assessed)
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
