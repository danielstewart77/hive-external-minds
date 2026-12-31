# CLAUDE.md

This file provides guidance to Claude Code when working in this repository.

## Project Overview

**hive-edge-minds** is a single-mind installation of the
[hive-mind](https://github.com/danielstewart77/hive-mind) system: one AI mind
on one machine, connected to a hive's shared services (the `hive-comms`
gateway and `hive-lucent` memory containers) over HTTP+bearer. The repo ships
machinery only — a mind's identity (`minds/<name>/`, `souls/<name>.md`,
`.env`, `config.yaml`) is per-host and gitignored.

An edge mind declares a **role** (`operator` — full host access by design;
`sandboxed` — connected but not operating the machine) and a **deployment**
(`systemd`, `container`, or `windows-task`). `setup.sh` scaffolds the mind
from `minds/example/` and emits the matching installer. It never runs sudo
and never starts anything.

### Process model

One deployment unit runs **one Python process**
(`launch_mind_server_and_bots.py`), hosting the mind backend and the surface
bots in-process via `asyncio.gather()`:

- `mind_server.app` — the mind's local backend (HTTP + pty-attach WS)
- `hive_surfaces.telegram_bot` / `hive_surfaces.discord_bot` — surface clients

```
                ┌──────────────────────────────────────────────────┐
                │  the edge mind  (one Python process)             │
                │                                                  │
   Telegram ──► │  telegram_bot ──► COMMS_URL ──► mind_server.app  │
                │              (hive-comms)            │           │
                │                                      │  spawns   │
                │                       claude / codex subprocess  │
                │                                                  │
                │  memory hooks ──► HTTP+bearer ──► hive-lucent    │
                └──────────────────────────────────────────────────┘
```

## Conversation ids have exactly one origin

hive-comms mints the conversation id when the session row is written. Every
spawn is handed that id: `--resume` when a transcript exists, `--session-id`
when it's the conversation's first process. A mind handed no id raises
rather than inventing one. Surfaces therefore share one conversation by
construction. Codex additionally reports its own thread id, which hive-comms
stores separately as `harness_sid` and returns on every spawn and terminal
attach; the session's identity remains the gateway's id.

## Project instructions per harness

Claude reads `CLAUDE.md`; codex reads `AGENTS.md` and ignores `CLAUDE.md`
entirely. `AGENTS.md` is therefore a tracked symlink to `CLAUDE.md` — one
source, both harnesses. Codex resolves no `@path` imports inside it, so there
is no split-file equivalent of `CLAUDE.local.md` at the repo root; a codex
mind's per-install notes go in `$CODEX_HOME/AGENTS.md`, which codex loads
alongside the repo file.

## Design references

Everything below is the machinery's behaviour in one place each. Read the
file named *before* changing anything it covers — these documents are the
only record of why a thing is built the way it is, and an edit made without
them re-introduces a bug someone already paid for. Each is read on demand;
none is loaded into a session by default.

- `docs/design/harnesses.md` — before touching an adapter in
  `mind_templates/`, a provider, a model or effort argument, a spawn, a
  handover, a transcript render, `GET /harnesses`, or `GET /models`.
- `docs/design/browser-terminal.md` — before touching `attach-pty`, tmux,
  a pane respawn, in-place rotation staging or firing, the carry-forward
  seed, or terminal voice and the activity feed.
- `docs/design/skill-sync.md` — before touching `skill_reference.py`,
  `skills_sync.py`, `mind_files.py`, a rendered skill or agent, or
  `specs/skills/`.
- `docs/design/surfaces.md` — before touching the Telegram or Discord
  surface, `hive_surfaces` configuration, the gateway claim and adoption,
  cross-surface pickup, or the surface-token routes.
- `docs/design/runtime-config.md` — before touching `runtime.yaml`, the
  `/runtime` and `/runtime/settings` routes, the model context window,
  voice engine selection, `/host`, or `/symbols`.
- `docs/design/session-auth.md` — before touching the `/sessions` guard,
  the session token, the mind's key, or any refusal code on that path.
- `docs/design/rotation.md` — before touching the rotation check hooks,
  overflow classification, or the rotation marker.

## Identity convention

| Variable | Purpose |
|---|---|
| `MIND_NAME` | Display label for logs, paths, tmux session names. **Never written to the hive's memory.** |
| `MIND_ID` | UUID generated once by `setup.sh`, stamped on the mind's KG node. The `mind_id` field on every memory write. |

## Memory architecture

Sessions are throwaway; the hive's KG and vector store carry weight across
rotations. Capture is per-turn via a Stop hook (pure bash + jq + curl,
detached subshell); retrieval is three-tier (standing / initial prime /
contextual per-turn). Live hooks are per-mind files at the harness
user-config level (`~/.claude/hooks/`), outside git; their tracked, tested
staged copies (rotation checks, sub-agent reporters) live in
[`staged-hooks/`](staged-hooks/), with `staged-hooks/INSTALL.md` and
`tools/stateless/hook_drift/` covering install and drift. Full design:
[`docs/memory-system/`](docs/memory-system/). Data classification:
[`specs/data-classes/`](specs/data-classes/).

## Key design principles

1. **One process, not many** — simpler ops, one log stream.
2. **Memory is the continuity layer** — the Stop hook is the orchestrator.
3. **Hooks > orchestrators** — bash + jq + curl beats a subagent triad for
   per-turn capture.
4. **Per-process env isolation** — env vars set per subprocess, never
   globally.
5. **Harness-native operations first** — before writing code, ask whether
   Bash / Edit / Write / curl / sqlite3 / docker can do it directly. See
   [`specs/harness-native-operations.md`](specs/harness-native-operations.md).

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest        # zero failures is the bar
```

Tests land with code changes — not optional, not a follow-up.

## Adding new tools

Preferred pattern is **stateless**: a standalone script under
`tools/stateless/<name>/` with argparse + JSON stdout, wired to the harness
via a skill. Editable without restart, no process state, no registration
step. Only reach for a persistent service when the tool genuinely needs a
long-lived connection.
