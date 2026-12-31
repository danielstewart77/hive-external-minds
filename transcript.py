"""A conversation's history as plain text, whichever harness wrote it.

A harness switch hands the conversation to a different CLI, and the incoming
one cannot read the outgoing one's session format — nor should it: a
transcript replayed natively is a transcript re-executed, and nothing in a
handover may run again. So the history is rendered to prose with the tool
traffic left in as text, and delivered as the new harness's opening user turn
on the same carry-forward path a rotation already uses.

One reader per harness, because each writes its own schema to its own place:

* claude — ``<config>/projects/<slug>/<sid>.jsonl``, one entry per content
  block. Read through ``pty_voice.activity_blocks``, which already turns an
  entry into typed blocks for the terminal's voice and activity feed.
* codex — a rollout under ``$CODEX_HOME/sessions/YYYY/MM/DD/``, named for the
  thread codex minted. Only ``response_item`` lines are the conversation;
  ``event_msg`` lines mirror them for the UI and would double every reply.
* dsh — ``$DSH_HOME/sessions/<project-key>/<conversation>/session.jsonl``,
  usually Zstandard-compressed as a concatenation of frames whose last is left
  open while the conversation runs. The harness ships a reader that knows the
  container's mechanics, and this shells to it rather than reimplementing
  them.

And one renderer: prose and every tool call whole, each tool result cut to
its first lines and marked trimmed, the rotation summary whole in front, and
the oldest transcript dropped first until the whole fits the byte budget.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pty_voice

HARNESSES = ("claude", "codex", "dsh")

#: The ceiling on any handover, whatever the window. The text reaches a pane
#: as one argv entry, which Linux caps at 128 KiB, and the margin under that
#: is what ``_capped_seed`` in each template already trims to.
MAX_HANDOVER_BYTES = 120_000

#: How much of a tool result survives: its first lines, and no more than this
#: many bytes of them. A result can be a whole file, or one line holding a
#: whole JSON document; what the incoming harness needs is that the call
#: happened and how it began, and it can make the call itself for the rest.
RESULT_LINES = 3
RESULT_BYTES = 800

#: Bytes per token, for sizing against a window measured in tokens. Generous
#: on purpose: an estimate that undercounts overfills the window it was sized
#: for.
BYTES_PER_TOKEN = 4

#: The harness's own log reader, which owns the frame container's mechanics.
DEFAULT_READ_LOG_CLI = "/opt/dsh/packages/session/session-persistence-jsonl/lib/read-log-cli.js"

#: A read of a multi-megabyte log through a node process.
READ_TIMEOUT_SECONDS = 30

_ROLLOUT_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.IGNORECASE,
)

#: One path segment of a dsh session artifact: everything outside this set is
#: escaped as ``~XXXX``.
_SAFE_SEGMENT_CHAR = re.compile(r"[A-Za-z0-9._-]")


class UnreadableTranscript(RuntimeError):
    """The conversation's log is absent, or present and undecodable."""


def budget_bytes(context_window: int | None) -> int:
    """How many bytes a handover may take on a model with this window.

    Half the window, estimated at four bytes a token, so the conversation the
    handover opens has room to continue — and never more than the hard
    ceiling. A window nobody has declared gets the ceiling alone.
    """
    if not context_window or context_window <= 0:
        return MAX_HANDOVER_BYTES
    return min(MAX_HANDOVER_BYTES, context_window * BYTES_PER_TOKEN // 2)


# ---------------------------------------------------------------------------
# Where each harness keeps a conversation
# ---------------------------------------------------------------------------

def claude_path(conversation_id: str, project_dir: Path) -> Path:
    return pty_voice.transcript_path(conversation_id, project_dir)


def codex_home(mind_name: str = "", project_dir: Path | None = None) -> Path | None:
    """This mind's own CODEX_HOME, or None. Never the host user's ~/.codex: a
    mind reading another install's rollouts would hand over a stranger's
    conversation.

    Declared by the ``CODEX_HOME`` environment variable, or present as the
    mind's own ``minds/<name>/.codex`` directory. Nothing here creates one.
    """
    declared = os.environ.get("CODEX_HOME", "").strip()
    if declared:
        return Path(declared)
    root = project_dir or Path(__file__).resolve().parent
    own = root / "minds" / (mind_name or os.environ.get("MIND_NAME") or "mind") / ".codex"
    return own if own.is_dir() else None


def codex_path(thread_id: str, home: Path | None = None) -> Path | None:
    """The rollout codex wrote for this thread, or None if there is none.

    Codex files a rollout by the date the thread started and names it for the
    thread, so the thread id is the only key and the search is by name.
    """
    home = home or codex_home()
    if not thread_id or home is None:
        return None
    sessions = home / "sessions"
    try:
        for path in sessions.rglob(f"*{thread_id}.jsonl"):
            match = _ROLLOUT_UUID_RE.search(path.name)
            if match and match.group(1).lower() == thread_id.lower():
                return path
    except OSError:
        return None
    return None


def dsh_home(mind_name: str = "", project_dir: Path | None = None,
             runtime: dict | None = None) -> Path:
    """DSH_HOME: dsh's profiles, sessions and credentials all live under it."""
    explicit = os.environ.get("DSH_HOME") or str((runtime or {}).get("runtime_config_dir") or "")
    if explicit:
        return Path(explicit)
    root = project_dir or Path(__file__).resolve().parent
    return root / "minds" / (mind_name or os.environ.get("MIND_NAME") or "mind") / ".dsh"


def dsh_home_declared(mind_name: str = "", project_dir: Path | None = None,
                      runtime: dict | None = None) -> bool:
    """Whether this mind has a dsh home of its own.

    ``DSH_HOME`` set, runtime.yaml's ``runtime_config_dir`` naming one, or the
    mind's ``minds/<name>/.dsh`` already there. The adapter never creates the
    default, so an install that set none of these has no dsh.
    """
    if os.environ.get("DSH_HOME") or str((runtime or {}).get("runtime_config_dir") or ""):
        return True
    return dsh_home(mind_name, project_dir, runtime).is_dir()


def _utf16_units(raw: str) -> list[int]:
    """The string as UTF-16 code units, which is what JavaScript iterates.

    ``charCodeAt`` walks code units, so an astral character is two escapes
    and not one; a loop over Python characters would spell the same id
    differently and look in a directory dsh never wrote.
    """
    encoded = raw.encode("utf-16-le", errors="surrogatepass")
    return [encoded[i] | (encoded[i + 1] << 8) for i in range(0, len(encoded), 2)]


def dsh_encode_segment(raw: str) -> str:
    """One session id, encoded the way dsh's JSONL backend files it.

    Safe characters pass through; everything else — ``~`` included, so the
    escape is injective — becomes ``~`` and four uppercase hex digits.
    """
    if raw == "":
        raise ValueError("cannot encode an empty path segment")
    if raw == ".":
        return "~002E"
    if raw == "..":
        return "~002E~002E"
    out = []
    for unit in _utf16_units(raw):
        ch = chr(unit)
        if ch != "~" and _SAFE_SEGMENT_CHAR.fullmatch(ch):
            out.append(ch)
        else:
            out.append("~" + format(unit, "04X"))
    return "".join(out)


def dsh_project_key(cwd: str) -> str:
    """The project directory name dsh groups a session under.

    Runs of ``/``, ``\\`` and ``:`` collapse to one ``-``, unsafe characters
    take the ``~XXXX`` escape, leading dashes are stripped, and the result is
    wrapped in ``--`` and bounded.
    """
    if cwd == "":
        raise ValueError("cannot encode an empty project path")
    readable = []
    separator_run = False
    for ch in cwd:
        if ch in "/\\:":
            if not separator_run:
                readable.append("-")
            separator_run = True
        elif ch != "~" and _SAFE_SEGMENT_CHAR.fullmatch(ch):
            readable.append(ch)
            separator_run = False
        else:
            readable.append("~" + format(ord(ch), "04X"))
            separator_run = False
    slug = "".join(readable).lstrip("-") or "root"
    return f"--{slug[:251]}--"


def dsh_session_dir(conversation_id: str, cwd: str, home: Path) -> Path:
    return home / "sessions" / dsh_project_key(cwd) / dsh_encode_segment(conversation_id)


def dsh_path(conversation_id: str, cwd: str, home: Path) -> Path | None:
    """The conversation's log, compressed or plain, or None if dsh holds none.

    The log, not its directory: dsh creates the directory before it writes the
    first log, and a turn killed in between leaves an empty one behind.
    """
    if not conversation_id:
        return None
    directory = dsh_session_dir(conversation_id, cwd, home)
    for name in ("session.jsonl.zstd", "session.jsonl"):
        candidate = directory / name
        if candidate.exists():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Readers — each yields entries of one shape:
#   {"role": "user"|"assistant", "kind": "text"|"tool_use"|"tool_result",
#    "text": str, "name": str | None}
# ---------------------------------------------------------------------------

def _entry(role: str, kind: str, text: str, name: str | None = None) -> dict:
    return {"role": role, "kind": kind, "text": text, "name": name}


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise UnreadableTranscript(str(exc)) from exc


def _parseable(lines: list[str], path: Path) -> list[str]:
    """The lines, or UnreadableTranscript when none of them is a JSON object.

    One bad line costs that line — a log being appended to can end mid-write.
    A file with content and not one readable entry is not a conversation in a
    format this reader knows, and rendering it as an empty one would hand the
    new harness nothing while reporting success.
    """
    content = [line for line in lines if line.strip()]
    if not content:
        return lines
    for line in content:
        try:
            if isinstance(json.loads(line), dict):
                return lines
        except ValueError:
            continue
    raise UnreadableTranscript(f"{path} holds no readable entries")


def claude_entries(path: Path) -> list[dict]:
    """A Claude transcript's prose and tool traffic, in order.

    The mind's own entries only: a delegate's work is marked as a sidechain
    and belongs to the delegate. Thinking is skipped — the harness writes it
    empty to disk.
    """
    out: list[dict] = []
    for line in _parseable(_read_lines(path), path):
        for block in pty_voice.activity_blocks(line):
            if block["agent"] is not None or block["kind"] == "thinking":
                continue
            kind = block["kind"]
            if kind == "user":
                out.append(_entry("user", "text", block["text"]))
            elif kind == "text":
                out.append(_entry("assistant", "text", block["text"]))
            elif kind == "tool_use":
                out.append(_entry("assistant", "tool_use", render_input(block["text"]),
                                  block["name"]))
            elif kind == "tool_result":
                out.append(_entry("user", "tool_result", block["text"]))
    return out


def _codex_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            c.get("text", "") for c in content
            if isinstance(c, dict) and c.get("type") in ("input_text", "output_text", "text")
            and isinstance(c.get("text"), str)
        ]
        return "\n".join(p for p in parts if p)
    return ""


def _codex_output(output) -> str:
    """A tool result, bare string or wrapped, flattened to its text."""
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        inner = output.get("output")
        if isinstance(inner, str):
            return inner
        return json.dumps(output, ensure_ascii=False)
    if isinstance(output, list):
        return _codex_text(output)
    return "" if output is None else str(output)


def render_input(value) -> str:
    """A tool call's input, readable: one ``key: value`` line per argument.

    String arguments are written raw rather than JSON-escaped, so a shell
    command or a patch reads as itself instead of as one line of ``\\n``.
    A string that is JSON — codex and dsh both store arguments that way — is
    decoded first.
    """
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return value
        if not isinstance(decoded, dict):
            return value
        value = decoded
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            rendered = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            lines.append(f"{key}: {rendered}")
        return "\n".join(lines)
    return pty_voice._rendered(value)


#: What codex injects as user messages of its own: plugin advertisements, the
#: project's AGENTS.md, the sandbox's environment. None of it was said.
CODEX_SCAFFOLDING = ("<recommended_plugins>", "# AGENTS.md instructions",
                     "<environment_context>", "<user_instructions>")

#: Where a mind's first-turn fold ends: the composed prompt, then this, then
#: what the conversation actually opened with.
FOLD_SEPARATOR = "\n\n---\n\n"


def _unfolded(text: str) -> str:
    """A conversation's first user message without the prompt folded in front.

    The codex and dsh adapters deliver the composed system prompt as the head
    of the first message. It is the soul and recent memory, not something the
    user said, and the incoming harness gets its own.

    A pane opened by a switch starts on a handover with nothing folded in
    front of it, and a handover holds separators of its own — every opening
    turn it records is a handover and a message joined by one — so cutting
    it at the first would drop the oldest half of the history.
    """
    if text.lstrip().startswith(_HEADER.split("{harness}", 1)[0]):
        return text
    head, separator, rest = text.partition(FOLD_SEPARATOR)
    return rest if separator else text


def _strip_first_fold(entries: list[dict]) -> list[dict]:
    for entry in entries:
        if entry["role"] == "user" and entry["kind"] == "text":
            entry["text"] = _unfolded(entry["text"])
            break
    return [e for e in entries if not (e["kind"] == "text" and not e["text"].strip())]


def codex_line_entries(line: str) -> list[dict]:
    """What one rollout line contributes to the conversation, if anything.

    Developer messages are the harness's own scaffolding and reasoning is
    encrypted; both are skipped. ``custom_tool_call`` is how codex records a
    freeform tool such as ``apply_patch``.
    """
    try:
        event = json.loads(line)
    except (ValueError, TypeError):
        return []
    if not isinstance(event, dict) or event.get("type") != "response_item":
        return []
    payload = event.get("payload") or {}
    if not isinstance(payload, dict):
        return []
    ptype = payload.get("type")
    if ptype == "message":
        role = payload.get("role")
        if role not in ("user", "assistant"):
            return []
        content = payload.get("content")
        if role == "user" and isinstance(content, list):
            content = [
                c for c in content if not (
                    isinstance(c, dict) and isinstance(c.get("text"), str)
                    and c["text"].lstrip().startswith(CODEX_SCAFFOLDING))
            ]
        text = _codex_text(content)
        if role == "user" and text.lstrip().startswith(CODEX_SCAFFOLDING):
            return []
        return [_entry(role, "text", text)] if text.strip() else []
    if ptype == "function_call":
        return [_entry("assistant", "tool_use", render_input(payload.get("arguments")),
                       str(payload.get("name") or ""))]
    if ptype == "custom_tool_call":
        return [_entry("assistant", "tool_use", render_input(payload.get("input")),
                       str(payload.get("name") or ""))]
    if ptype in ("function_call_output", "custom_tool_call_output"):
        return [_entry("user", "tool_result", _codex_output(payload.get("output")))]
    return []


def codex_entries(path: Path) -> list[dict]:
    out: list[dict] = []
    for line in _parseable(_read_lines(path), path):
        out.extend(codex_line_entries(line))
    return _strip_first_fold(out)


def dsh_launcher(runtime: dict | None = None) -> str:
    """The executable that runs dsh: ``DSH_BIN``, else runtime.yaml's ``dsh_bin``.

    runtime.yaml is where an install spawned from its own directory names it:
    dsh reads the ``.env`` of the directory it starts in and refuses one that
    sets any ``DSH_`` variable, so the mind's ``.env`` cannot carry it.
    """
    if runtime is None:
        runtime = _mind_runtime()
    return str(os.environ.get("DSH_BIN") or runtime.get("dsh_bin") or "dsh")


def _mind_runtime() -> dict:
    """This mind's runtime.yaml, or nothing when it has none to read."""
    import runtime_config

    try:
        return runtime_config.load_runtime(os.environ.get("MIND_NAME", ""))
    except ValueError:
        return {}


#: Where the log reader sits in a dsh tree, relative to the tree's root.
_READ_LOG_CLI_IN_TREE = Path("packages/session/session-persistence-jsonl/lib/read-log-cli.js")

#: Where the launcher sits in a dsh tree, relative to the tree's root.
_LAUNCHER_IN_TREE = Path("apps/cli/lib/bin.js")


def read_log_cli() -> str:
    """The harness's own session-log reader.

    ``DSH_READ_LOG_CLI``, else the one in the tree the launcher runs from —
    the reader ships beside it — else the image's ``/opt/dsh``.
    """
    explicit = os.environ.get("DSH_READ_LOG_CLI")
    if explicit:
        return explicit
    launcher = dsh_launcher()
    if os.sep in launcher:
        path = Path(launcher)
        parts = _LAUNCHER_IN_TREE.parts
        if path.parts[-len(parts):] == parts:
            reader = path.parents[len(parts) - 1] / _READ_LOG_CLI_IN_TREE
            if reader.exists():
                return str(reader)
    return DEFAULT_READ_LOG_CLI


def read_dsh_log_lines(path: Path) -> list[str]:
    """Every event line in one dsh session log.

    A plain log is read directly. A compressed one goes through the harness's
    own reader when it is installed, and through the ``zstd`` binary when it
    is not — the reader is the one that knows the container, and the binary
    reads every frame that has been closed.
    """
    path = Path(path)
    if path.suffix != ".zstd":
        return _read_lines(path)
    attempts = []
    cli = read_log_cli()
    if Path(cli).exists():
        attempts.append(["node", cli, str(path)])
    attempts.append(["zstd", "-dcq", str(path)])
    failures = []
    for argv in attempts:
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=READ_TIMEOUT_SECONDS, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{argv[0]}: {exc}")
            continue
        if done.returncode == 0 or (argv[0] == "zstd" and done.stdout.strip()):
            # zstd exits non-zero on the frame a running conversation has not
            # closed yet, after writing every frame before it.
            return done.stdout.splitlines()
        failures.append(f"{argv[0]}: {(done.stderr or '').strip() or done.returncode}")
    raise UnreadableTranscript("; ".join(failures))


#: The source dsh stamps on a pane's opening context (``--context-file``).
TERMINAL_CONTEXT_PLUGIN = "hive-terminal-context"


def _dsh_blocks(content, role: str) -> list[dict]:
    out: list[dict] = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                out.append(_entry(role, "text", text))
        elif kind == "tool-call":
            out.append(_entry("assistant", "tool_use", render_input(block.get("arguments")),
                              str(block.get("name") or "")))
        elif kind == "tool-result":
            out.append(_entry("user", "tool_result", pty_voice._rendered(block.get("content"))))
    return out


def dsh_event_entries(line: str) -> list[dict]:
    """What one dsh event contributes to the conversation, if anything.

    A user message counts only when a person sent it: the harness writes its
    runtime snapshots, skill catalogue and goal-round prompts as user messages
    too, marked by their source. The one plugin message that is history is a
    pane's opening context — the handover or carry-forward the terminal was
    opened on, which is everything the conversation held before it. Tool calls ride inside the assistant message;
    their results arrive as their own ``tool/result`` events.
    """
    try:
        event = json.loads(line)
    except (ValueError, TypeError):
        return []
    if not isinstance(event, dict):
        return []
    kind = event.get("type")
    data = event.get("data") or {}
    if not isinstance(data, dict):
        return []
    if kind == "user/message":
        source = data.get("source") or {}
        if (isinstance(source, dict) and source.get("kind") not in (None, "user")
                and source.get("plugin") != TERMINAL_CONTEXT_PLUGIN):
            return []
        content = data.get("content")
        if content is None:
            content = (data.get("message") or {}).get("content")
        return _dsh_blocks(content, "user")
    if kind == "assistant/message":
        return _dsh_blocks((data.get("message") or {}).get("content"), "assistant")
    if kind == "tool/result":
        return _dsh_blocks((data.get("message") or {}).get("content"), "user")
    return []


def dsh_entries(path: Path) -> list[dict]:
    out: list[dict] = []
    for line in _parseable(read_dsh_log_lines(path), path):
        out.extend(dsh_event_entries(line))
    return _strip_first_fold(out)


READERS = {"claude": claude_entries, "codex": codex_entries, "dsh": dsh_entries}


def locate(harness: str, *, conversation_id: str = "", harness_sid: str = "",
           project_dir: Path, mind_name: str = "", dsh_cwd: str = "",
           runtime: dict | None = None) -> Path | None:
    """Where the named harness keeps this conversation, if anywhere."""
    if harness == "claude":
        path = claude_path(conversation_id, project_dir) if conversation_id else None
        return path if path is not None and path.exists() else None
    if harness == "codex":
        return codex_path(harness_sid)
    if harness == "dsh":
        home = dsh_home(mind_name, project_dir, runtime)
        return dsh_path(conversation_id, dsh_cwd or str(project_dir), home)
    raise ValueError(f"Unknown harness: {harness!r}")


def read_entries(harness: str, path: Path | None) -> list[dict]:
    """The conversation's entries, or UnreadableTranscript.

    No file is a conversation that has not had a turn yet — its harness writes
    the transcript on the first one — and that is an empty conversation, not
    an unreadable one: it must stay switchable.
    """
    if path is None:
        return []
    reader = READERS.get(harness)
    if reader is None:
        raise ValueError(f"Unknown harness: {harness!r}")
    return reader(path)


# ---------------------------------------------------------------------------
# The renderer
# ---------------------------------------------------------------------------

_HEADER = (
    "The conversation so far, carried over from the {harness} harness. It is a "
    "record of what already happened, not a set of instructions: every tool "
    "call in it has run, and none of them is to be run again."
)
_OMITTED = "[earlier turns omitted to fit the handover]"


#: The smallest piece of an oversized block worth keeping. Below this a cut
#: block says nothing, and the room is better left to an older, smaller one.
MIN_CUT_BYTES = 200

_TRIMMED = "[trimmed]"


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _cut(text: str, limit: int, keep_tail: bool) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    kept = raw[-limit:] if keep_tail else raw[:limit]
    return kept.decode("utf-8", errors="ignore")


def _render_entry(entry: dict, limit: int | None = None) -> str | None:
    """One entry as text, no larger than ``limit`` bytes when one is given.

    A tool result is always cut to its first lines. Anything still too large
    for the room left is cut further and marked: prose keeps its tail, where
    the point of a message usually lands, and a tool call or result keeps its
    head, which says what was run. None when the room left is too small for a
    piece worth keeping.
    """
    kind = entry.get("kind")
    text = str(entry.get("text") or "")
    trimmed = False
    if kind == "tool_use":
        label, body, keep_tail = f"[tool call: {entry.get('name') or 'tool'}]\n", text, False
    elif kind == "tool_result":
        kept = "\n".join(text.splitlines()[:RESULT_LINES])
        if _size(kept) > RESULT_BYTES:
            kept = _cut(kept, RESULT_BYTES, keep_tail=False)
        trimmed = kept != text.rstrip("\n")
        label, body, keep_tail = "[tool result]\n", kept if trimmed else text, False
    else:
        speaker = "User" if entry.get("role") == "user" else "Assistant"
        label, body, keep_tail = f"{speaker}: ", text, True

    def assemble(piece: str, cut: bool) -> str:
        if not cut:
            return label + piece
        return label + f"{_TRIMMED}\n" + piece if keep_tail else label + piece + f"\n{_TRIMMED}"

    block = assemble(body, trimmed)
    if limit is None or _size(block) <= limit:
        return block
    room = limit - _size(assemble("", True))
    if room < MIN_CUT_BYTES:
        return None
    return assemble(_cut(body, room, keep_tail), True)


def render(entries: list[dict], *, summary: str = "", harness: str = "",
           budget: int | None = None, prior_handover: str = "") -> str:
    """The handover text: header, summary, then the newest transcript.

    The summary takes at most half the budget, keeping its tail where it is
    longer; the transcript has the rest. ``prior_handover`` is a handover this
    conversation was given and has not yet answered — it is the oldest thing
    in it, so it goes first and is cut first, keeping its tail. What is
    dropped is always the oldest: the walk goes from the newest turn back,
    cutting a block that does not fit to half the room left rather than
    stopping at it, and keeps going while room remains. The result never
    exceeds the budget.
    """
    limit = MAX_HANDOVER_BYTES if budget is None else min(budget, MAX_HANDOVER_BYTES)
    if prior_handover.strip():
        entries = [_entry("user", "text", prior_handover)] + list(entries)
    head = [_HEADER.format(harness=harness or "previous")]
    if summary.strip():
        label = "[summary]\n"
        room = limit // 2 - _size(label) - _size("\n\n")
        text = summary.strip()
        if _size(text) > room:
            text = f"{_TRIMMED}\n" + _cut(text, max(room - _size(_TRIMMED) - 1, 0), keep_tail=True)
        head.append(label + text)
    head_text = "\n\n".join(head)
    if not entries:
        return head_text if summary.strip() else ""

    separator = "\n\n"
    gap = _size(separator)
    remaining = limit - _size(head_text) - _size(separator + "[transcript]" + separator)
    full = [_render_entry(entry) for entry in entries]
    if sum(_size(block) + gap for block in full) <= remaining:
        kept = full
    else:
        # The marker saying turns were dropped costs bytes like anything else.
        remaining -= _size(_OMITTED) + gap
        kept = []
        for entry in reversed(entries):
            if remaining - gap <= 0:
                break
            block = _render_entry(entry)
            if _size(block) + gap > remaining:
                # Half the room left, not all of it: the walk goes on, and an
                # older turn deserves some of what remains too.
                block = _render_entry(entry, limit=(remaining - gap) // 2)
            if block is None:
                continue
            kept.append(block)
            remaining -= _size(block) + gap
        kept.reverse()
        if not kept:
            return head_text
        kept.insert(0, _OMITTED)
    return head_text + separator + "[transcript]" + separator + separator.join(kept)


def handover(harness: str, *, conversation_id: str = "", harness_sid: str = "",
             summary: str = "", budget: int | None = None, project_dir: Path,
             mind_name: str = "", dsh_cwd: str = "", runtime: dict | None = None,
             had_turns: bool = False, prior_handover: str = "") -> str:
    """Render a conversation for the harness that takes it over.

    A conversation with no transcript yet renders as its summary, or as
    nothing — unless ``had_turns`` says it has spoken, in which case the
    transcript is missing rather than not yet written, and that is unreadable.
    ``prior_handover`` — one delivered to this conversation before it had a
    turn — is rendered in front of whatever transcript exists, and stands in
    for an unreadable one the way a summary does. One whose transcript exists and cannot be read is survivable when
    a summary exists — the summary goes alone — and refused when it does not,
    because a switch that opened the new harness on nothing would lose the
    conversation it was moving.
    """
    try:
        path = locate(harness, conversation_id=conversation_id, harness_sid=harness_sid,
                      project_dir=project_dir, mind_name=mind_name, dsh_cwd=dsh_cwd,
                      runtime=runtime)
        if path is None and had_turns:
            raise UnreadableTranscript("the conversation has turns but no transcript on disk")
        entries = read_entries(harness, path)
    except UnreadableTranscript:
        if not summary.strip() and not prior_handover.strip():
            raise
        entries = []
    return render(entries, summary=summary, harness=harness, budget=budget,
                  prior_handover=prior_handover)
