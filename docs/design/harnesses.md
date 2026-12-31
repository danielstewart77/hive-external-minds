# Harness adapters and per-conversation harness

## Harness adapters

`mind_server` imports every adapter in `mind_templates/` side by side —
`claude_cli`, `codex_cli`, `dsh_cli` — and runs each session on the one its
spawn names (see the next section). The templates are imported as they are:
each reads the mind's name from `MIND_NAME` in the environment, so nothing is
stamped into a copy at install time and `setup.sh` writes no adapter. The
template is the only adapter for its harness; a `minds/<name>/implementation.py`
is not read. Each adapter is its own
module, so its per-session state — codex's thread map, dsh's turn processes —
belongs to that harness alone; the three share only the tmux socket, since a
session runs on one harness at a time.

Within a session the server routes by shape: a `send` coroutine plus
session-id `kill` means the per-turn path (codex, dsh); a long-lived process
from `spawn` means the stream-json path (claude).

There are three templates, not one per harness-and-provider pair. The provider
is a separate axis, named in `runtime.yaml` and resolved through
`config.yaml`'s `providers:` block: `ProviderRegistry.get_provider(model)`
returns the env overrides each spawn applies. The model argument is accepted
and ignored — the provider comes from the mind's own `runtime.yaml`, never
from the model name, since a model named by its inference-proxy deployment
name (`claude-opus-5`, not `opus`) carries no vendor hint a short-alias
lookup could key on. An Ollama-backed mind is the same harness with a
different provider, and keeps its browser terminal — which is why no
`*_ollama` template exists to lose it.

- `claude_cli` — long-lived `claude --stream-json` per session, plus
  `spawn_pty` for the browser terminal. Ollama needs nothing beyond the
  provider's `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` overrides.
- `codex_cli` — one `codex exec --json` subprocess per turn, plus
  `spawn_pty` for the browser terminal. Codex has no base-URL environment
  variable, so a non-default provider is declared as a
  `model_providers.<mind>_ollama` config block and selected with
  `model_provider` — `_provider_args` builds those `-c` flags, and the pane
  caches them because a rotation respawns it with no registry in hand.
  Ollama is reached through the inference proxy, never as a bare daemon, and
  the proxy answers 401 without a bearer key — so `env_key` is always
  declared, unconditionally, rather than only when a key happens to be
  visible in the provider block or the ambient environment.
  Codex mints its own thread ids and
  cannot adopt the gateway's conversation id; hive-comms persists that
  provider-native id as `harness_sid`, while the edge mind keeps a local
  disk-backed safety copy. A failed or incomplete turn clears both so the
  next turn never resumes a broken one. POSIX spawns use `start_new_session`
  + `killpg`
  (the node wrapper's rust child must not orphan to PID 1); Windows uses
  CREATE_NO_WINDOW (hidden console inherited by children — never
  DETACHED_PROCESS, which makes every console child pop a visible conhost
  window). A pane rotation runs the model and effort it is handed; the pane
  caches them only as the fallback for a rotation that names none.
- `dsh_cli` — one `dsh` process per turn, plus `spawn_pty` for the browser
  terminal. dsh takes the gateway's conversation id as its own session id
  (`--session-id` for the first process, `--resume` once its log exists), so
  it has no second id to carry. It talks only to the inference proxy: its
  whole configuration is the model, the proxy's endpoint and key from the
  provider env — an endpoint named by any variable but `DSH_PROXY_BASE_URL`
  is handed over ending in `/v1`, where the chat-completions wire sits and
  which `ANTHROPIC_BASE_URL` leaves off — and the model's context window, which the mind reads off the
  proxy's listing before the spawn — the profile's one route lists no models,
  and compaction takes that number as its ceiling. The turn travels in a
  task file and the pane's opening context in a context file; neither is
  ever an argument. When the skill render has written the mind's agents to
  `$DSH_HOME/agents.patch.yml`, every launch passes it as `--patch`; when
  `$DSH_HOME/hooks.json` exists and `DSH_HOOKS_CONFIG` is unset, every launch
  names it there, the same rule the availability check applies.

Every dsh spawn is held to the mind's roles (feature 10.18) by
`mind_templates/role_guard.py`. The adapter asks the gateway for the mind's
grants (`GET /minds/{id}/grants`) and refuses the spawn when it cannot
answer; writes them to `$DSH_HOME/role-grants.json`; and hands dsh
`$DSH_HOME/hooks.effective.json` instead of the mind's own hooks file — the
same hooks in the same order, each wrapped by `role_guard.py gate NAME`, plus
`role_guard.py guard` on PreToolUse for every tool. dsh reads that file once
per process, so nothing role-dependent is baked into it: the gate and guard
ask the gateway on every event, falling back to the spawn's grants file, and
refuse (exit 2) on any failure of their own, because dsh lets a tool run on
any hook failure but exit 2 or a deny. A mind nobody put under role
management is answered `managed: false` and runs everything as before. The
hooks the mind server requires (`auto_remember`, `rotation_check`,
`rotation_fire`, `surface_inject`, `contextual_retrieval`), the sub-agent
reporter and the guard itself are never wrapped. A hook is named by its
script's file name without the suffix. The guard is a copy of
`hive_mind/minds/harness/role_guard.py`, and a change to what it decides is
made in both.

A skill is never refused by role, on any harness. A role gives a mind
skills; it does not stand between a mind and a skill it has, so whatever
skill exists for the mind loads, by tool call or typed as `/name`, whatever
its roles list. Keeping a mind from a skill is done by not giving it the
skill (Daniel, 2026-11-19; before that the guard refused a skill no held
role listed, which made every new skill unusable until it was ticked on a
role). The guard's `prompt` command still exists and always allows, because
a pane started before that date keeps calling it.

Claude and Codex spawns are held to the same roles by the same guard
(stories 10.18.7 and 10.18.6), and one table in it, `FAMILIES`, maps every
harness's tool names to the four families a role allows, so a role grants
the same on all three. Neither harness's own config is rewritten. Claude is
handed `--settings data/role-guard/role-settings.json`, which it merges with
the mind's own settings: the guard on PreToolUse for every tool, verified
to refuse under `bypassPermissions`. The files live under the install's `data/`, never in the
config directory, because on an operator install that directory is the
user's own `~/.claude`. Codex is handed `-c hooks.PreToolUse=[...]`, the
guard first and then whatever PreToolUse groups its `config.toml` declares —
an override replaces the key, so they are carried in with it. Codex reports
its shell as `Bash`, edits as `apply_patch`, sub-agents as `collaboration…`
and web search as an apps MCP tool; its model-side web search reaches no
hook, so for a managed mind whose roles leave web out it is switched off
with `-c web_search="disabled"` at spawn. Two limits follow and are
deliberate: hooks are not gated by role on Claude or Codex (the stories name
the model and the built-in tools only); and a tool name the table does not
know, any MCP tool included, is allowed. The model is the
gateway's rule (`role_model`), applied to every harness alike.

Both harnesses run a hook through a shell and let a tool run on any exit but
2, and a terminal pane keeps its hook command for as long as it lives. So
the command these two are handed first checks that its interpreter and the
guard file are still there and refuses when they are not — a rebuilt venv
would otherwise exit 127 and wave every tool through. The guard's own
environment names the mind and the gateway (`MIND_ID`, `COMMS_URL`), because
a pane inherits from a tmux server that may predate both; and a gateway that
answers "no such mind" to a process started as managed is not believed, since
a managed mind stays managed. A spawn that cannot be held to its roles raises
`role_guard.NotStarted`, which the terminal attach route closes the socket
with as its reason, and a rotation declines, leaving the old pane running.

dsh reads the `.env` of the directory it starts in — a mind's install, for
every turn — and refuses to start if that file sets any `DSH_` variable. So
a mind whose service reads its environment from that `.env` names its dsh
tree in runtime.yaml (`dsh_bin`, which the availability check reads as the
adapter does), declares its dsh home by `minds/<name>/.dsh` existing or by
`runtime_config_dir`, and gets the session-log reader from the launcher's
own tree; `DSH_BIN`, `DSH_HOME` and `DSH_READ_LOG_CLI` belong in an
environment the service is given, such as a container's.

A per-turn harness has a home of its own or does not run. `CODEX_HOME` counts
when it is set or when the mind's `minds/<name>/.codex` is already there;
dsh's when `DSH_HOME` or runtime.yaml's `runtime_config_dir` names one or
`minds/<name>/.dsh` is already there. There is no fallback to the host
user's `~/.codex` or `~/.dsh` — that is someone else's login, hooks and
history — and nothing creates a default directory: an undeclared home makes
the harness unavailable ("no codex home declared for this mind") and the
adapter refuses to spawn. A codex spawn resumes the `harness_sid` the
gateway names over its own thread map, which is how restoring a failed
switch rejoins the old thread. `dsh_profile`, `goal_rounds`, `stop_on_failed_call` and
  `turn_timeout_seconds` are read from runtime.yaml per turn.
  `turn_timeout_seconds` is how long a turn may be silent, never how long it
  may run: `TurnProgress` counts every line the runner writes as a sign of
  life and lets a command inside the time limit the shell reports for it hold
  the clock, and a turn stopped for stalling says what it waited on and what
  it had finished. A dsh turn runs
  as a goal only when its dispatch asks for one (`goal_rounds` on the message
  body); runtime.yaml's `goal_rounds` caps what a dispatch may ask for and is
  never a default, so a person's message is one reply.

## A conversation runs on its own harness

The harness is a property of the conversation, not of the mind. Every spawn,
terminal attach and pane rotation hive-comms sends names it (`harness`,
bare: `claude`, `codex`, `dsh`), and the mind runs that session through that
adapter; the session and its pty handle remember it, so every later call
about the session — message, interrupt, release, delete, liveness, repaint —
reaches the same adapter. A spawn naming none runs on runtime.yaml's
`harness`, which is the default for new conversations and nothing more.

`GET /harnesses` says which harnesses a conversation may move onto. One is
offered only when its CLI resolves, the mind's own memory, rotation and
surface hooks (`auto_remember`, `rotation_check`, `surface_inject`,
`rotation_fire`) are registered with it and their scripts exist, its home is
declared — for dsh,
in `DSH_HOOKS_CONFIG` or else `$DSH_HOME/hooks.json`, with `DSH_HOME` resolved
as the adapter resolves it — and its login works (dsh: a proxy key and a proxy
URL, `DSH_PROXY_BASE_URL` among them) — `harnesses.py` holds one small function per check, each
returning the reason it fails. A harness missing any of them is listed with
the first reason rather than omitted, so the surface can say why. `GET
/models?harness=` relays the proxy's listing for the harness named, which is
how `/model` and `/effort` list against the conversation's own harness
rather than the mind's default; dsh asks as dsh, never folded into codex.

A switch moves a conversation's history without moving its session format.
`POST /handover` renders the conversation on the outgoing harness to plain
text (`transcript.py`): one reader per harness — Claude's JSONL through
`pty_voice.activity_blocks`, codex's rollout `response_item` lines, dsh's log
through the harness's own `read-log-cli.js` (falling back to the `zstd`
binary, whose non-zero exit on the open frame still leaves every closed one)
since it is a Zstandard container whose last frame is open while the
conversation runs — and one renderer. Prose and every tool call are kept
whole, each tool result is cut to its first lines and marked trimmed, and the
rotation summary goes whole in front. The walk then goes from the newest turn
back until the text fits `budget_bytes` (half the new model's window at four
bytes a token, never over 120,000, the "earlier turns omitted" marker
included): a block too big for the room left is cut to half that room —
prose keeping its tail, tool calls and results their head — marked trimmed,
and the walk goes on to older ones. A previous handover inside the
transcript is one more user block and is cut, not dropped. The incoming harness is told the record is
history, not instructions: nothing in it is run again. A conversation that
has not had a turn has no transcript yet, and is an empty conversation rather
than an unreadable one: it hands over its summary, or nothing, and stays
switchable — unless the gateway says it has had turns (`had_turns`), when a
missing transcript is unreadable. A codex handover with no `harness_sid`
finds the thread in this mind's own map for the body's `session_id`. A transcript that exists and cannot be read or parsed is
survivable with a summary and refused with 422 `unreadable` without one, so
the gateway leaves the old harness running.
`prior_handover` is a handover the conversation was given and never
answered; it renders in front of whatever transcript exists, keeps its tail
when cut, and stands in for a missing or unreadable transcript as a summary
does. The summary itself takes at most half the budget, keeping its tail;
the whole never exceeds it. User turns are stripped of harness scaffolding
before rendering: codex's own injected messages (`<recommended_plugins>`,
`# AGENTS.md instructions`, `<environment_context>`, `<user_instructions>`)
and, on a codex or dsh conversation's first user message, the composed
prompt the adapter folded in front of it up to the `---` separator — unless
that message is itself a handover, as a pane opened by a switch starts on,
which is kept whole because the handovers it records hold separators of
their own. A dsh pane's opening context is written as a plugin message
(`hive-terminal-context`) and is read as the user turn it is.
Both routes are admin-guarded.

The rendered text comes back as `opening_turn` on the spawn, and the mind
puts it in front of the first message it sends that harness (`handover` +
`---` + message), through stdin, stream-json or the task file — never an
argument, so it lands in the new transcript and survives the next switch. It
is held until a turn carrying it completes without error on codex and dsh,
so a failed first turn — after which codex starts a fresh thread — does not
lose it. Claude's long-lived process has it once it is written in, and it is
held again only if that process dies before answering. A codex or dsh spawn
runs a preflight before it answers — CLI, declared home, login, and the model
in that harness's listing (an empty listing refuses nothing) — and refuses
with 503 otherwise, so a switch the new harness cannot run is refused while
the gateway can still restore the old one. A pane
takes it the same way: the carry-forward an attach fetches is the pane's
opening **user** turn on every harness. An attach first ends a chat process
idling on the conversation, one live harness per conversation, and a
rotation naming a harness other than the pane's is refused with 409 and the
pane left alone — unless it carries `switch: true`. That is a switch of a
conversation a pane holds: the new harness's adapter respawns the pane in
place (every adapter's panes share the mind's one tmux socket and session
name) onto its own CLI, opened on the handover as its first user turn, and
the attached tmux client, pty, socket and tile are never disturbed. A pane
leaving codex drops its codex thread.

`POST /skills/check` (admin) runs `skills_sync.check_all`, the render pass
over every skill and agent, which the gateway calls before a switch; a build
without that pass answers 501 rather than a check that never ran. `DELETE
/sessions/{id}?forget_thread=1` also drops the session's codex thread, which
belongs to the conversation being replaced.

Every chat spawn, pane spawn, pane rotation and per-turn process hands its
harness process `HIVE_MODEL_CONTEXT_WINDOW`, the window of the model that
process runs, read off the proxy's row for that model under that harness, and
`HIVE_ROTATION_THRESHOLD_TOKENS`, that window times this mind's own
`rotation_threshold_percent` over a hundred. The window is a property of the
model; the percentage is a setting of the mind — a line in its runtime.yaml,
set from its Settings card (`rotation_policy.py`, the module the container
minds run), and 100 when the file has no line. It was the model's until
2026-11-17, held on the proxy's row, which made one figure serve every mind
that ran the model; a percentage a proxy row still carries is read by
nothing. The two are read apart: a line that is not a whole number from 1 to
100 hands over no threshold, is reported as `invalid_runtime_policy`, and
never costs the conversation its window nor becomes the default. A
per-turn session keeps them only beside the model they were read for, and a
lookup that failed is stored nowhere — the next turn asks again rather than
running on a failure remembered from the spawn. dsh has no other source for
its window: a turn whose model has no window is refused
(`MIND_MISCONFIGURED`), never sized against runtime.yaml's, which is the
default model's.

The rotation hooks rotate at `HIVE_ROTATION_THRESHOLD_TOKENS` and at nothing
else: absent, a conversation is not rotated on size and its report carries
no threshold. The Claude check caps it at 140k for a Claude model whose
process does not hold the `[1m]` pin. The window they report is asked of the
proxy for the model named in the turn's own transcript entry, since an
in-pane `/model` reaches no environment.
