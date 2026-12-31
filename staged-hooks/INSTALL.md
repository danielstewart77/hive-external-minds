# Staged rotation checks — install

Hooks are per-mind files outside git, so editing one is deploying it. These
copies wait here until they are installed. Tests:
`tests/test_staged_context_hooks.py` (and `tests/test_staged_rotation_hooks.py`,
which runs the live fire hook against the staged check).

| Staged copy | Installs over | Live copy as installed (sha256) |
|---|---|---|
| `claude/rotation_check.py` | `~/.claude/hooks/rotation_check.py` | `8588235b19d824c97112968589c67fc343fbd0b948f04ed478ef0beef27f3c4f` |` |
| `codex/rotation_check.py` | `~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/rotation_check.py` | `57b07b295fe0e7b2ca30cbe42083b470c3e12cfbf4222d718f812a6e74eb9b01` |` |
| `mordecai-codex/rotation_check.py` (Mordecai's) | `~/.codex/hooks/rotation_check.py` | `291e0a10203ab47f291fb2c809e1a2ea053e72d9e07a868200e20c60eb467cbc` |` |
| `dsh/rotation_check.py` | `~/Storage/hive-edge-mind-skippy/minds/skippy/.dsh/hooks/rotation_check.py` | `b6477af5858eee9c755855917ab98677856b64a94b5605175717b0baafa9c597` |` |
| `dsh/rotation_check.py` (Hex's, on his own box) | `~/hive-edge-mind-hex/minds/hex/.dsh/hooks/rotation_check.py` | `48f1df1dc9b59a57ae4b0ab15ee512fe5421122e4c8fe47a14c60337b828be97` |` |

The container minds of the hive-mind repo on this host (Nagatha, Cypher, Bob,
Bilby, Ada) run `claude/rotation_check.py` too, at
`minds/<name>/.claude/hooks/rotation_check.py`, with the default project root
set to `/usr/src/app/minds/<name>`. Installed 2026-11-25: until then they ran
a copy from 8 November that rotated by sending the gateway `/clear`, which
deletes the session row, and a reviewer's conversation was deleted seven
seconds after it answered. Beside it go `rotation_state.py` (hive-mind's own,
`minds/harness/role_hook_scripts/`) and `rotation_fire.py` (this host's
`~/.claude/hooks/` copy), with `rotation_fire.py` wired on UserPromptSubmit
at a 320 second timeout. The Stop and StopFailure commands set `OLLAMA_URL`
to `http://host.docker.internal:11434` when it is unset, because loopback
inside a container is the container. Ada's copies, claude and codex, went in
the same evening while her container was stopped, so hers are checked on
disk and not yet run: Daniel's rule for Ada is that she is not repurposed to
a new role, not that she is left out of updates. `targets.json` lists the
five.

The same five minds run `codex/rotation_check.py`, byte for byte, at
`minds/<name>/.codex/hooks/rotation_check.py`, installed 2026-11-25 over a
copy from 8 November that also rotated by `/clear`. Beside it go hive-mind's
`rotation_state.py` and this host's codex `rotation_fire.py`, wired on
UserPromptSubmit in the mind's `config.toml` at a 30 second timeout. Two
things in the hook exist for them: it fills in from the project's `.env`
only what the process was not handed, because a container's project root is
the whole repository and that file holds the hive's credentials; and with
no summariser address in its environment a hook in a container asks
`host.docker.internal`. Not yet observed: a codex conversation on a
container mind actually crossing its threshold.

The hashes above are what is installed *now*, not what a staged copy was
edited from. `tools/stateless/hook_drift/hook_drift.py` is the thing that
answers whether they still agree — it reads `targets.json`, normalizes each
copy against its own `<MIND>_PROJECT_ROOT`, and exits 1 on any drift. The
hand-maintained version of this column went stale without anyone noticing,
which is how Hex ran a `rotation_check.py` predating the `OWNER_TYPE` to
`SURFACE` rename and stopped rotating for weeks.

Hex's dsh copy is the same staged file with its own mind name and project
root substituted (`SKIPPY` to `HEX`, the repo path to `/usr/src/app`), which
is exactly the difference `hook_drift` normalizes away.

## After the move to the one key

Every staged hook here now reads the mind's one key (`MIND_KEY`) first and the
old per-service variable second (`COMMS_BEARER_TOKEN`, `LUCENT_BEARER_TOKEN`,
`MIND_PROXY_KEY` and the harness proxy names), so a staged copy works on an
install before and after its move. The installed hook files are the operator's:
reinstall each one you have already installed by the same `cp` as its section
says (the table's "Installs over" column), then run
`tools/stateless/hook_drift/hook_drift.py` to see which still differ. The hashes
in the table change when you do.

The memory-capture and retrieval hooks (`auto_remember.sh`,
`contextual_retrieval.py`) are not staged here at all: they exist only under
`~/.claude/hooks/` and `$CODEX_HOME/hooks/`. They need no edit to keep working,
because the mind's launcher exports `LUCENT_BEARER_TOKEN`, `HIVE_TOOLS_TOKEN` and
the gateway and harness names from `MIND_KEY` into the process every hook runs
under. Moving them to read `MIND_KEY` directly is a hand edit on each machine,
listed per mind in `docs/setup/one-key-move-over.md`.

## Terminal turns that die (feature 2.1, story 2.1.14)

All four `rotation_check.py` copies now report a failed terminal turn to the
gateway (`POST /sessions/record-turn` with `died: true`, no content), so the
conversation that briefed that session is woken and told it died. A turn that
failed only on a context overflow reports nothing: the gateway rotates it and
re-sends, and the re-sent turn's own end is the stop. Not installed yet:
installing is the operator's step, after hive-data and hive-mind#427 are
merged. Until the gateway carries `died`, an installed hook's report is
ignored harmlessly. The staged hashes above change when it is installed.

## The sub-agent reporter (story 6.9.2)

`claude/subagent_report.py` is new and **not installed yet**, so
`hook_drift` reports its target `missing` until it is. That is the truthful
reading rather than a false alarm: the copy is staged and the deploy is
pending.

It tells the hive what this mind spawned, on `POST /staff/agents/events`.
That route ships in hive-mind#380 and the record it writes ships in
hive-data#18, so **comms has to be rebuilt and restarted before this hook is
installed** — against an older comms every report is a 404 the hook
swallows to `data/auto-remember/subagents.log`, which is harmless but
pointless. Restarting comms drops whatever conversation is running through
it, so it is Daniel's call.

Install, once comms carries the route:

```
cp staged-hooks/claude/subagent_report.py ~/.claude/hooks/
```

Then wire both events in `~/.claude/settings.json`. `SubagentStop` already
runs `bg_snapshot.sh`; this is a second command beside it, and
`SubagentStart` has no entry yet:

```json
"SubagentStart": [
  {"hooks": [{"type": "command",
              "command": "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/.claude/hooks/subagent_report.py"}]}
],
"SubagentStop": [
  {"hooks": [{"type": "command", "command": "bash ~/.claude/hooks/bg_snapshot.sh"},
             {"type": "command",
              "command": "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/.claude/hooks/subagent_report.py"}]}
]
```

One thing to know before installing: `~/.claude/` is one config root for
both Skippy and Daniel's own interactive `claude`, so this reports the
children of *every* Claude session on the host under Skippy's `MIND_ID`,
ad-hoc CLI sessions included. Those report a conversation this hive does not
know, so comms records them with no session and the Chief of Staff page
draws none of them — they are rows in the ledger and nothing more. If that
is unwanted, the hook is the place to filter it and `HIVE_SURFACE` is how:
`bg_snapshot.py` beside it returns early for anything that is not a
terminal.

Ada's and Bob's own `.claude/hooks/` are the remaining rollout for this
file.

## The codex sub-agent reporter (story 6.9.3)

`codex/subagent_report.py`, also staged and not installed. Codex fires the
same two events claude does — checked against the hook schemas codex 0.160.1
embeds, `subagent-start.command.input` and `subagent-stop.command.input` —
and both carry `agent_id` and `agent_type`. Neither carries anything to call
the child's work, and codex gives a child no rollout file of its own, so
this sends two states and never `working`.

Same prerequisite: comms has to carry the route first.

```
cp staged-hooks/codex/subagent_report.py \
   ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/
```

Then in that mind's `.codex/config.toml`, beside the existing
`[[hooks.Stop]]` blocks:

```toml
[[hooks.SubagentStart]]
[[hooks.SubagentStart.hooks]]
type = "command"
command = "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/subagent_report.py"

[[hooks.SubagentStop]]
[[hooks.SubagentStop.hooks]]
type = "command"
command = "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/subagent_report.py"
```

### What a child has in flight (feature 916)

Since feature 916 all three reporters say what a child has in flight: the
oldest tool call with no result yet, in a few words (the tool's name and its
caller's short description, never a command's arguments), and how long it
has run. They send it as one `doing` report of how things stand, so the
gateway has to carry that state first (hive-mind, after hive-data schema
step 19). An older gateway refuses `doing` with a 400, which the reporter
logs and the child's turn never sees.

The claude and dsh reporters read it from the child's own transcript or log
and need no new wiring: re-copy the file. The codex reporter has no log to
read and takes it from codex's tool hooks, which carry the child's
`agent_id`; add these two beside the blocks above. They run before and after
every tool call a child makes, and the reporter holds its call out to one
second there.

```toml
[[hooks.PreToolUse]]
[[hooks.PreToolUse.hooks]]
type = "command"
command = "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/subagent_report.py"

[[hooks.PostToolUse]]
[[hooks.PostToolUse.hooks]]
type = "command"
command = "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/subagent_report.py"
```

None of the three reports thinking, because none can see it while it
happens, so the hive reads their silence as quiet at thirty seconds and
stalled at two minutes. A mind left on an older copy of its reporter keeps
today's reading and is never called stalled.

Mordecai's own codex home (`~/.codex/hooks/`) and the container
codex minds — Ada, Bob, Nagatha, Bilby, Cypher — are the remaining rollout,
each needing the same two blocks in its own `config.toml`.

## The dsh sub-agent reporter (story 6.9.4)

`dsh/subagent_report.py`, installed for Skippy on 2026-11-15. dsh's Claude-dialect hook
bridge fires `SubagentStart` and `SubagentStop` for every child it spawns
(`deepseek-harness/packages/hooks/hooks-claude-code/src/index.ts`), so this
is event-driven like the other two; no turn-start launcher is needed. The
payload carries the child's id and its session log's path, and an
`agent_type` the bridge always fills with `general-purpose`, so the rest
comes from that log: the header's `parentSession` and `delegationDepth` for
nesting, `agentPreset` for the kind (else that `general-purpose`, the word
claude reports for the same default child), the `subagent/descriptor`
label (the one stamped no earlier than the child itself, since a fork's seed
copies its parent's), and the child's own last `turn/end` for the outcome —
sent only when that turn failed (`error`, `aborted`, `max-tokens`,
`blocked`, `interrupted`). `working` is sent only when the model's or a
tool's events land in an open turn, never for the child's own hooks or a
step merely starting.

Two limits. A completed turn on disk is not the harness's verdict on the
run, which can still be a failure and lives on its bus rather than in the
payload, so success is never claimed and a clean finish ends undescribed;
forwarding `stopReason` from the bridge would fix that, and it is a change
to the harness. And a continuable child woken again after it settled keeps
its id, and the hive does not reopen an ending, so only its first run is
recorded.

Both hooks detach a worker and return at once, so a slow or absent comms
never delays a spawn. Same prerequisite as the others: comms has to carry
the route first, or every report is a 404 swallowed to
`data/auto-remember/subagents.log`.

```
cp staged-hooks/dsh/subagent_report.py \
   ~/Storage/hive-edge-mind-skippy/minds/skippy/.dsh/hooks/
```

Then in that mind's `.dsh/hooks.json`, add `SubagentStart` and a second
command beside the existing `bg_snapshot.sh` under `SubagentStop`:

```json
"SubagentStart": [
  {"hooks": [{"type": "command",
              "command": "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/Storage/hive-edge-mind-skippy/minds/skippy/.dsh/hooks/subagent_report.py"}]}
],
"SubagentStop": [
  {"hooks": [{"type": "command", "command": "bash ~/Storage/hive-edge-mind-skippy/minds/skippy/.dsh/hooks/bg_snapshot.sh"},
             {"type": "command",
              "command": "~/Storage/hive-edge-mind-skippy/.venv/bin/python3 ~/Storage/hive-edge-mind-skippy/minds/skippy/.dsh/hooks/subagent_report.py"}]}
]
```

Installed for Cypher on 2026-11-22, in `minds/cypher/hooks/` of the
hive_mind checkout and registered in her `hooks/hooks.json`, which her
effective hooks file is generated from at every spawn.

When a child's brief names a board story - its board id, or the story
number in a feature run's worktree path - the label it is reported with
ends ` #<story>`, and the Chief of Staff page draws the child on that story
and takes the suffix off again. It rides in the label because that is the
one free field a report has; the hive keeps the first label it is sent, so
the brief is waited for briefly (`BRIEF_WITHIN`) before the first report.

A container mind runs it with `python3` and finds its root through
`HIVE_PROJECT_DIR` and its reader through `DSH_READ_LOG_CLI`, both already
in every container's environment. Skippy runs claude today, so the dsh minds
that matter are the remaining rollout: Stash, Ada, Bilby, Bob, Hatch and Nagatha in
their containers, Mordecai's dsh home, and Hex on his own box.

## Steps

The checks rotate only at `HIVE_ROTATION_THRESHOLD_TOKENS`, which the mind's
`mind_server` sets on every harness process: the model's `context_window`,
from the inference proxy's row, times the mind's own
`rotation_threshold_percent` line in its runtime.yaml (Daniel, 2026-11-17:
the threshold is set on the mind's Settings card, not on the proxy). A mind
whose file has no line rotates at the whole window, which is to say hardly
ever. So the order is: the line in the mind's runtime.yaml first, then the
mind restarted when it is quiet, then the hooks.

1. Check the live copies have not changed since staging; a different hash
   means merge by hand rather than overwrite:

   ```bash
   sha256sum ~/.claude/hooks/rotation_check.py \
     ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/rotation_check.py \
     ~/.codex/hooks/rotation_check.py
   ```

2. Copy each staged file over its live copy:

   ```bash
   cd ~/Storage/hive-edge-mind-skippy
   cp staged-hooks/claude/rotation_check.py ~/.claude/hooks/rotation_check.py
   cp staged-hooks/codex/rotation_check.py \
     ~/Storage/hive-edge-mind-skippy/minds/skippy/.codex/hooks/rotation_check.py
   ```

   Mordecai's is his to take: with his say-so,

   ```bash
   cp staged-hooks/mordecai-codex/rotation_check.py ~/.codex/hooks/rotation_check.py
   ```

   His live check is `~/.codex/hooks/rotation_check.py`; nothing
   under `~/Storage/hive-edge-mind-mordecai/minds/mordecai/` holds
   one. It reads his proxy key from `MORDECAI_PROXY_KEY` and the proxy from
   his `.env`'s `INFERENCE_PROXY_URL`.

3. Give every install's runtime file its `rotation_threshold_percent` line
   before the mind is restarted onto code that reads it. An install with no
   line defaults to 100, so a mind that rotated at thirty on the proxy's row
   would stop rotating early the moment it restarted:

   ```bash
   grep -H '^rotation_threshold_percent:' \
     ~/Storage/hive-edge-mind-skippy/minds/*/runtime.yaml \
     ~/Storage/hive-edge-mind-mordecai/minds/*/runtime.yaml
   ```

   Where a file has none, set it on the mind's Settings card, or append
   `rotation_threshold_percent: 30` (a bare whole number from 1 to 100, never
   quoted). An earlier revision of this step said to delete the line; that
   was when the percentage was the model's, and following it now turns early
   rotation off.

4. Register the check on failed Claude turns. In `~/.claude/settings.json`,
   add beside `"Stop"` under `"hooks"`:

   ```json
   "StopFailure": [
     {
       "hooks": [
         { "type": "command", "command": "bash ~/.claude/hooks/rotation_check.sh" }
       ]
     }
   ]
   ```

   Codex needs no registration: the codex adapter runs the Stop-registered
   check itself after a failed turn.

No hook restart: a hook is re-run on every event. A live conversation keeps
the environment its process started with, so it gets a threshold at its next
spawn, pane start or rotation.

## What changed

- The threshold is `HIVE_ROTATION_THRESHOLD_TOKENS` and nothing else: the
  mind's own percentage (its runtime.yaml line, 100 when absent) of the
  model's window from the proxy's row, computed by the mind. Absent, there is
  no threshold (no size rotation, and no `threshold` in the report). No
  percentage on the proxy's row, no `ROTATION_THRESHOLD_PERCENT`, no 30%
  default, and no 140k fallback for a Claude model with no threshold.
- The 140k cap stays on top of a threshold for a Claude model without its
  `[1m]` pin.
- The reported window is the proxy's for the model the turn ran on, read
  from the transcript (Claude `message.model`, codex `turn_context.model`).
- A count is valid only from the turn's last call and above zero. Otherwise
  the size is the last valid count plus bytes/4 of everything since,
  reported as `estimated`.
- Daniel is told once per conversation per model when a completed turn has
  no count; a real count re-arms it. Failed turns are not reported.
- A turn that failed on overflow is skipped: the gateway rotates it.
- `/sessions/context` carries `conversation_id`, `kind`, `window`, `model`
  and `has_images` besides tokens and threshold.


## Failed saves at rotation (story 952)

Each rotation check now leaves a note when a save it makes at rotation fails (a
project memory, the memory of the rotation, the record of the turn), and the
mind's next message shows it in the fresh session. The note module is
`staged-hooks/shared/save_notes.py`, a copy of hive-mind's
`minds/harness/prompt_hook_scripts/save_notes.py`. Install it beside every
`rotation_check.py` it goes with, in the same folder, or the checks log that
they cannot leave notes and carry on. For the container minds it is placed by
hive-mind's `python -m minds.harness.prompt_hooks --minds-dir <minds> --install`,
which also installs the per-message program and the after-turn save that show
and write the same notes. Installing the rotation check alone does not make a
mind show notes: the per-message program must be the one from hive-mind pull
request 446 or later.

## One staged program for every kind of mind (story 954)

Each staged program now serves a mind that reads its key from a key file or
from its environment, a mind in a container or on its own machine, and a mind
with a folder of its own. `rotation_check.py` and `subagent_report.py` in
`claude`, `codex`, `dsh` and `mordecai-codex` read the key from the file
`MIND_KEY_FILE` names at every run (a file that is unreadable or holds no key
is named in the log, never the key, and `MIND_KEY` is used); the dsh
`rotation_check.py` also skips a sub-agent's turn (it must never rotate the
mind's own conversation), asks `host.docker.internal` for the summariser inside
a container and its own machine's otherwise, takes its notify root from
`HIVE_PROJECT_DIR` or `/usr/src/app` in a container, and marks the run it starts
for the README review with both names the after-turn savers skip.

`cp` cannot install these, because a copy carries its own mind's name and root.
Use the installer, which writes each mind's copy with the identity its existing
copy declares, keeps what it replaces beside it as `<name>.before-install-<UTC date and time>`,
adds `save_notes.py` beside a rotation check, and says first, for every copy,
which lines the copy being replaced has that the staged one lacks (all of them, before anything is written, with anything shaped like a key blanked):

```
python3 -m tools.stateless.hook_drift.install_staged --mind bob          # dry run
python3 -m tools.stateless.hook_drift.install_staged --mind bob --install
python3 tools/stateless/hook_drift/hook_drift.py                          # then the check
```

`--path` picks one target by its exact path. A target on another host is named
and left to be installed there. A new copy with no existing one needs a `root` in
its manifest entry; the installer refuses to guess one.

The README review at rotation (`_audit_claude_md`) is in every staged program
and reviews the `CLAUDE.md` at the mind's own root, so a mind that has it keeps
it by the root its copy declares.

Stash (story 954) is checked against the hive's own tracked programs. A target with
`"source": "hive"` is read from the hive-mind checkout named by `hive_dir` in the
manifest (or `--hive-dir`); its staged path is relative to that folder and may not
leave it. Besides her three dsh programs and three memory programs, the check now
holds her after-turn saver (`hooks/auto_remember.sh`) and the wrapper that starts
the per-message program (`hooks/contextual_retrieval.sh`, staged here as
`staged-hooks/stash/contextual_retrieval.sh`). Nothing checks the programs under
`.dsh/role-hooks`; they belong to the roles.
