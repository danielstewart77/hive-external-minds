# Configuration

## config.yaml

Non-secret settings live in `config.yaml`. Copy `config.yaml.example` to get started.

```yaml
server_port: 8420
default_model: sonnet

providers:
  anthropic: {}
  ollama:
    env:
      ANTHROPIC_AUTH_TOKEN: "ollama"
      ANTHROPIC_BASE_URL: "http://<ollama-host>:11434"
    api_base: "http://<ollama-host>:11434"

scheduled_tasks:
  - cron: "0 7 * * *"
    voice: true
    prompt: "Run /7am"
  - cron: "0 13 * * *"
    voice: false
    prompt: "Run /1pm"
  - cron: "0 3 * * *"
    voice: false
    prompt: "Run /3am"
```

### Fields

| Field | Default | Description |
|---|---|---|
| `server_port` | `8420` | Gateway HTTP port |
| `default_model` | `sonnet` | Model alias offered as the default when none is specified |
| `providers` | — | Provider configs (see [Providers](providers.md)) |
| `models` | — | Map of model alias → provider name |

There is no idle timeout to configure: a browser terminal is never reaped
for inactivity, and ends only when it is explicitly closed.

## Secrets

All application secrets live in the repo's `.env` (mode 600, gitignored). Loaded into the process environment at startup by systemd's `EnvironmentFile=` (live service) or python-dotenv (stateless tools / tests). See [`specs/secret-management.md`](../../specs/secret-management.md) for the full spec.

### Reading Secrets

```python
import os
token = os.environ["TELEGRAM_BOT_TOKEN"]
```

Or via the thin `core/secrets.py::get_credential(key)` wrapper, retained so a future switch to a real secret store is a one-place change.

### Common keys

| Key | Used by |
|---|---|
| `ANTHROPIC_API_KEY` | Claude CLI subprocesses |
| `TELEGRAM_BOT_TOKEN` | Telegram client |
| `MIND_KEY_FILE` | The file that holds the mind's one key (inference, gateway, memory store and tools): mode 0600, in a folder only this mind reads, outside the checkout. Written by `setup.sh --key`; re-read at each request, so a replaced key needs no restart; see `docs/setup/one-key-move-over.md` |
| `MIND_KEY` | The same key as an environment value: read only when there is no key file (an install made before key files) |
| `COMMS_BEARER_TOKEN`, `LUCENT_BEARER_TOKEN`, `HIVE_TOOLS_TOKEN` | Old per-service keys. Read only when `MIND_KEY` is unset; remove once moved over |

## Environment Variables (Per-Container)

Each container receives only the env vars it needs. Set in `docker-compose.yml`:

| Var | Containers | Purpose |
|---|---|---|
| `HIVE_MIND_SERVER_URL` | bots | Gateway URL |
| `VOICE_SERVER_URL` | bots | Voice server URL |
| `WHISPER_MODEL` | voice-server | Whisper model size |
| `TTS_BACKEND` | voice-server | TTS engine: `chatterbox` (default) or `bark` |
| `VOICE_REF_DIR` | voice-server | Directory containing per-mind `{voice_id}.wav` reference clips |
