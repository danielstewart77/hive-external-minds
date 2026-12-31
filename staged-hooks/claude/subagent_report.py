#!/usr/bin/env python3
"""SubagentStart / SubagentStop hook: tell the hive what this mind spawned.

Story 6.9.2. Claude is the one harness of the three that can report all three
states a sub-agent record holds. It fires a hook when a child begins and
another when it ends, and — uniquely — it writes that child's own transcript
continuously while the child works, so there is something to observe between
the two events. The other two harnesses can only say "began" and "over".

    subagent_report.py              the hook; reads the event on stdin
    subagent_report.py --sample     the watcher one start leaves behind

Three things reach `POST /staff/agents/events` on comms:

* `spawned`, from the start event, with the child's kind, the one line it was
  handed and the child that spawned it when the spawn was nested.
* `doing`, from the watcher, each time the child's transcript has actually
  grown since the last look: what the child has in flight as the transcript
  now stands - the oldest tool call with no result yet, in a few words and
  with how long it has run, or no tool at all (feature 916). One report of
  how things stand rather than a "started" and a "finished", so a report
  that is lost is cured by the next. Never on a timer alone: a stamp nobody
  earned is the one thing the record must not carry, because the page draws
  it as activity. Thinking is not reported, because it cannot be seen: the
  harness writes a thinking block only once it is complete.
* `ended`, from the stop event.

**Nothing here may delay a spawn.** Claude runs the start hook inside the
turn, so every call out of this file is bounded by a short timeout and every
failure is swallowed to the log. A recording problem must never become a
conversation problem; a record that could not be written is simply absent.

Environment: `MIND_ID`, `COMMS_URL` and `COMMS_BEARER_TOKEN`, filled in from
the mind's `.env` for whatever the hook's own shell was not given — the same
reason `rotation_check.py` beside this file does it.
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

SKIPPY_ROOT = Path(
    os.environ.get("SKIPPY_PROJECT_ROOT",
                   "~/Storage/hive-edge-mind-skippy")
).expanduser()
LOG_DIR = SKIPPY_ROOT / "data" / "auto-remember"
LOG_FILE = LOG_DIR / "subagents.log"

#: How long one call to comms may take. Short because the start hook runs
#: inside the turn that is spawning the child.
TIMEOUT = 5.0

#: How often the watcher looks at the transcript. The hive reads thirty
#: seconds of silence as something to show, so a look every twenty left ten
#: seconds for the report to land; one look is a `stat`, and five seconds
#: costs nothing.
SAMPLE_EVERY = 5.0

#: How long the watcher waits for the harness to create the transcript. The
#: start hook fires before the file exists often enough that a watcher which
#: gave up at once never watched most children at all.
APPEAR_WITHIN = 10.0
APPEAR_POLL = 0.5

#: The longest the words naming a tool call may be. The hive stores no more.
TOOL_WORDS = 60

#: How long the transcript may be unchanged before the watcher stops looking.
#: Not a judgement about whether the child is alive — the record says
#: "running" the moment the stamp goes stale, which is the honest answer —
#: but about when watching has stopped telling anybody anything. Generous
#: enough to cover a long single model call inside the child.
QUIET_FOR = 10 * 60.0

#: The longest the watcher may live, whatever the transcript does. A child
#: cannot outlive its turn, and a watcher that outlived its child would
#: report work nobody is doing.
HARD_CAP = 4 * 60 * 60.0


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as handle:
            handle.write(f"[{_now_iso()}] {msg}\n")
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

    The file never wins, for the reason `rotation_check.py` gives at length:
    a pane is handed its own environment at spawn and those values are
    specific to one conversation where the file is one per host.
    """
    env_path = SKIPPY_ROOT / ".env"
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


def _comms() -> tuple[str, str]:
    return (os.environ.get("COMMS_URL", "http://127.0.0.1:8426").rstrip("/"),
            _mind_key() or os.environ.get("COMMS_BEARER_TOKEN", ""))


def report(state: str, *, agent_id: str, conversation: str,
           kind: str = "", label: str = "", parent: str = "",
           outcome: str | None = None,
           doing: dict[str, Any] | None = None) -> bool:
    """Send one event. True when comms took it, False on anything at all.

    Every failure is a False and a log line and never an exception: the
    caller is a hook inside somebody's turn, and the turn matters more than
    the record.
    """
    mind_id = (os.environ.get("MIND_ID") or "").strip()
    if not (mind_id and agent_id and conversation):
        _log(f"skipped {state}: mind={mind_id!r} agent={agent_id!r} "
             f"conversation={conversation!r}")
        return False
    url, bearer = _comms()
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
    request = urllib.request.Request(
        f"{url}/staff/agents/events",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {bearer}"},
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
# What the harness leaves on disk beside the child
# ---------------------------------------------------------------------------

def transcript_path(conversation: str, agent_id: str) -> Path | None:
    """The child's own transcript, found from the conversation it ran in.

    Claude writes one per spawned child under the conversation's own folder,
    and the stop event names it outright. The start event does not, so it is
    composed here from the two ids the event does carry. The project folder
    is the working directory with its separators flattened, which is the
    harness's own convention and not something this file can derive another
    way.
    """
    root = Path.home() / ".claude" / "projects"
    if not root.is_dir():
        return None
    for project in root.iterdir():
        candidate = (project / conversation / "subagents"
                     / f"agent-{agent_id}.jsonl")
        if candidate.exists():
            return candidate
    return None


def _meta_for(transcript: Path) -> dict[str, Any]:
    """The sibling metadata file, or an empty reading of it.

    It carries what the start event leaves out: the one line the child was
    handed, and the child that spawned it when the spawn was nested. Absent
    or half-written is an empty dict rather than an error — it is written by
    the harness at its own pace, and a missing label costs a label.
    """
    meta = transcript.with_name(transcript.stem + ".meta.json")
    try:
        found = json.loads(meta.read_text())
    except Exception:  # noqa: BLE001
        return {}
    return found if isinstance(found, dict) else {}


def _finished(transcript: Path) -> bool:
    return bool(_meta_for(transcript).get("finished"))


# ---------------------------------------------------------------------------
# What the child has in flight
# ---------------------------------------------------------------------------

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


def tool_words(name: Any, given: Any = None) -> str:
    """A few words naming a tool call, safe to store and to draw.

    The tool's name, and for a call that carries them the short description
    its caller wrote or the program it runs. Never a command's arguments: a
    token on a command line is the ordinary shape of this hive's own calls,
    and the one way to be sure none is stored is to send no argument at all.
    """
    words = " ".join(str(name or "").split()) or "tool"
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


def _stamp(entry: dict[str, Any]) -> float | None:
    """When the harness wrote this entry, as seconds, or None."""
    try:
        return datetime.datetime.fromisoformat(
            str(entry["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return None


class InFlight:
    """The tool calls a child's transcript shows going out and not back.

    Read forward from where the last look stopped, so a long transcript is
    not re-read every five seconds. A call is in flight from the assistant
    entry that issued it until the entry carrying its result; a child that
    issues several at once has several, and one waiting on a child of its
    own has that spawn in flight for as long as it waits.
    """

    def __init__(self, transcript: Path):
        self.transcript = transcript
        self.offset = 0
        self.pending: dict[str, tuple[str, float | None]] = {}

    def read(self) -> None:
        try:
            with open(self.transcript, "rb") as handle:
                if handle.seek(0, 2) < self.offset:
                    self.offset = 0
                    self.pending.clear()
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return
        # Only whole lines: the harness may be mid-write on the last one.
        whole = data.rfind(b"\n") + 1
        self.offset += whole
        for line in data[:whole].splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("type") not in ("assistant", "user"):
                continue
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    self.pending[str(block["id"])] = (
                        tool_words(block.get("name"), block.get("input")),
                        _stamp(entry))
                elif block.get("type") == "tool_result":
                    self.pending.pop(str(block.get("tool_use_id")), None)

    def doing(self, wall: float) -> dict[str, Any]:
        """The report body: the oldest call out, or no tool at all."""
        if not self.pending:
            return {"tool": "", "reports_output": True,
                    "reports_thinking": False}
        words, began = next(iter(self.pending.values()))
        if len(self.pending) > 1:
            words = f"{len(self.pending)} tools, {words}"[:TOOL_WORDS]
        return {"tool": words,
                "tool_running_for": max(0.0, wall - began) if began else 0.0,
                "reports_output": True, "reports_thinking": False}


# ---------------------------------------------------------------------------
# The watcher
# ---------------------------------------------------------------------------

def sample(agent_id: str, conversation: str, *, now: Any = time.time,
           sleep: Any = time.sleep, wall: Any = time.time) -> str:
    """Report what the child has in flight each time its transcript grows.

    Returns why it stopped, which is what the tests pin: `finished` when the
    harness said so, `quiet` when the transcript stopped changing, `capped`
    at the hard limit, and `gone` when there was no transcript to watch.

    The growth is the whole point. A watcher that reported on its timer
    alone would hold a card spinning for a child that had hung, which is the
    one state this feature exists to tell apart from working.
    """
    began = now()
    transcript = transcript_path(conversation, agent_id)
    while transcript is None and now() - began < APPEAR_WITHIN:
        sleep(APPEAR_POLL)
        transcript = transcript_path(conversation, agent_id)
    if transcript is None:
        return "gone"
    in_flight = InFlight(transcript)
    started = now()
    last_size = -1
    last_change = started
    owed = False
    while True:
        if _finished(transcript):
            return "finished"
        moment = now()
        if moment - started >= HARD_CAP:
            return "capped"
        try:
            size = transcript.stat().st_size
        except OSError:
            return "gone"
        if size != last_size:
            last_size = size
            last_change = moment
            in_flight.read()
            owed = not report("doing", agent_id=agent_id,
                              conversation=conversation,
                              doing=in_flight.doing(wall()))
        elif owed:
            # The last report did not land, and nothing else would correct
            # the record until the transcript next grew: a child that hung
            # after a call returned would read as inside it. Sent again
            # here, by the watcher, outside the child's turn.
            owed = not report("doing", agent_id=agent_id,
                              conversation=conversation,
                              doing=in_flight.doing(wall()))
        elif moment - last_change >= QUIET_FOR and not in_flight.pending:
            # Never while a call is out: a transcript is silent for the
            # whole of a long command, and a watcher that left then would
            # leave the record saying "in flight" with nobody to correct it.
            return "quiet"
        sleep(SAMPLE_EVERY)


def _watch_detached(agent_id: str, conversation: str) -> None:
    """Leave a watcher behind and return to the turn immediately.

    Detached rather than threaded: this process is a hook and exits as soon
    as the harness has its answer, so anything inside it dies with it.
    """
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--sample",
             agent_id, conversation],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        _log(f"watcher for {agent_id} did not start: {exc}")


# ---------------------------------------------------------------------------
# The hook
# ---------------------------------------------------------------------------

def handle(event: dict[str, Any]) -> str:
    """One hook event. Returns what it did, for the log and the tests."""
    name = event.get("hook_event_name") or ""
    agent_id = str(event.get("agent_id") or "").strip()
    conversation = str(event.get("session_id") or "").strip()
    if not agent_id or not conversation:
        return "ignored"

    if name == "SubagentStart":
        kind = str(event.get("agent_type") or "")
        label, parent = "", ""
        transcript = transcript_path(conversation, agent_id)
        if transcript is not None:
            meta = _meta_for(transcript)
            label = str(meta.get("description") or "")
            parent = str(meta.get("parentAgentId") or "")
        report("spawned", agent_id=agent_id, conversation=conversation,
               kind=kind, label=label, parent=parent)
        _watch_detached(agent_id, conversation)
        return "spawned"

    if name == "SubagentStop":
        # Claude says that the child is over and does not say how it went, so
        # nothing is sent for the outcome and the record stores the ordinary
        # undescribed ending. Inventing success here would make a crash
        # indistinguishable from a clean finish.
        report("ended", agent_id=agent_id, conversation=conversation)
        return "ended"

    return "ignored"


def main() -> None:
    _load_env()
    if len(sys.argv) > 1 and sys.argv[1] == "--sample":
        if len(sys.argv) < 4:
            return
        why = sample(sys.argv[2], sys.argv[3])
        _log(f"watcher for {sys.argv[2]} stopped: {why}")
        return
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if isinstance(event, dict):
        handle(event)


if __name__ == "__main__":
    main()
