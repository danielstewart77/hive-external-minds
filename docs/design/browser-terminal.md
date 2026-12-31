# Browser terminal and terminal voice

## Browser terminal (tmux-backed)

`mind_server.py` exposes `WS /sessions/{id}/attach-pty`, bridging raw bytes
between an xterm.js tile and an interactive harness CLI — `claude`, `codex`
or `dsh`, whichever the attach's `harness` names; every template implements
`spawn_pty`. An attach naming a different harness than the pane holding the
session ends that pane first: one live harness per conversation.
**The conversation lives in tmux; a tile is a client.** `spawn_pty` starts
the CLI inside a tmux session on a dedicated socket, then attaches a `tmux
attach-session -d` client in a pty of the tile's geometry — ending the
client detaches the view without touching the conversation, and
re-attaching joins the same session rather than starting a rival CLI
process. tmux owns the screen model and history: it repaints on attach and
on live resize, which is why no scrollback ring, VT emulator, or snapshot
painter exists here. `_take_controlling_tty` (setsid + TIOCSCTTY) makes
SIGWINCH actually reach the app — without a controlling terminal a resize
sets winsize and signals nobody. The socket carries a NUL-byte heartbeat
every 5s so half-open mobile connections are detectable. A claude pane — opened or
switched onto — first answers the TUI's onboarding, workspace-trust and
bypass-permissions prompts in the mind's claude config, writing only what is
missing: `claude -p` never asks them, so a mind can run for months on a
config that has answered none, and a pane parked on one holds its seed
unsent while an Enter there answers "No, exit". For the claude
harness, `CLAUDE_CODE_DISABLE_AGENT_VIEW=1` is set in the pane: the
harness's agent view is a second session picker inside a surface that
already has one, and it re-hosts the conversation in a nested pty at the
wrong geometry. For the codex harness, a fresh terminal launches bare
`codex` (no thread id yet) rather than pre-minting one through `app-server`:
`app-server`'s `thread/start` RPC returns a thread id and an intended
rollout path without actually writing that rollout file to disk, so
`codex resume <id>` against a pre-minted id fails with "No saved session
found." A background daemon thread polls `CODEX_HOME/sessions/` for the one
new rollout file codex itself writes once the user's first real turn
begins, extracts the thread id from its filename, and reports it via the
same `harness_sid` path the per-turn chat flow uses — mirroring how that
flow already captures `thread.started` in real time. Every later reattach
launches `codex resume <id>` against that discovered id — unless that
thread's rollout no longer exists under this `CODEX_HOME` (a migration or
a redeploy onto a fresh volume left `harness_sid` and the disk safety copy
pointing at a thread minted elsewhere), in which case `_rollout_exists`
discards it and the terminal falls back to the fresh-terminal path instead
of handing back a pane that dies within a second of tmux starting it.
`app-server` has its own arg parser and rejects `--profile` outright —
unlike plain `codex`/`codex exec` invocations — so both paths read the
config profile from `CODEX_HOME`'s `config.toml` directly instead.

The process ends only on `DELETE /sessions/{id}`. A terminal is never
collected for being unattached — that is the normal state between tiles,
and a conversation must not be destroyed by its user's absence. A reaper
runs, but only to drop registry entries for terminals whose harness has
already exited. A turn in flight survives a closed tab.

The session row is exempt from hive-comms' stale-session sweep for the same
reason. That sweep skips anything holding a live subprocess, but a terminal's
harness lives in tmux where comms tracks no process for it — so the row would
look abandoned however hard the pane was being used, and suspending it closes
the next attach with 4411 while the conversation carries on behind it.
Terminal turns also keep `last_active` current through `record_turn`, which
is the only write a pty turn ever makes.

A rotation replaces the conversation, not the session and not the terminal.
The session row is permanent — the tile, its label, the turn ledger and the
`active_sessions` binding are all keyed to `sessions.id` — so what rotates
under it is the harness conversation. Rotation arms a flag that hive-comms
consumes on the conversation's next user turn, but keystrokes are raw bytes:
the terminal never calls `send_message`. What it has instead is the pane's
own `UserPromptSubmit` hook, so a terminal rotation is split in two.

`arm_rotation` *stages*: told by the hook that it is speaking for a pane,
or finding the row held by one (`terminal_held`, or a terminal owner), it
composes the carry-forward, mints a `conversation_id` it does not start, stores
both on the row and marks `rotation_armed = 2`. The pane is not touched — the
user keeps typing in the conversation they can see. The hook reports its
surface because `surface_id` cannot answer: a Telegram conversation adopted
into a terminal keeps its chat ownership while living in a pane, and arming
that for a successor row would retire the session out from under the pane
holding it. The row is asked as well because a conversation a pane holds is
also answered by chat processes — the console's message route, a model
change — and a chat process is never told it is a pane: its `HIVE_SURFACE`
is the surface the gateway names, with `terminal` and `web` served as
`console`, so its hook arms as a chat surface. Only the pane's own fire
swaps a staged rotation; `send_message` never finalizes a row a pane holds,
however it came to be armed, and its chat turns go on to the current
conversation until the pane fires. `POST /sessions/fire-rotation`,
called by the hook on the next **typed** message, is what swaps: it hands
`POST /sessions/{id}/rotate-pty` the stored seed with that message
concatenated, and `rotate_pty_session` `respawn-pane -k`s the pane onto a
fresh harness process carrying it, renaming nothing and killing nothing, so
the attached tmux client — and with it the pty, the proxied socket and the
browser tile — is never disturbed. `mind_server` repoints the pty handle's
`conversation_id`, and hive-comms writes the same id onto the same row. The user
keeps typing in the same pane under the same session id while the context
behind it resets. tmux targets are prefix-matched, so every session lookup
uses the `=` exact-match form; without it one id can answer for another's
pane.

The two armed values are not interchangeable. `1` is a chat surface,
finalized by `send_message` into a successor row; `2` is a staged terminal,
whose swap keeps the row. A staged terminal adopted by Telegram would
otherwise reach `_finalize_rotation` and be retired for a successor —
destroying the permanent session row, its label and its ledger binding,
which is the outcome in-place rotation exists to prevent. So `send_message`
tests the value rather than its truth. The reverse case is the release: only
a successful fire clears a `2`, and only the pane's own hook can fire one, so
adopting the conversation into Telegram — which kills that pane — would leave
it over its threshold and unable to rotate at all. Releasing a terminal
therefore downgrades a staged rotation to the chat value, which is the only
turn it will get from then on.

A staged rotation reaches the successor as its **opening user turn**, not as
`--append-system-prompt`: the user's own message rides in it, and a system
prompt submits nothing and reaches no transcript, so the pane would open at
an empty prompt with what they typed gone. `_seeded_pane_command`'s
`as_user_turn` picks the entry point. A fresh terminal takes its seed — a
switch's handover or a carry-forward the gateway still holds — the same way,
as the opening user turn and not as `--append-system-prompt`, because a seed
that reaches no transcript is lost again at the next switch.

The carry-forward travels in a file, never in the tmux command: a composed
prompt is tens of thousands of characters, tmux rejects a long
`respawn-pane` with "command too long", and Linux caps one argv entry at
`MAX_ARG_STRLEN` (128 KiB) regardless. The pane runs a one-line `sh -c` that
reads the seed, deletes it and `exec`s the harness with it; `_capped_seed`
trims anything past 120,000 **bytes** to its tail. Bytes, because that is
what the kernel counts: a carry-forward quoting a TUI transcript carries
box-drawing and arrows, and a few per cent of those puts 120,000 characters
over the limit — where exec fails inside the pane after tmux has returned 0
and the gateway has already written the successor's id, so the rotation is
recorded as successful on a pane that is dead. A seed that cannot be read at
all starts the harness *unseeded* rather than on an empty prompt, for the
same reason: an unseeded terminal is recoverable from the session row below,
and a dead pane is not. A mind reporting no live
terminal writes nothing at all — a fresh `conversation_id` with no process behind
it would strand the session on a conversation that was never seeded.

That file is one process's opening context and is deleted as it is read — so
until the rotated conversation's first turn lands, nothing on disk remembers
what the rotation composed. hive-comms therefore stores it on the session row
(`carry_forward`, keyed to `carry_forward_sid`) at *stage* time, minutes
before the pane is respawned and however long the user takes to reply. The
row is the only thing that outlives both the composing process and a
`skippy.service` restart in the gap. What the fire then stores is what was
actually *delivered* — the summary with the typed message on the end, not the
summary alone — because a tile that dies before that first turn completes
reattaches asking for it, and handing back the summary by itself loses the
question the user asked. A
mind starting a terminal asks `GET /sessions/{id}/carry-forward?conversation_id=`
and re-applies whatever it is owed. A completed turn clears the row — it is
the only evidence the rotation took, and from then on `--resume` carries the
context by itself — so both turn paths clear it: `record_turn` for the
terminal's Stop hook and `send_message` for a conversation adopted by a chat
surface. Each clears only a seed composed for the conversation the turn was
typed into, since composition runs for minutes and a straggling Stop child
can still be reporting a pre-rotation turn after the new seed is written.

Every clearing signal is nonetheless fire-and-forget, so the seed also
expires on its own after `CARRY_FORWARD_TTL_SECONDS`: one dropped POST would
otherwise arm it permanently, and a reattach weeks later would replay a dead
conversation's context over a live one.

The route is admin-guarded — the body is soul, recent memory and the last
exchange in one string — which is also why the column is stripped from every
bulk session listing: those answer to the service token every surface bot
holds, and a `SELECT *` would hand the same blob to all of them. A mind that
cannot reach the gateway opens an unseeded terminal rather than none, since
the transcript is the primary recovery path. A live terminal is never asked:
its harness is already running, so the answer could only be discarded, and
the round trip would delay every reattach.

Chat-surface rotation still retires the session for a successor row (there
is no pane to respawn), and `kill_session` publishes `rotated_to` on the
`session_closed` event so an attached observer reattaches via close code
**4412** with the successor id as the reason. Bare 4410 keeps its meaning:
ended, no successor.

Terminal turns also have to reach the `session_turns` ledger, which is what
`GET /sessions/late-turns` reads to fold turns typed during the rotation's
multi-minute background window into the new conversation's
`<pending-continuation>`.
`send_message` writes that ledger for chat surfaces; the pty bridge can't, so
the Stop hook POSTs each completed turn to `POST /sessions/record-turn` on
every fire when `HIVE_SURFACE=terminal`.

A staged rotation therefore spans three hook processes, none of which share
memory and any of which the respawn can kill, so the handoff is on disk under
`data/auto-remember/`, keyed by `conversation_id` (one host runs several panes
under one harness config). The Stop hook writes its marker *before* the
transcript read and the Ollama calls — those take 90 seconds to 3.5 minutes,
and staging after them meant a user who replied promptly replied into a
conversation that was not yet pending anything. Composition promotes the
marker to ready; a fire that beats it waits briefly and then gives up rather
than holding the prompt. Because the marker goes down before the work, every
way *out* of that work — a missing `mind_id`, a failed memory write, an
Ollama timeout — is a way to leave it saying "composing" with nothing left to
promote it, so the composing process drops its own marker on whichever exit
it takes. One that survived would make every later message wait on a summary
that is never coming, for a day.

The fire hook will not act on a prompt the user did not type. A finished
background agent reports in through the same prompt pipeline and fires every
`UserPromptSubmit` hook, so without that gate the pane rotates itself while
nobody is there and the successor opens on notification XML. There is no
`promptSource` on the payload to ask, so the envelope tag is the signal. Nor
will it fire while `background_tasks` — which rides on every Stop and
SubagentStop payload, and is snapshotted for the fire hook because
`UserPromptSubmit` lacks it — still lists something running: `respawn-pane -k`
kills the pane's process group and every background agent and shell in it.

It never holds the prompt. `UserPromptSubmit` gates submission, so every
second spent in this hook is a second the pane sits frozen with the message
unsent and nothing on screen saying why — and composition runs to six
minutes, which is not a wait, it is a hang. A message that beats the summary
waits seconds for it and then goes through regardless, with the rotation
still staged for the next one. Nor does the hook wait on the respawn it
triggers: it cannot both do that and report a decision back to the process
the respawn kills. The message goes to the harness running now; if the
rotation lands, that answer is replaced mid-flight, and if it doesn't, the
answer stands.

The marker is cleared by the fire that succeeds, and only by that one. A
refused or unreachable gateway leaves it staged, so the next typed turn
retries instead of paying another six minutes for a seed the row already
holds. Keeping it that long is safe because the successor runs under a
*different* conversation id and reads a different marker file — a marker
outliving the swap cannot rotate the fresh conversation away. What the
successor's own turn could collide with is a second prompt queued behind the
first, so a fire takes the marker under a claim: two respawns of one pane
onto one conversation id race over a single seed file, and the loser's
message is gone.

## Terminal voice (transcript tailing, not the pty bytes)

The tile's speaker reads assistant events off the gateway's session event
stream, and exactly one thing publishes those events — `send_message`, the
chat path. A conversation hosted in a pty therefore publishes none by
default: the pty bridge moves raw rendered bytes (ANSI, an alternate
buffer, repaints), not the structured text a speaker could read aloud.

`pty_voice.py` gives a live terminal the same voice a chat surface gets, by
tailing the harness's own transcript instead of parsing the screen — the
pane's harness's: Claude's JSONL, codex's rollout (found by the thread codex
minted, which a fresh pane only has once its first turn starts, so the search
is retried every `CODEX_SEARCH_INTERVAL_S` until it appears), or dsh's log,
which a `CompressedTailer` re-decodes whenever it grows because a compressed
stream cannot be read from an offset. The codex and dsh lines go through the
same readers the handover uses, and each sweep's reads run off the event
loop, since decoding a dsh log is a node process and finding a rollout walks
a directory tree.
`SessionVoice` keeps one `TranscriptTailer` per live terminal, swept every
`SWEEP_INTERVAL_S` (0.5s) by `mind_server`'s `_pty_voice_sweep` background
task, and posts each new prose block to `POST /sessions/{id}/pty-text` on
hive-comms via `_post_pty_text` — a best-effort call, logged at debug and
never raised, since a gateway that's down should cost one block of audio
and nothing else. The sweep runs for every live terminal regardless of
whether a tile is attached or its speaker is on; that state is the
browser's to know, and tracking it here would mean holding a copy of
per-tile UI state the mind has no way to keep current.

A tailer opens at end-of-file when it first sees a conversation (so
attaching to a session with hours of history doesn't read the past aloud),
but re-opens from the top when the conversation id under an
already-followed session changes — that's a rotation, and everything in
the new conversation is new. The speaker's diet stays prose-only: `text`
blocks are read aloud, `thinking` is skipped because the harness writes it
empty to disk regardless, and `tool_use`/`tool_result` are skipped because
reading a diff aloud isn't speech — and only blocks with no `agent` (the
mind's own, not a delegate's) are spoken, so a sub-mind's report is never
read aloud in the mind's voice. The browser strips fenced code blocks from
what it sends to the voice server (`terminal-routing.js`'s `speakable`)
while leaving them on screen, and silences an unterminated fence entirely
rather than speaking a half-written command. hive-comms gates its own
chat-path publishing on `surface` so a Telegram-driven turn isn't spoken
twice — once by `send_message`, once by the tailer reading the same
transcript.

The same sweep also drives a second, wider feed: `activity_blocks` (also in
`pty_voice.py`) reports every block a transcript entry carries — prose,
thinking, a tool call's whole input, a tool result's whole body, and the
user's own submission — each capped to `MAX_BLOCK_BYTES` (120,000, tail-first,
marked `trimmed`) by `cap_block`. `_post_pty_activity` hands one sweep's
worth to `POST /sessions/{id}/pty-activity`, deliberately separate from
`pty-text`: that route is what the tile's speaker reads, so widening it
would read tool calls aloud, while `pty-activity` reaches the dashboard's
activity feed and nothing else. Speech is posted first and never behind the
dashboard, since a hanging gateway must not delay a spoken sentence to serve
a page nobody may have open. Sub-mind work does not live in the parent
transcript: the harness gives each delegate its own
`<sid>/subagents/agent-<id>.jsonl`, writing only the dispatching `tool_use`
and the final `tool_result` into the parent, so `subagent_transcripts`
follows those files alongside the parent one and `agent_label` names the
delegate from its `agent-<id>.meta.json` (`agentType`, falling back to the
id) rather than blending its work into the mind's own.
