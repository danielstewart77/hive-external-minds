# Moving an existing edge mind onto its one key

A mind has one key: the single value it uses for inference, the gateway, the
memory store and the tools. The person pastes it into the hive console when the
mind is made; it is the same value the console registered with each service.
A mind cannot have an old key and a new key both working, so moving a mind that
already runs on per-service keys is: have the console replace the mind's key
(this registers the one key everywhere), then follow the steps below on the
machine. Nothing here starts, stops or restarts anything for you.

A fresh install needs none of this: `./setup.sh --key <the key>` (or its
prompt) writes the key to a file of its own and the old lines are never created.

## Before you start

- The hive must already accept the one key (the gateway, memory store and tools
  at the version that carries it). Until then keep the old lines in `.env`.
- This checkout is on the version of hive-edge-minds that carries this change,
  and its `.venv` has the surfaces installed from `requirements.txt`
  (`scripts/upgrade-surfaces.sh`).

## The steps, in order

1. Put the key in a file of its own, not in `.env`. Run `./setup.sh` again with
   the same flags plus `--key` (or type it at the prompt): it writes the key to
   `~/.config/hive-edge-minds/<name>/key` (`MIND_KEY_DIR` names another folder;
   keep it outside this checkout), the folder mode 0700 and the file 0600,
   through a temp file renamed into place, and stamps `MIND_KEY_FILE=<that path>`
   into `.env`. A `MIND_KEY` line an older setup left in `.env` is moved into the
   file and removed. A key file already there is never replaced by setup.
2. Delete these lines from `.env`: `COMMS_BEARER_TOKEN`, `LUCENT_BEARER_TOKEN`,
   `HIVE_TOOLS_TOKEN`, any `MIND_PROXY_KEY`, `ANTHROPIC_AUTH_TOKEN`,
   `OPENAI_API_KEY` and `DSH_API_KEY`, and any per-mind proxy variable such as
   `<NAME>_PROXY_KEY`. Leave `MIND_ID`, `MIND_NAME`, `COMMS_URL`, the URLs, and
   every outside credential (`TELEGRAM_BOT_TOKEN`, `DISCORD_BOT_TOKEN`,
   `GH_TOKEN`, SMTP, `X_BEARER_TOKEN`, `COINGECKO_API_KEY`,
   `WAKE_WORD_BEARER_TOKEN`). `REMOTE_ADMIN_TOKEN` does not stay in a mind's
   `.env` (that file is the mind's own environment, and the token opens an SSH
   bridge to other hosts): if you run `services/remote_admin.py`, give it the
   token in its own environment file, and delete the line from the mind's. A `COMMS_ADMIN_BEARER_TOKEN` or `MIND_ADMIN_TOKEN` line
   left in a mind's `.env` is read by nothing now; delete it.
3. In a container install, remove any line of your own `docker-compose.yml`
   that maps a per-mind variable onto a harness name (for example
   `OPENAI_API_KEY: ${MORDECAI_PROXY_KEY}`); the launcher now sets the harness
   names from `MIND_KEY`, and `env_file: .env` already passes it in. A systemd
   unit and the Windows task need no change: they read `.env`.
4. A codex mind: `OPENAI_API_KEY` is set from the one key at start, but codex
   also needs its proxy profile in `$CODEX_HOME/config.toml` (a provider block
   whose `env_key` is `OPENAI_API_KEY`, selected by `CODEX_PROFILE`). Without a
   profile codex falls back to `auth.json` in `CODEX_HOME`, which is a personal
   login and is not billed to the mind. Where `CODEX_HOME` is shared with a
   person's own codex, the key must come from the mind's process environment,
   never from the shared `config.toml`. A dsh mind needs nothing extra: the
   launcher supplies `DSH_API_KEY`, and `.env` must not set any `DSH_` variable. The launcher sets each harness name only when `.env` (or the unit or compose environment) also names that harness's endpoint: `ANTHROPIC_AUTH_TOKEN` with `ANTHROPIC_BASE_URL`, `OPENAI_API_KEY` with `OPENAI_BASE_URL`, `DSH_API_KEY` with `DSH_PROXY_BASE_URL` (or the others dsh reads). Keep those lines; a mind whose endpoint comes only from `config.yaml` provider settings must carry the key line there as before.
5. Reinstall the hooks, as `staged-hooks/INSTALL.md` says under "After the move
   to the one key". The memory-capture and retrieval hooks live only under the
   mind's own `~/.claude/hooks/` and `$CODEX_HOME/hooks/` and are not in git, so
   this repository cannot change them. They keep working without being touched
   because the launcher exports the old names from `MIND_KEY` into the mind's
   process; reinstall them only if you want them reading `MIND_KEY` directly.
6. Restart the mind yourself (this is the operator's step). Then check, in
   order: the mind registers with the gateway (its row shows in the console),
   a turn completes, a memory writes (`specs/skills/remember`), and a tool call
   runs.

## Provider env blocks must not carry a key

A provider's `env` block in `config.yaml` is applied over the mind's
environment when a turn spawns, so a placeholder there wins over the one key.
The shipped `config.yaml.example` ollama provider no longer sets
`ANTHROPIC_AUTH_TOKEN` or `OPENAI_API_KEY`. If your own `config.yaml` was copied
from the old example, delete those two lines from the provider; the harness
then gets the one key from the mind's environment, which the launcher sets only when
`.env` (or the unit or compose environment) names the endpoint, so for an ollama
mind put `ANTHROPIC_BASE_URL` (and `OPENAI_BASE_URL` for codex) in `.env`; an
endpoint named only in the `config.yaml` provider block does not count.

## What stays, until the hive retires the old keys

Every reader looks at `MIND_KEY` first and takes the old variable only if
`MIND_KEY` is unset. So a mind whose `.env` has not been moved keeps running on
the old lines, unchanged. The old names are never used to fill in `MIND_KEY`,
and an admin value is never used as the mind's key (the gateway admin
fallback in `mind_server.comms_credential`, `notify.py` and the config route is
a separate, older rule left alone here).

## Going back

Put the old lines back in `.env`, delete the `MIND_KEY_FILE` line and the key
file; the mind runs on the old keys again, provided the hive still accepts them.

## Replacing the key afterwards, and a mind on another machine

The console writes a mind's key file itself only for a mind on the machine the
console runs on. A mind on another machine (this one) is changed by a person:
after the key is replaced on the hive console, put the new key in this mind's
key file, written beside it and renamed into place (`printf '%s\n' "$KEY" >
key.tmp && chmod 600 key.tmp && mv key.tmp key`; never edit it in place, a
reader could see half a key). **No restart:** the mind re-reads the file at its
next request and at each spawn. Until then its requests are refused by the hive,
which already accepts only the new key. A file that is missing, empty or not the
shape of a key never replaces the key the mind already has (the fault is logged
once, never the key); a turn already running, a terminal already open and a hook
already started keep the key they were given until they end.

## The old key is not revoked everywhere when a key is replaced

Replacing a key on the hive console refuses the old one at the hive's gateway,
memory store and tools the moment it lands. It does not reach: a copy of the old
key still in this machine's `.env`, a unit or compose file you have not
rewritten; any process that already read it and has not been restarted; the
inference proxy, where the old key keeps billing until whoever runs the proxy
revokes it there; and anywhere else somebody copied it. Until each is dealt with,
the old key survives there. A mind that reads its key file takes the new key at
its next request or turn without a restart.

## Changes made from the console, and updating the mind first

A person's change to this mind goes to the gateway, not to the mind: the gateway
decides who may make it and delivers it with the credential it presents to this
mind on every call. The mind accepts that credential and its own key, nothing
else; a person's key or an operator mind's key sent straight to it is refused
with 401 and it asks nobody.

- **Update the edge mind to this release before expecting console changes to
  work.** A mind not yet on this code still asks the gateway about the owner's
  key and answers its owner "could not ask the gateway".
- The gateway must be able to reach the mind's registered address; a delivery it
  cannot make fails at the console.
- No key but the mind's own is stored on this machine: no person's key and no
  other mind's key is written to `.env`, the key file or anywhere else here.
