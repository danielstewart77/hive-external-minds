#!/usr/bin/env python3
"""SubagentStart / SubagentStop hook for dsh: what this mind spawned.

Story 6.9.4. dsh's Claude-dialect hook bridge fires the same two events
claude does (`packages/hooks/hooks-claude-code/src/index.ts`, the
`subagent/start` and `subagent/end` listeners), so no turn-start watcher is
needed to notice a child. What the payload carries is thinner than claude's:
the child's own id, its session log's path, and an `agent_type` that is a
constant the bridge fills in rather than a kind. Everything else the record
needs is in that log, which dsh writes for every child it spawns:

    line 1      the header: `parentSession`, `delegationDepth`, and
                `agentPreset` when the child was spawned from a preset
    seed        a forked child's log opens with a copy of its parent's
                turns, closed by `session/end-seed`; only what follows the
                marker is the child's own
    descriptor  `subagent/descriptor`, whose `label` is the one line the
                spawner gave it — before the first turn for a continuable
                child, inside it for a one-shot one
    each turn   `turn/start` ... `turn/end`, the end naming why it ended

Three things reach `POST /staff/agents/events` on comms:

* `spawned`, with the kind, the label, and the parent when the child was
  spawned by another child. When the child's brief names a board story, the
  label ends ` #<story>` so the page can draw the child on that story.
* `doing`, each time the child's log has gained the model's or a tool's
  events inside an open turn: what the child has in flight as the log now
  stands - the oldest tool call with no result yet, in a few words and with
  how long it has run, or no tool at all (feature 916). One report of how
  things stand rather than a "started" and a "finished", so a lost report
  is cured by the next. Growth alone is not work: the child's own prompt
  and stop hooks write to the log inside its turn too. Thinking is not
  reported: the log shows nothing between a step starting and the model's
  first chunk, which was measured at up to 46 seconds on 2026-11-27, so a
  model thinking and a model hung look the same from here.
* `ended`, with an outcome only when the child's own log recorded its last
  turn as a failure — `error`, `aborted`, `max-tokens`, `blocked` or
  `interrupted`, in the harness's own words. Otherwise none, which the hive
  stores as an undescribed ending.

Why never `completed`: the harness's own verdict on a run (`stopReason` on
its `subagent/end` bus event, folded by `epochStopReason`) is not in the
hook payload, and it can be a failure when the last turn on disk says
`completed` — work cancelled before it ran, a failed teardown, an earlier
failed turn followed by an idle one. A turn recorded as failing is evidence
of failure; a turn recorded as completing is not evidence of success. Saying
so would need the bridge to forward `stopReason`, a change to the harness.

And a continuable child woken again after it settled runs under the same
id, and the hive does not reopen an ending, so only its first run is
recorded.

**Nothing here may delay a spawn.** Each hook hands the work to a detached
process and returns at once; that process alone reads the log and talks to
comms, every call bounded, every failure swallowed to the log. A record that
could not be written is absent rather than invented.

    subagent_report.py                       the hook; reads the event on stdin
    subagent_report.py --start <payload>     the start worker and its watcher
    subagent_report.py --stop <payload>      the stop worker

Environment: `MIND_ID`, `COMMS_URL`, `COMMS_BEARER_TOKEN`, and
`HIVE_SESSION_ID`, which the mind sets on every dsh process it spawns; filled
in from the mind's `.env` for whatever the hook's shell was not given.
`DSH_READ_LOG_CLI` names the harness's own log reader, as it does for
`dsh_transcript.py` beside this file.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

MIND_ROOT = Path(
    os.environ.get("HIVE_PROJECT_DIR",
                   "~/Storage/hive-edge-mind-skippy")
).expanduser()
LOG_DIR = MIND_ROOT / "data" / "auto-remember"
LOG_FILE = LOG_DIR / "subagents.log"

#: The harness's own reader for the zstd log container. A container may have
#: no zstd binary and no Python decoder; the harness ships one that knows the
#: container's mechanics, so this shells to it rather than reimplementing it.
DEFAULT_READ_LOG_CLI = os.path.expanduser(
    "~/Storage/Dev/deepseek-harness/packages/"
    "session/session-persistence-jsonl/lib/read-log-cli.js")
READ_TIMEOUT = 30.0

#: How long one call to comms may take.
TIMEOUT = 5.0

#: How long the start worker waits for the child's log to exist. dsh writes
#: in batches and creates the file with its first one, so at the moment the
#: start event fires there may be nothing on disk yet.
APPEAR_WITHIN = 10.0

#: How long past its label a child's brief is waited for before it is
#: reported without the story it names.
BRIEF_WITHIN = 2.0

#: How long the stop worker waits for the child's last turn to close in the
#: log. The end event can reach the hook before the batch carrying the
#: turn's end has been written.
SETTLE_WITHIN = 5.0
POLL_EVERY = 0.25

#: How often the watcher looks at the log. The hive reads thirty seconds of
#: silence as something to show, so a look every twenty left ten seconds for
#: the report to land.
SAMPLE_EVERY = 5.0

#: The longest the words naming a tool call may be. The hive stores no more.
TOOL_WORDS = 60

#: How long the log may be unchanged before the watcher stops looking. Not a
#: judgement on the child — the record reads "running" as soon as the stamp
#: goes stale — but on when watching has stopped telling anybody anything.
QUIET_FOR = 10 * 60.0

#: The longest the watcher may live, whatever the log does.
HARD_CAP = 4 * 60 * 60.0


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as handle:
            handle.write(f"[{_now_iso()}] dsh {msg}\n")
    except Exception:
        pass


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
        else:
            if re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,4096}", value):
                return value
            _log("the key file does not hold a key (wrong shape); "
                 "using MIND_KEY from the environment")
    return os.environ.get("MIND_KEY", "").strip()


def _load_env() -> None:
    """Fill in from the mind's `.env` what this process was not already given.

    The file never wins: a dsh process is handed its own environment at
    spawn, and those values are one conversation's where the file is one
    host's.
    """
    env_path = MIND_ROOT / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        value = val.strip()
        if value and value[0] not in ('"', "'"):
            cut = value.find("#")
            if cut != -1:
                value = value[:cut].rstrip()
        os.environ.setdefault(key.strip(), value.strip('"').strip("'"))


def report(state: str, *, agent_id: str, conversation: str,
           kind: str = "", label: str = "", parent: str = "",
           outcome: str | None = None,
           doing: dict[str, Any] | None = None) -> bool:
    """Send one event. True when comms took it, False on anything at all."""
    mind_id = (os.environ.get("MIND_ID") or "").strip()
    if not (mind_id and agent_id and conversation):
        _log(f"skipped {state}: mind={mind_id!r} agent={agent_id!r} "
             f"conversation={conversation!r}")
        return False
    body: dict[str, Any] = {
        "agent_id": agent_id,
        "state": state,
        "mind_id": mind_id,
        "conversation": conversation,
        "kind": kind,
        "label": label,
    }
    if parent:
        body["parent_agent_id"] = parent
    if outcome:
        body["outcome"] = outcome
    if doing is not None:
        body.update(doing)
    url = os.environ.get("COMMS_URL", "http://127.0.0.1:8426").rstrip("/")
    request = urllib.request.Request(
        f"{url}/staff/agents/events",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization":
                f"Bearer {_mind_key() or os.environ.get('COMMS_BEARER_TOKEN', '')}",
        },
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
            return 200 <= answer.status < 300
    except urllib.error.HTTPError as exc:
        _log(f"{state} {agent_id}: comms refused {exc.code}")
    except Exception as exc:  # noqa: BLE001 - a hook never raises
        _log(f"{state} {agent_id}: {type(exc).__name__} {exc}")
    return False


# ---------------------------------------------------------------------------
# The child's own log
# ---------------------------------------------------------------------------

def log_path(event: dict[str, Any]) -> Path | None:
    """The child's session log: named by the payload, or found by its id.

    The payload names it whenever the child agent is registered in the
    parent's process. When it is not, the bridge sends an empty path, and
    the log is looked for under the sessions directory by the child's id,
    which is the folder dsh names it by.
    """
    named = str(event.get("transcript_path") or "").strip()
    if named:
        return Path(named)
    agent_id = str(event.get("agent_id") or "").strip()
    home = (os.environ.get("DSH_HOME") or "").strip()
    if not (agent_id and home) or "/" in agent_id:
        return None
    for candidate in sorted((Path(home) / "sessions").glob(
            f"*/{agent_id}/session.jsonl*")):
        return candidate
    return None


def read_events(path: Path) -> list[dict[str, Any]] | None:
    """Every event in the log, or None when it cannot be read at all.

    A `.zstd` log goes through the harness's own reader; a plain one, which
    is what dsh writes with compression off, is read directly.
    """
    try:
        if path.suffix == ".zstd":
            done = subprocess.run(
                ["node", os.environ.get("DSH_READ_LOG_CLI")
                 or DEFAULT_READ_LOG_CLI, str(path)],
                capture_output=True, text=True, timeout=READ_TIMEOUT,
                check=False)
            if done.returncode != 0:
                return None
            text = done.stdout
        else:
            text = path.read_text(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    events = []
    for line in text.splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


#: Event types that are the child doing something: the model streaming or
#: answering, a tool being called or answering, a step closing. The hook
#: bookkeeping that also lands inside a turn is deliberately not here, and
#: neither is `step/start`, which the harness writes before the model
#: request it then waits on.
WORK_PREFIXES = ("assistant/", "tool/")
WORK_TYPES = frozenset({"text-chunks", "tool-call-chunks", "step/end"})

#: The turn endings that say the child did not complete.
FAILURES = frozenset({"error", "aborted", "max-tokens", "blocked",
                      "interrupted"})

#: How long the watcher stays after a turn closes, for a child whose next
#: turn follows its last one.
AFTER_CLOSE = 60.0


#: How far before the watch began an event may be stamped and still count.
#: Covers the start worker's own wait for the log; anything older is an
#: earlier run's, which a woken child's log still carries.
STALE_BEFORE = 30.0


def is_work(event: dict[str, Any], since: float | None = None) -> bool:
    """Whether the event is the child working, and new enough to count.

    `since` is a wall-clock moment in seconds; an event stamped before it is
    history, not work happening now. Chunk events carry `time0`.
    """
    kind = str(event.get("type") or "")
    if not (kind in WORK_TYPES or kind.startswith(WORK_PREFIXES)):
        return False
    stamped = event.get("time", event.get("time0"))
    if since is None or not isinstance(stamped, (int, float)):
        return True
    return stamped / 1000.0 >= since


#: A program's name as it may be stored: a plain word, nothing that could be
#: a value. `TOKEN=abc123 pytest` begins with an assignment, not a program.
_PROGRAM = re.compile(r"[A-Za-z0-9_.+-]{1,40}")


def _program(command: str) -> str:
    """The program a command line runs, or nothing when that is unclear.

    Leading `NAME=value` words are the environment, and the commonest place
    on this hive for a secret to sit; they are skipped, never kept. What is
    left has to look like a program's name to be stored at all.
    """
    for word in command.split():
        if "=" in word:
            continue
        name = os.path.basename(word)
        return name if _PROGRAM.fullmatch(name) else ""
    return ""


def tool_words(name: Any, arguments: Any = None) -> str:
    """A few words naming a tool call, safe to store and to draw.

    The tool's name, and for a call that carries them the short description
    its caller wrote or the program it runs. Never a command's arguments: a
    token on a command line is the ordinary shape of this hive's own calls,
    and the one way to be sure none is stored is to send no argument at all.
    """
    words = " ".join(str(name or "").split()) or "tool"
    given = arguments
    if isinstance(arguments, str):
        try:
            given = json.loads(arguments)
        except ValueError:
            given = None
    detail = ""
    if isinstance(given, dict):
        described = given.get("description")
        command = given.get("command")
        if isinstance(described, str) and described.strip():
            detail = " ".join(described.split())
        elif isinstance(command, str) and command.strip():
            detail = _program(command)
    words = f"{words}: {detail}" if detail else words
    return "".join(c for c in words if c.isprintable())[:TOOL_WORDS]


def doing_of(events: list[dict[str, Any]], wall: float) -> dict[str, Any]:
    """What the child's own log shows in flight: the report's body.

    A call is in flight from its `tool/call` until the `tool/result` that
    names it. Several at once are several, named by the oldest; a child
    waiting on a child of its own has that spawn in flight while it waits.
    """
    pending: dict[str, tuple[str, Any]] = {}
    for event in own_events(events):
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        if event.get("type") == "tool/call" and data.get("callId"):
            pending[str(data["callId"])] = (
                tool_words(data.get("name"), data.get("arguments")),
                event.get("time"))
        elif event.get("type") == "tool/result":
            message = data.get("message")
            source = message.get("source") if isinstance(message, dict) else None
            if isinstance(source, dict):
                pending.pop(str(source.get("callId")), None)
    if not pending:
        return {"tool": "", "reports_output": True, "reports_thinking": False}
    words, began = next(iter(pending.values()))
    if len(pending) > 1:
        words = f"{len(pending)} tools, {words}"[:TOOL_WORDS]
    running = (max(0.0, wall - began / 1000.0)
               if isinstance(began, (int, float)) else 0.0)
    return {"tool": words, "tool_running_for": running,
            "reports_output": True, "reports_thinking": False}


def own_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The events that are this child's own, after any seeded copy.

    A forked child's log opens with its parent's turns; reading those as the
    child's would report the parent's ending as the child's outcome.
    """
    for index in range(len(events) - 1, -1, -1):
        if events[index].get("type") == "session/end-seed":
            return events[index + 1:]
    return events


def header_of(events: list[dict[str, Any]]) -> dict[str, Any]:
    for event in events:
        if event.get("type") == "session":
            return event
    return {}


def descriptor_of(events: list[dict[str, Any]]) -> dict[str, Any]:
    """The child's own descriptor, or an empty one until it is written.

    A forked child's seed copies its parent's events as they were, the
    parent's descriptor among them when the parent is itself a child. The
    copy keeps its original time, which is before this child existed, so
    the child's own is the one stamped no earlier than its header.
    """
    born = header_of(events).get("createdAt")
    for event in reversed(events):
        if event.get("type") != "subagent/descriptor":
            continue
        stamped = event.get("time")
        if (isinstance(born, (int, float)) and isinstance(stamped, (int, float))
                and stamped < born):
            continue
        data = event.get("data")
        return data if isinstance(data, dict) else {}
    return {}


def turn_closed(events: list[dict[str, Any]]) -> bool:
    """Whether the child has opened a turn of its own and closed it."""
    for event in reversed(own_events(events)):
        kind = event.get("type")
        if kind == "turn/end":
            return True
        if kind == "turn/start":
            return False
    return False


def turn_open(events: list[dict[str, Any]]) -> bool:
    """Whether the child's latest turn of its own has started and not ended."""
    for event in reversed(own_events(events)):
        kind = event.get("type")
        if kind == "turn/end":
            return False
        if kind == "turn/start":
            return True
    return False


def last_outcome(events: list[dict[str, Any]]) -> str | None:
    """Why the child's last turn ended, as its own log recorded it.

    None while a turn is still open or when no turn ever ended: that is a
    child whose end the log does not describe, and inventing one would make
    a crash read like a finish.
    """
    for event in reversed(own_events(events)):
        kind = event.get("type")
        if kind == "turn/start":
            return None
        if kind == "turn/end":
            reason = (event.get("data") or {}).get("reason") or {}
            found = str(reason.get("kind") or "").strip() if isinstance(
                reason, dict) else ""
            return found or None
    return None


def failure_of(events: list[dict[str, Any]]) -> str | None:
    """The outcome to report: the last turn's ending, only if a failure.

    See the module docstring for why a completed turn reports nothing.
    """
    found = last_outcome(events)
    return found if found in FAILURES else None


def conversation_of(header: dict[str, Any]) -> str:
    """The conversation this child is reported under.

    The gateway's own session id, which the mind sets on every dsh process
    it spawns. Failing that, a first-level child's parent session, because
    at that depth the parent *is* the conversation; deeper down the top is
    not named in the child's header, so there is no honest answer.
    """
    gateway = (os.environ.get("HIVE_SESSION_ID") or "").strip()
    if gateway:
        return gateway
    if header.get("delegationDepth") == 1:
        return str(header.get("parentSession") or "").strip()
    return ""


#: A board story's id, and the story number a feature run's worktree is
#: named for (`feature-818-story-819`).
_STORY_ID = re.compile(r"\bs[0-9a-f]{16}\b")
#: Also the story's number said outright ("Build story 861") and the brief
#: file a feature run writes for it (`briefs/brief-861.md`): on 2026-11-23
#: five builders were briefed in exactly those words and none was drawn on
#: its story. A dotted number is a story's order on the board, not its id,
#: so "story 2.1.1" is not read as story 2.
_STORY_WORKTREE = re.compile(r"\b(?:story|brief)[- ](\d+)\b(?!\.\d)",
                             re.IGNORECASE)


def brief_of(events: list[dict[str, Any]]) -> str:
    """What the child was first told, or nothing until that is written.

    The spawner's message reaches the child's log as an inbox splice before
    its first turn and as a user message inside it; whichever is first is
    the brief. Later messages are steering, not what the child is for.
    """
    for event in own_events(events):
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        if event.get("type") == "agent/inbox/spliced":
            messages = data.get("inserted") or []
        elif event.get("type") == "user/message":
            messages = [data]
        else:
            continue
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            parts = content if isinstance(content, list) else []
            text = " ".join(str(part.get("text") or "") for part in parts
                            if isinstance(part, dict))
            if text.strip():
                return text
    return ""


def story_of(brief: str, label: str = "") -> str:
    """The board story a brief names, as the page can look it up, or nothing.

    A coder holds a whole feature in one conversation and hands each story
    to a child, so which story a child is building is known only from what
    it was told (Daniel, 2026-11-22: the feature spun and no story did). A
    story's own board id is taken first; failing that, the story number in
    the worktree it was sent to. A brief naming neither names no story: a
    feature's id is not looked for, because the feature is where the child
    is drawn anyway.
    """
    found = _STORY_ID.search(brief)
    if found:
        return found.group(0)
    # The label last: it is the spawner's one line about the child, and a
    # brief that points at a file may say which story nowhere else.
    found = _STORY_WORKTREE.search(brief) or _STORY_WORKTREE.search(label)
    return found.group(1) if found else ""


def labelled(label: str, story: str) -> str:
    """The label with the story it is for, in the one free field a report
    has. The page takes the ` #<story>` off again before it draws the label.
    A child with no label of its own is not given one made only of a story.
    """
    return f"{label} #{story}" if label and story else label


def identity(header: dict[str, Any], descriptor: dict[str, Any],
             event: dict[str, Any]) -> dict[str, str]:
    """Kind, label and parent, as far as the log states them.

    The kind is the preset the child was spawned from. A child spawned from
    none takes the payload's `agent_type`, which the bridge fills with
    `general-purpose` — the word claude itself reports for a child of no
    particular kind, so the same child reads the same in either harness.

    The parent is named only below the first level. A first-level child's
    `parentSession` is the conversation itself, which is not a sub-agent.
    """
    depth = header.get("delegationDepth")
    parent = ""
    if isinstance(depth, int) and depth >= 2:
        parent = str(header.get("parentSession") or "").strip()
    return {
        "kind": str(header.get("agentPreset")
                    or event.get("agent_type") or ""),
        "label": str(descriptor.get("label") or ""),
        "parent": parent,
    }


# ---------------------------------------------------------------------------
# The workers
# ---------------------------------------------------------------------------

def start(event: dict[str, Any], *, now: Any = time.time,
          sleep: Any = time.sleep) -> str:
    """Report the child began, then watch it. Returns why the watch stopped.

    `gone` when there was no log to watch, `skipped` when no conversation
    could be named, and otherwise what `watch` returned.
    """
    agent_id = str(event.get("agent_id") or "").strip()
    path = log_path(event)
    events: list[dict[str, Any]] = []
    began = now()
    labelled_at = 0.0
    while path is not None:
        found = read_events(path) if path.exists() else None
        if found and header_of(found):
            events = found
            # A one-shot child writes its descriptor inside its first turn,
            # so a log that exists may not carry the label yet. The brief is
            # given a moment more, and only a moment: the hive keeps the
            # first label it is sent, so a story named later is never seen.
            if descriptor_of(found):
                labelled_at = labelled_at or now()
                # A turn cannot open before the child has been told
                # something, so one that has opened ends the wait.
                if (brief_of(found) or now() - labelled_at >= BRIEF_WITHIN
                        or any(item.get("type") == "turn/start"
                               for item in own_events(found))):
                    break
        if now() - began >= APPEAR_WITHIN:
            break
        sleep(POLL_EVERY)
    header = header_of(events)
    conversation = conversation_of(header)
    if not conversation:
        _log(f"start {agent_id}: no conversation to report under")
        return "skipped"
    if not events:
        _log(f"start {agent_id}: no log to read, reported without it")
    who = identity(header, descriptor_of(events), event)
    who["label"] = labelled(who["label"],
                            story_of(brief_of(events), who["label"]))
    report("spawned", agent_id=agent_id, conversation=conversation, **who)
    if not events or path is None:
        return "gone"
    return watch(path, agent_id, conversation, now=now, sleep=sleep)


def watch(path: Path, agent_id: str, conversation: str, *,
          now: Any = time.time, sleep: Any = time.sleep,
          wall: Any = time.time) -> str:
    """Report `working` while the child's own work lands in an open turn.

    Returns why it stopped: `settled` when the turn closed, `quiet` when the
    log stopped changing, `capped` at the hard limit, `gone` when the log
    went away. A stamp needs new events the child produced since the last
    look — a watcher reporting on its timer, or on any growth at all, would
    keep a hung child's card spinning while its hooks ran, which is the one
    state this feature exists to tell apart from working.
    """
    started = now()
    since = wall() - STALE_BEFORE
    last_size = -1
    last_change = started
    seen = 0
    closed = False
    owed: dict[str, Any] | None = None
    in_flight = False
    while True:
        moment = now()
        if moment - started >= HARD_CAP:
            return "capped"
        try:
            size = path.stat().st_size
        except OSError:
            return "gone"
        if size != last_size:
            last_size = size
            last_change = moment
            events = read_events(path)
            if events is None:
                return "gone"
            # A torn tail can read short; never count past what was seen.
            fresh = own_events(events[seen:]) if seen else own_events(events)
            seen = max(seen, len(events))
            closed = turn_closed(events)
            if turn_open(events) and any(is_work(item, since)
                                         for item in fresh):
                doing = doing_of(events, wall())
                in_flight = bool(doing["tool"])
                owed = None if report(
                    "doing", agent_id=agent_id, conversation=conversation,
                    doing=doing) else doing
        elif owed is not None:
            # The last report did not land, and nothing else would correct
            # the record until the log next grew. Sent again here, by the
            # watcher, outside the child's turn.
            if report("doing", agent_id=agent_id, conversation=conversation,
                      doing=owed):
                owed = None
        elif closed and moment - last_change >= AFTER_CLOSE:
            return "settled"
        elif moment - last_change >= QUIET_FOR and not in_flight:
            # Never while a call is out: the log is silent for the whole of
            # a long command, and a watcher that left then would leave the
            # record saying "in flight" with nobody to correct it.
            return "quiet"
        sleep(SAMPLE_EVERY)


def stop(event: dict[str, Any], *, now: Any = time.time,
         sleep: Any = time.sleep) -> str:
    """Report the child ended, with the outcome its log recorded, if any."""
    agent_id = str(event.get("agent_id") or "").strip()
    path = log_path(event)
    events: list[dict[str, Any]] = []
    outcome: str | None = None
    began = now()
    while path is not None:
        found = read_events(path) if path.exists() else None
        if found:
            events = found
            if turn_closed(found):
                outcome = failure_of(found)
                break
        if now() - began >= SETTLE_WITHIN:
            break
        sleep(POLL_EVERY)
    header = header_of(events)
    conversation = conversation_of(header)
    if not conversation:
        _log(f"stop {agent_id}: no conversation to report under")
        return "skipped"
    report("ended", agent_id=agent_id, conversation=conversation,
           outcome=outcome, **identity(header, descriptor_of(events), event))
    return outcome or ("undescribed" if turn_closed(events) else "unsettled")


# ---------------------------------------------------------------------------
# The hook
# ---------------------------------------------------------------------------

_WORKER = {"SubagentStart": "--start", "SubagentStop": "--stop"}


def handle(event: dict[str, Any]) -> str:
    """One hook event: hand it to a detached worker and return at once."""
    flag = _WORKER.get(str(event.get("hook_event_name") or ""))
    if flag is None or not str(event.get("agent_id") or "").strip():
        return "ignored"
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), flag,
             json.dumps(event)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        _log(f"worker for {event.get('agent_id')} did not start: {exc}")
        return "failed"
    return flag.lstrip("-")


def main() -> None:
    _load_env()
    if len(sys.argv) >= 3 and sys.argv[1] in ("--start", "--stop"):
        try:
            event = json.loads(sys.argv[2])
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        worker = start if sys.argv[1] == "--start" else stop
        why = worker(event)
        _log(f"{sys.argv[1][2:]} worker for {event.get('agent_id')}: {why}")
        return
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if isinstance(event, dict):
        handle(event)


if __name__ == "__main__":
    main()
