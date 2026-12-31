---
name: add-hive-tool
description: Add a new tool to the hive-tools API service. Use when extending the body (gmail / calendar / browser / linkedin / docker) with a new external integration. Covers router file, dependencies, Dockerfile, server wiring, HITL seed rows, container rebuild, and end-to-end verification.
argument-hint:
- tool-name
harness:
  claude:
    tools: Read, Write, Edit, Bash
    user-invocable: true
---

# Add a tool to hive-tools

## Overview

hive-tools is the body service (its own repo, cloned at `<hive-tools-root>`), port 9421. It exposes an HTTP API that clients (containerised Hive Mind minds, bare-metal operator minds, future callers) reach with a bearer token. Each tool — gmail, calendar, browser, linkedin, docker — is a FastAPI router under `tools/` that gets included in `server.py`. HITL approval is enforced per route via the `hitl_gate(<tool_name>)` dependency.

This skill walks the full procedure for adding a new tool. **The non-obvious step is giving each gated route its shipped mode in `_DEFAULT_HITL_SETTINGS`** — every `hitl_gate(...)` name is auto-registered at startup, but at mode `on`, so a read left out of the seed list prompts for approval on every call.

## When to use

- Adding a new external integration (e.g., `slack`, `notion`, `stripe`)
- Splitting an existing tool into a new namespace
- Migrating an MCP tool into hive-tools

## Decision: which routes are HITL-gated?

Apply this matrix to every route you write:

| Route shape | HITL gate? | Why |
|---|---|---|
| **Write** — sends, posts, modifies external state | `Depends(hitl_gate("tool_name"))` | Default deny — the operator approves writes |
| **Read** that returns user-readable data (emails, events, docs) | `Depends(hitl_gate("tool_name"))` with `mode=off` in seed | Listed in management UI, no live prompts |
| **Read** that's pure metadata / status (health, list-of-things) | `Depends(require_api_token)` only | Auth-gated, no HITL, not in management UI |
| **Action that introduces external content** (web nav, search, fetch) | `Depends(hitl_gate(...))` mode=on | Prompt-injection surface — treat as write |

The `tool_hitl_settings` row uses **the exact string** passed to `hitl_gate(...)` — those have to match. Convention: `<service>_<verb>` (e.g., `gmail_send_email`, `browser_navigate`).

## Procedure

### Step 1 — Write the router

Create `<hive-tools-root>/tools/<service>.py` following the template:

```python
"""<Service> FastAPI router."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from auth_api import require_api_token
from hitl import hitl_gate

log = logging.getLogger(__name__)

router = APIRouter(prefix="/<service>", tags=["<service>"])


class SomeWriteBody(BaseModel):
    field: str


@router.post("/action")
async def do_action(
    body: SomeWriteBody,
    caller: str = Depends(hitl_gate("<service>_action")),
) -> Any:
    # business logic, return a dict
    return {"status": "ok"}


@router.get("/info")
async def get_info(
    caller_mind: str = Depends(require_api_token),
) -> Any:
    return {"data": ...}
```

Match the conventions used by existing routers (`tools/gmail.py`, `tools/browser.py`).

### Step 2 — Update `requirements.txt`

Add any new pip dependencies. Keep the file alphabetically grouped where possible.

### Step 3 — Update `Dockerfile` (only if system-level deps are needed)

E.g., for Playwright we added Chromium and ran `playwright install --with-deps chromium`. Most tool additions don't need this.

### Step 4 — Wire the router in `server.py`

In `server.py` find the `# Include tool routers` block and append:

```python
    try:
        from tools.<service> import router as <service>_router

        app.include_router(<service>_router)
    except ImportError:
        pass
```

The `try/except ImportError` lets the server start even if the new tool's deps aren't installed — important for staged rollouts.

### Step 5 — Seed HITL settings in `hitl.py`

This is the step that's easy to miss. Open `<hive-tools-root>/hitl.py` and find `_DEFAULT_HITL_SETTINGS`. Add a section for your tool, listing **every** `tool_name` you used in `hitl_gate(...)`:

```python
    # <Service> writes — on
    ("<service>_action", "on", 15),
    # <Service> reads — off (listed in UI but not gated)
    ("<service>_info_listed", "off", 15),
```

Convention: `mode="on"` for writes/state-change/external-content. `mode="off"` for safe reads. Timeout `15` minutes is the standard sudo timeout (matches every existing entry).

**Routes that use `require_api_token` directly do NOT get a row** — they're not HITL-managed and the management UI deliberately doesn't list them.

### Step 6 — Build the container

```bash
cd <hive-tools-root>
docker compose build hive-tools
```

For tool additions that don't change Dockerfile, the build is fast (cached layers). Playwright-style additions take a few minutes.

### Step 7 — Restart the container

```bash
docker compose up -d hive-tools
```

This recreates the container with the new image, preserving the data volume (`./data`).

### Step 8 — Seed the live DB (only if it can't wait for a restart)

The store is the hive's Postgres (`tools.tool_hitl_settings`). At startup hive-tools runs `seed_default_hitl_settings()` (the `_DEFAULT_HITL_SETTINGS` rows) and then `sync_tool_registry()` (every other `hitl_gate` name, at mode `on`), both insert-if-absent — so the restart in step 7 seeds new rows and never overwrites a mode the operator changed. To seed *immediately* without a restart, insert directly:

```bash
docker exec hive-tools python3 -c "
import asyncio, os, asyncpg
async def seed():
    conn = await asyncpg.connect(os.environ['HIVE_DATABASE_URL'])
    for tool_name in ['<service>_action_a', '<service>_action_b']:
        await conn.execute(
            'INSERT INTO tools.tool_hitl_settings (tool_name, mode, sudo_timeout_minutes) '
            'VALUES (\$1, \$2, \$3) ON CONFLICT DO NOTHING', tool_name, 'on', 15)
    await conn.close()
asyncio.run(seed())
print('seeded')
"
```

### Step 9 — Verify

Three checks:

```bash
# 1. Health
curl -sf http://localhost:9421/health

# 2. New routes are mounted. /openapi.json is disabled on purpose, so ask a
#    route directly with no token: 401 means it is mounted, 404 means it is not
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:9421/<service>/<route>

# 3. Management UI rows present
docker exec hive-tools python3 -c "
import asyncio, os, asyncpg
async def show():
    conn = await asyncpg.connect(os.environ['HIVE_DATABASE_URL'])
    for r in await conn.fetch(\"SELECT tool_name, mode FROM tools.tool_hitl_settings WHERE tool_name LIKE '<service>_%'\"):
        print(r[0], r[1])
    await conn.close()
asyncio.run(show())
"
```

Then refresh `/tools` in the browser — the new entries should appear.

## Common pitfalls

| Pitfall | Symptom | Fix |
|---|---|---|
| Left a read out of `_DEFAULT_HITL_SETTINGS` | Auto-registered at mode `on`: every call waits for approval | Step 5, then set its mode on `/tools` (the seed never overwrites an existing row) |
| `tool_name` mismatch between `hitl_gate(...)` and seed entry | UI shows entry; tool calls 401 or 500 unexpectedly | Make the strings byte-identical |
| Forgot `try/except ImportError` around router include | Server fails to start when deps are missing | Match the existing wrapper pattern in `server.py` |
| Built image but didn't recreate container | New routes don't appear | `docker compose up -d hive-tools` (not just `restart`) |
| Edited `hitl.py` but the container has the old image | Live DB doesn't get the new rows | Rebuild and recreate (steps 6–7), or step 8 |

## Notes

- hive-tools doesn't mount source code into the container — it's COPIED at build time. Always rebuild after editing.
- The `tools/<service>.py` filename should match what `server.py` imports (`from tools.<service>`).
- Pydantic v2 schemas — use `BaseModel` from `pydantic`. Optional fields with defaults; no need for `Optional[...]` wrappers.
- For HITL UX: `mode="on"` triggers a Telegram approval prompt before the request fires. `mode="off"` lists in the UI but bypasses the prompt. `mode="sudo"` (where supported) is "approve once for N minutes."
