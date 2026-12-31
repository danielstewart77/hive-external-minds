#!/usr/bin/env python3
"""SubagentStart / SubagentStop hook for codex: what this mind spawned.

Story 6.9.3. Codex fires the same two events claude does and carries, in
both payloads, `agent_id` and `agent_type` — checked against the hook
schemas codex 0.160.1 embeds (`subagent-start.command.input` and
`subagent-stop.command.input`). What it does not carry is anything to call
the child's work, and what it does not have at all is a per-child
transcript: codex gives a child no rollout file of its own and its message
bodies are encrypted.

So this reporter never sends `working`: there is no transcript to watch
grow, and a record claiming it would be wrong even on the occasions it
happened to be true — the page draws that state as activity somebody
observed.

What codex does say (feature 916) is when a child's tool call goes out and
when it comes back: its `PreToolUse` and `PostToolUse` payloads carry the
child's `agent_id` beside `tool_name` and `tool_use_id` (the
`pre-tool-use.command.input` schema codex 0.160.1 embeds). The two are kept
in a small file per child and what is in flight is sent as it then stands,
one report of how things are rather than a "started" and a "finished", so a
report that is lost is cured by the next. A call made by the mind itself,
which carries no `agent_id`, is not this hook's business: the gateway sees
the mind's own turn. Thinking is not reported; codex shows none of it here.

    spawned   the start event, with the kind and no label
    doing     a child's tool call going out or coming back: what is in flight
    ended     the stop event, with no outcome

**The tool hooks run before and after every tool call a child makes**, so
they are held to a much shorter timeout than the two that run once.

**Which conversation.** Two ids are in reach and they are not the same
thing. The payload's `session_id` is the thread id codex minted for itself,
which comms stores as a `harness_sid`; `HIVE_SESSION_ID` is the gateway's
own session id, which the mind sets on every codex process it spawns. The
gateway's own id is preferred because it names a conversation directly
rather than through a column with no unique constraint. Whichever is used,
both events of one child use the same one — they run in the same process
environment — which matters because the conversation is part of the child's
stored identity.

Environment: `MIND_ID`, `COMMS_URL`, `COMMS_BEARER_TOKEN`, and
`HIVE_SESSION_ID` when the gateway spawned this process; filled in from the
mind's `.env` for whatever the hook's shell was not given, as
`rotation_check.py` beside this file does it.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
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

#: How long one call to comms may take. The start hook runs inside the turn
#: that is spawning the child, so a recording problem must not become a
#: conversation problem.
TIMEOUT = 5.0

#: How long a report from a tool hook may take. It runs before and after
#: every tool call a child makes, so a slow recorder would be paid for on
#: each one.
TOOL_TIMEOUT = 1.0

#: Where the calls a child has out are kept between its hooks, one small file
#: per child. Each hook is its own process, so nothing else can remember.
IN_FLIGHT_DIR = LOG_DIR / "subagents-in-flight"

#: The longest the words naming a tool call may be. The hive stores no more.
TOOL_WORDS = 60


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

    The file never wins: a pane is handed its own environment at spawn and
    those values are specific to one conversation, where the file is one per
    host.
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


def conversation_of(event: dict[str, Any]) -> str:
    """The id this child's conversation is reported under.

    The gateway's own session id when the mind put one in the environment,
    because it names a conversation directly; otherwise the thread id codex
    minted, which comms resolves through a column carrying no unique
    constraint and is therefore the weaker claim.
    """
    gateway = (os.environ.get("HIVE_SESSION_ID") or "").strip()
    if gateway:
        return gateway
    return str(event.get("session_id") or "").strip()


def report(state: str, *, agent_id: str, conversation: str,
           kind: str = "", doing: dict[str, Any] | None = None,
           timeout: float | None = None) -> bool:
    """Send one event. True when comms took it, False on anything at all.

    Every failure is a False and a log line, never an exception: the caller
    is a hook inside somebody's turn and the turn matters more.
    """
    mind_id = (os.environ.get("MIND_ID") or "").strip()
    if not (mind_id and agent_id and conversation):
        _log(f"skipped {state}: mind={mind_id!r} agent={agent_id!r} "
             f"conversation={conversation!r}")
        return False
    url = os.environ.get("COMMS_URL", "http://127.0.0.1:8426").rstrip("/")
    request = urllib.request.Request(
        f"{url}/staff/agents/events",
        data=json.dumps({
            "agent_id": agent_id,
            "state": state,
            "mind_id": mind_id,
            "conversation": conversation,
            "kind": kind,
            "label": "",
            **(doing or {}),
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization":
                f"Bearer {_mind_key() or os.environ.get('COMMS_BEARER_TOKEN', '')}",
        },
        method="POST")
    try:
        with urllib.request.urlopen(request,
                                    timeout=timeout or TIMEOUT) as answer:
            return 200 <= answer.status < 300
    except urllib.error.HTTPError as exc:
        _log(f"{state} {agent_id}: comms refused {exc.code}")
    except Exception as exc:  # noqa: BLE001 - a hook never raises
        _log(f"{state} {agent_id}: {type(exc).__name__} {exc}")
    return False


def _in_flight_file(conversation: str, agent_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{conversation}.{agent_id}")
    return IN_FLIGHT_DIR / f"{safe}.json"


def note_tool(event: dict[str, Any], *, conversation: str, agent_id: str,
              out: bool, now: float) -> dict[str, Any]:
    """Record one call going out or coming back; return what is now in flight.

    Read, changed and written under a lock, because a child that issues
    several calls at once runs several of these hooks at once. The words are
    the tool's name alone: nothing of what it was called with is kept.
    """
    path = _in_flight_file(conversation, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = " ".join(str(event.get("tool_name") or "").split()) or "tool"
    name = "".join(c for c in name if c.isprintable())[:TOOL_WORDS]
    call = str(event.get("tool_use_id") or "")
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        try:
            pending = json.loads(handle.read() or "{}")
        except ValueError:
            pending = {}
        if not isinstance(pending, dict):
            pending = {}
        if out:
            # A call that names itself is kept under its own id. One that
            # does not is kept under a key of its own all the same: under
            # the tool's name two calls at once would be one entry, and the
            # first to return would take the other with it.
            pending[call or f"{name}#{now!r}#{len(pending)}"] = [name, now]
        elif call:
            pending.pop(call, None)
        else:
            unnamed = next((key for key, (words, _) in pending.items()
                            if words == name), None)
            pending.pop(unnamed, None)
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(pending))
    if not pending:
        return {"tool": "", "reports_thinking": False}
    words, began = next(iter(pending.values()))
    if len(pending) > 1:
        words = f"{len(pending)} tools, {words}"[:TOOL_WORDS]
    return {"tool": words, "tool_running_for": max(0.0, now - float(began)),
            "reports_thinking": False}


def handle(event: dict[str, Any], *, now: Any = time.time) -> str:
    """One hook event. Returns what it did, for the log and the tests."""
    name = event.get("hook_event_name") or ""
    agent_id = str(event.get("agent_id") or "").strip()
    conversation = conversation_of(event)
    if not agent_id or not conversation:
        return "ignored"

    if name in ("PreToolUse", "PostToolUse"):
        try:
            doing = note_tool(event, conversation=conversation,
                              agent_id=agent_id, out=name == "PreToolUse",
                              now=now())
        except Exception as exc:  # noqa: BLE001 - a hook never raises
            _log(f"{name} {agent_id}: {type(exc).__name__} {exc}")
            return "ignored"
        report("doing", agent_id=agent_id, conversation=conversation,
               doing=doing, timeout=TOOL_TIMEOUT)
        return "doing"

    if name == "SubagentStart":
        report("spawned", agent_id=agent_id, conversation=conversation,
               kind=str(event.get("agent_type") or ""))
        return "spawned"

    if name == "SubagentStop":
        # No outcome, for the same reason claude's reporter sends none: the
        # payload says the child is over and not how it went. It does carry
        # the child's last message, which is the content of the work and
        # deliberately outside this feature - and a message having arrived
        # is not the same as the work having gone well.
        report("ended", agent_id=agent_id, conversation=conversation,
               kind=str(event.get("agent_type") or ""))
        try:
            _in_flight_file(conversation, agent_id).unlink(missing_ok=True)
        except OSError:
            pass
        return "ended"

    return "ignored"


def main() -> None:
    _load_env()
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if isinstance(event, dict):
        handle(event)


if __name__ == "__main__":
    main()
