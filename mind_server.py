"""Minimal mind container server.

Manages the harness processes (claude CLI, codex CLI, dsh) through the
adapters in ``mind_templates/``, one per harness, imported side by side.

Does NOT contain: broker, mind registry, secret storage,
session database, or any nervous system component. Sessions are
tracked in-memory only.
"""

import asyncio
import fcntl
import functools
import importlib
import json
import logging
import os
import re
import secrets
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

import code_symbols
import harnesses
import host_metrics
import models_api
import pty_voice
import rotation_policy
import runtime_config
import runtime_settings
import mind_files
import mind_key
import skills_sync
import transcript
from mind_templates import chat_surface, role_guard
from hive_surfaces import github_token
from hive_surfaces import token_store as surface_token

from hive_logging import configure_logging, install_fastapi_logging, log_event, log_if_slow

log = configure_logging("mind-server")

# The mind's one key (MIND_KEY, written once by setup.sh) is handed to the old
# per-service names before anything reads them, so the harness binaries and the
# per-mind hook copies outside git keep finding what they read. Without it
# nothing changes: an install not yet moved over runs on its old variables.
# .env is read first: a mind started by hand from a shell has nothing else
# putting MIND_KEY or the endpoint names into its environment.
from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent / ".env")
mind_key.refresh()
mind_key.apply_environment()

MIND_ID = os.environ.get("MIND_ID")
if not MIND_ID:
    log.error("MIND_ID environment variable is required")
    sys.exit(1)

MIND_NAME = os.environ.get("MIND_NAME")
if not MIND_NAME:
    log.error("MIND_NAME environment variable is required")
    sys.exit(1)

PROJECT_DIR = Path(__file__).resolve().parent

# A mind on its one key holds nothing else: the file it used to make for itself
# as a second secret is deleted at start.
try:
    runtime_config.retire_session_token_file(MIND_NAME)
except ValueError:
    pass

def _boot_default_harness() -> str:
    """The harness a session runs on when its spawn names none."""
    try:
        named = runtime_config.load_runtime(MIND_NAME).get("harness")
    except ValueError:
        named = ""
    return harnesses.normalise(named) or "claude"


def _load_adapters() -> dict:
    """Every harness adapter, side by side, keyed by bare harness name.

    A conversation names the harness it runs on, and this one server runs
    every one of them. The templates are the adapters, imported as they are —
    each reads the mind's name from the environment, so there is no
    install-time copy to drift from them.
    """
    adapters: dict = {}
    for name in harnesses.NAMES:
        try:
            adapters[name] = importlib.import_module(f"mind_templates.{name}_cli")
        except Exception:
            log.exception("Could not load the %s adapter", name)
    return adapters


_DEFAULT_HARNESS = _boot_default_harness()
_ADAPTERS = _load_adapters()
if _DEFAULT_HARNESS not in _ADAPTERS:
    log.error("No %s adapter for mind: %s", _DEFAULT_HARNESS, MIND_NAME)
    sys.exit(1)
# The default harness's adapter. Kept as its own name because it is the one a
# session runs on when nothing says otherwise.
impl = _ADAPTERS[_DEFAULT_HARNESS]
log.info("Loaded adapters for mind %s (%s): %s, default %s", MIND_NAME, MIND_ID,
         ", ".join(sorted(_ADAPTERS)), _DEFAULT_HARNESS)


class UnknownHarness(ValueError):
    """A spawn named a harness this mind has no adapter for."""


def _adapter(harness: str | None = None):
    """The adapter a session on this harness runs through."""
    name = harnesses.normalise(harness) if harness else _DEFAULT_HARNESS
    if not name:
        raise UnknownHarness(f"Unknown harness: {harness!r}")
    if name == _DEFAULT_HARNESS:
        return impl
    adapter = _ADAPTERS.get(name)
    if adapter is None:
        raise UnknownHarness(f"This mind has no {name} adapter")
    return adapter


def _session_harness(session_id: str) -> str:
    """The harness a live session runs on, as its spawn named it."""
    session = _sessions.get(session_id)
    if session and session.get("harness"):
        return session["harness"]
    handle = _ptys.get(session_id)
    if handle is not None and handle.harness:
        return handle.harness
    return _DEFAULT_HARNESS

app = FastAPI(title=f"Mind Server: {MIND_ID}", docs_url=None, redoc_url=None, openapi_url=None)
install_fastapi_logging(app, log, component="mind-server")

# In-memory session tracking — no database
_sessions: dict[str, dict] = {}  # session_id -> {"proc": process, "model": str, ...}

# NS gateway URL — for secrets API calls
_NS_URL = os.environ.get("HIVE_MIND_SERVER_URL", "http://server:8420")

# Per-mind config directory (tmpfs, writable)
_CONFIG_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", "/home/hivemind/.claude-config"))

# Host credentials (read-only mount from host's ~/.claude)
_HOST_CREDS = Path("/home/hivemind/.host-claude/.credentials.json")

# Mind-specific skills source (from minds/<name>/.claude/ in the project)
_MIND_SKILLS_SRC = PROJECT_DIR / "minds" / MIND_NAME / ".claude"


def _setup_config_dir():
    """Set up the per-mind CLAUDE_CONFIG_DIR.

    The config dir is bind-mounted from minds/<name>/.claude/ (read-write).
    Skills and agents are already there. We only need to copy the host's
    auth credentials into it.
    """
    import shutil

    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["CLAUDE_CONFIG_DIR"] = str(_CONFIG_DIR)

    # Copy host credentials for auth
    target_creds = _CONFIG_DIR / ".credentials.json"
    if _HOST_CREDS.exists():
        if not target_creds.exists() or _HOST_CREDS.stat().st_mtime > target_creds.stat().st_mtime:
            shutil.copy2(str(_HOST_CREDS), str(target_creds))
            target_creds.chmod(0o600)
            log.info("Copied credentials to %s", target_creds)
    else:
        log.warning("Host credentials not found at %s — mind will need manual auth", _HOST_CREDS)

    # Log what skills are available
    skills_dir = _CONFIG_DIR / "skills"
    if skills_dir.exists():
        skill_count = len([d for d in skills_dir.iterdir() if d.is_dir()])
        log.info("Mind %s has %d skills available", MIND_ID, skill_count)
    else:
        log.warning("No skills directory found at %s", skills_dir)


# Run config setup immediately (before FastAPI starts, before harness spawns)
_setup_config_dir()


async def _fetch_secrets_on_startup():
    """Fetch all scoped secrets from the NS and inject into environment.

    Queries the NS for which secrets this mind is allowed to access,
    then fetches each one. No hardcoded secret list — the scoping
    policy in the NS determines what's available.
    """
    import aiohttp

    # Map secret key names to environment variable names
    _ENV_MAP = {
        "gh_oauth_token": "GH_TOKEN",
        "mcp_auth_token": "MCP_AUTH_TOKEN",
    }

    try:
        async with aiohttp.ClientSession() as http:
            # 1. Get the list of secrets this mind is scoped for
            async with http.get(
                f"{_NS_URL}/secrets/scopes/{MIND_NAME}",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    log.debug("Could not fetch secret scopes (status=%d)", resp.status)
                    return
                scopes = await resp.json()
                secret_keys = scopes.get("secret_keys", [])

            if not secret_keys:
                log.debug("No secrets scoped for mind %s", MIND_ID)
                return

            # 2. Fetch each scoped secret
            for key in secret_keys:
                try:
                    async with http.get(
                        f"{_NS_URL}/secrets/{key}",
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            value = data.get("value")
                            if value:
                                env_name = _ENV_MAP.get(key, key.upper())
                                os.environ[env_name] = value
                                log.info("Secret %s loaded into %s", key, env_name)
                except Exception:
                    log.debug("Could not fetch secret %s", key)

            log.info("Loaded %d secrets for mind %s", len(secret_keys), MIND_ID)
    except Exception:
        log.debug("Could not connect to NS for secrets (NS may not be ready yet)")


def comms_credential() -> str:
    """The bearer this mind presents *to comms*: its one key and nothing else.

    `MIND_KEY` first, then the old name `COMMS_BEARER_TOKEN`. There is no
    administrator key to fall back to; a mind whose key is refused is refused.
    """
    mind_key.refresh()
    return mind_key.resolve("COMMS_BEARER_TOKEN")


def _log_key_refused(route: str) -> None:
    """One line when the gateway refuses this mind's key. No second attempt."""
    log.warning("%s: this mind's key was refused (401)", route)


async def _register_with_broker() -> str:
    """Publish this mind's runtime.yaml to the broker's registry, once.

    Every boot, not just the install. `register_mind` upserts on `mind_id`,
    so this is the reconciliation step that makes the file authoritative:
    a broker row edited out of band, a rebuilt broker database, or a mind
    moved to a new address all converge on what the file says. The console
    writes the file before it writes the row, so a config edit survives the
    restart that follows it.

    Never fatal. A mind that can't reach comms still serves its own
    sessions. Returns the outcome so `_registration_loop` can decide what a
    failure means — "registered", "retry" (unreachable or broker-side
    error), "rejected" (the broker refused the payload or the token; trying
    again sends the same thing), or "skipped" (not configured to register).
    """
    import aiohttp

    comms_url = os.environ.get("COMMS_URL", "").rstrip("/")
    token = comms_credential()
    if not comms_url or not token:
        log.error(
            "No COMMS_URL or comms credential: skipping broker "
            "self-registration, so the gateway will never learn this mind's "
            "session credential and every call it makes here will be refused"
        )
        return "skipped"
    try:
        payload = runtime_config.registration_payload(MIND_NAME)
    except ValueError as exc:
        # A file mid-write or momentarily unreadable must not end
        # registration for the process lifetime; only absent comms
        # configuration is a decision rather than a moment.
        log_event(
            log, "mind.register.failed", level=logging.WARNING,
            mind_id=MIND_ID, error=str(exc),
        )
        return "retry"
    try:
        async with aiohttp.ClientSession() as http:
            async with http.post(
                f"{comms_url}/broker/minds",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=False,
            ) as resp:
                # Only a 2xx is a registration. aiohttp would otherwise
                # follow a redirect, downgrade the POST to a GET against
                # the (unauthenticated) listing route, and report the 200
                # as success while registering nothing.
                if resp.status >= 500:
                    log_event(
                        log, "mind.register.failed", level=logging.WARNING,
                        mind_id=MIND_ID, status=resp.status,
                    )
                    return "retry"
                if resp.status == 401:
                    _log_key_refused("POST /broker/minds")
                if not 200 <= resp.status < 300:
                    log_event(
                        log, "mind.register.rejected", level=logging.WARNING,
                        mind_id=MIND_ID, status=resp.status,
                    )
                    return "rejected"
    except Exception as exc:
        log_event(
            log, "mind.register.failed", level=logging.WARNING,
            mind_id=MIND_ID, error_type=type(exc).__name__,
        )
        return "retry"
    log_event(
        log, "mind.registered", mind_id=MIND_ID, mind_name=payload["name"],
        model=payload["model"], harness=payload["harness"],
        gateway_url=payload["gateway_url"],
    )
    return "registered"


async def _registration_loop(
    *,
    initial_delay: float = 1.0,
    max_delay: float = 60.0,
    heartbeat: float = 300.0,
    sleep=asyncio.sleep,
) -> None:
    """Keep this mind registered for as long as it runs.

    A bare-metal mind boots with systemd and wins the race against the
    compose stack on every reboot; a single registration attempt against a
    comms container that isn't up yet leaves the mind off the registry until
    someone restarts it. Unreachable or erroring comms is retried with
    doubling delays capped at `max_delay`. A rejection — comms refusing the
    payload or the key — retries at the slow heartbeat cadence rather
    than stopping: this registration is the only channel by which the gateway
    learns the credential the mind now demands back, so a loop that gives up
    leaves a mind that refuses every call the gateway makes, until somebody
    restarts it. Retrying once every `heartbeat` is not noise, it is the only
    thing that heals a comms bearer rotated while the mind was up.

    `skipped` does stop it: no `COMMS_URL` or no key configured is not
    a condition retrying can change.

    After a success the loop keeps going as a heartbeat: re-registering
    every `heartbeat` seconds converges a broker row that was rebuilt or
    edited out from under the file.
    """
    delay = initial_delay
    while True:
        outcome = await _register_with_broker()
        if outcome == "skipped":
            log_event(
                log, "mind.register.loop_stopped", level=logging.WARNING,
                mind_id=MIND_ID, outcome=outcome,
            )
            return
        if outcome == "rejected":
            # The gateway cannot learn this mind's credential, so it cannot
            # call this mind at all. Keep saying so, slowly.
            log_event(
                log, "mind.register.rejected", level=logging.ERROR,
                mind_id=MIND_ID,
            )
            await sleep(heartbeat)
            continue
        if outcome == "registered":
            delay = initial_delay
            await sleep(heartbeat)
        else:
            await sleep(delay)
            delay = min(delay * 2, max_delay)


@app.on_event("startup")
async def startup_secrets():
    await _fetch_secrets_on_startup()
    asyncio.ensure_future(_registration_loop())
    # Terminals outlive their sockets, so something has to collect the
    # entries left behind by a harness that has exited.
    asyncio.ensure_future(_reap_dead_ptys())
    _start_pty_repaint_sweep()
    asyncio.ensure_future(_pty_voice_sweep())
    asyncio.ensure_future(_skills_check_at_start())


@app.get("/health")
async def health():
    return {"mind_id": MIND_ID, "status": "ok", "sessions": len(_sessions)}


async def _authorize_admin(request: Request) -> JSONResponse | None:
    """Guard a configuration route (settings, files, skills, tokens, models,
    host status, diagnostics, symbols). None means the caller may proceed.

    Accepts exactly two callers (feature 834, requirements 23, 25 and 26): the
    gateway, shown by the credential it presents to this mind on every call
    (the session credential), and this mind itself with its own key. No
    person's key and no other mind's key is accepted, and the gateway is asked
    about nothing: the console and operator minds send a change to the
    gateway, which decides who may make it and delivers it here.

    This reverses the earlier rule that the session credential was not
    accepted on these routes: it is held only by the gateway and this mind and
    opens no other mind, while the owner's key sent to every mind is gone.

    What the gateway shows this mind is made from this mind's own key, so a
    mind with no key has none and answers every caller 503, never open; a
    wrong value is 401.
    """
    own = comms_credential()
    presented = _presented_bearers(request)
    if own and any(runtime_config.tokens_match(t, own) for t in presented):
        return None
    expected = runtime_config.session_token(MIND_NAME)
    if expected and any(runtime_config.tokens_match(t, expected) for t in presented):
        return None
    if not own:
        return JSONResponse(
            {"error": "no key configured on this mind"}, status_code=503
        )
    return JSONResponse({"error": "unauthorized"}, status_code=401)


def _offered_protocols(request) -> list[str]:
    """The subprotocols a WebSocket client offered, in order."""
    return [
        token.strip()
        for token in request.headers.get("Sec-WebSocket-Protocol", "").split(",")
        if token.strip()
    ]


def _presented_bearers(request) -> list[str]:
    """Every credential a caller offered, header and subprotocol alike.

    A browser cannot set headers on a WebSocket handshake, so the subprotocol
    is the only channel a direct attach has; the gateway's proxy uses the
    header. Both the bare token and a `bearer.`-prefixed one count, because
    the other minds in the hive accept the bare form and a console that works
    against one mind must work against all of them.
    """
    offered = _offered_protocols(request)
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        offered.insert(0, header[7:].strip())
    return [
        token[7:] if token.startswith("bearer.") else token for token in offered
    ]


def _negotiated_protocol(request) -> str | None:
    """Which subprotocol to echo back, preferring one that is not a secret.

    The handshake needs *a* protocol echoed or a browser that offered any will
    fail it outright. But whatever is echoed lands in the response headers and
    in the reverse proxy's logs, so a client offering
    `["bearer.<token>", "hive.terminal"]` gets the second one back and its
    credential stays on the request side. A client offering only its
    credential still gets that echoed — a usable terminal beats a tidy log —
    which is why the gateway's proxy uses the header instead.
    """
    offered = _offered_protocols(request)
    for protocol in offered:
        if not protocol.startswith("bearer."):
            return protocol
    return offered[0] if offered else None


def _authorize_gateway(request) -> JSONResponse | None:
    """Guard a route the gateway calls for this mind's own conversations:
    `/models`, `/harnesses`, `/handover`, `/skills/check`, asked while it
    switches a conversation's model or harness. It presents this mind's
    session credential there, as on `/sessions`. This mind's own key is also
    accepted, and checked first, so a mind that cannot read its own session
    credential still answers it. No hive-wide administrator key opens
    anything here. Configuration routes use `_authorize_admin`, which admits the same two."""
    own = comms_credential()
    if own and any(
        runtime_config.tokens_match(t, own) for t in _presented_bearers(request)
    ):
        return None
    return _authorize_session(request)


def _authorize_session(request) -> JSONResponse | None:
    """Guard a session route. None means the caller may proceed.

    Accepts this mind's session token — the gateway, which is its only real
    caller — or this mind's own key, so the console or the operator can reach
    a wedged session directly.

    What the gateway shows is made from this mind's one key. A mind that holds
    no key refuses every call from outside with 503 rather than serving open.
    """
    expected = runtime_config.session_token(MIND_NAME)
    if not expected:
        return JSONResponse(
            {"error": "this mind holds no key, so it takes no session call"},
            status_code=503,
        )
    presented = _presented_bearers(request)
    own = comms_credential()
    accepted = [expected] + ([own] if own else [])
    for token in presented:
        for candidate in accepted:
            if runtime_config.tokens_match(token, candidate):
                return None
    # Logged here, because the guard is the outermost middleware and its
    # refusal never reaches the request logger below it. Without this line a
    # mind whose broker row holds a stale token refuses every call the gateway
    # makes and `journalctl -u skippy.service` shows nothing at all — the
    # evidence lives only on the gateway's side of the wire.
    log.warning(
        "Refused a session request with no valid credential (%s offered)",
        len(presented),
    )
    return JSONResponse({"error": "unauthorized"}, status_code=401)


async def _refuse_session_websocket(websocket, denial: JSONResponse) -> None:
    """Refuse a WebSocket attach with a real HTTP status.

    A pre-accept `close()` presents to the gateway as HTTP 403 — which is also
    what a mind whose build predates the terminal routes answers — so the
    denial response is what keeps "refused your credential" from being read as
    "has no terminal".
    """
    try:
        await websocket.send_denial_response(denial)
    except (RuntimeError, AttributeError):
        await websocket.close(code=4401, reason="unauthorized")


@app.middleware("http")
async def _guard_session_routes(request: Request, call_next):
    """Require this mind's credential on every `/sessions` HTTP route.

    One middleware rather than a decorator per route: a session route added
    later cannot ship open by being forgotten, and `DELETE /sessions/{id}`
    matters as much as the message route. The config surface is untouched —
    `/runtime`, `/skills`, `/files` and `/models` use the configuration guard (the same two callers).
    """
    # `scope["path"]` and not `request.url.path`: Starlette builds that URL
    # from the *Host header* plus the path and re-splits it, so a Host value
    # carrying a "/" or a "#" moves the route out of `.path` while the router
    # — which reads the scope — still matches it and runs the handler. One
    # character in a header the client controls, and every session route on
    # this mind answers unauthenticated.
    if request.scope.get("path", "").startswith("/sessions"):
        denied = _authorize_session(request)
        if denied is not None:
            return denied
    return await call_next(request)


@app.get("/runtime")
async def get_runtime(request: Request):
    """This mind's runtime configuration, as the console renders it.

    Admin-guarded, like the write beside it. This route served open to
    anything that could reach the port, under a comment three lines up in the
    middleware claiming it kept its guard — so every field the allowlist
    admits was readable by anyone on the LAN, and the allowlist is the only
    thing that was standing between that and the next field somebody added.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        return {"configuration": runtime_config.public_runtime(MIND_NAME)}
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.patch("/runtime")
async def patch_runtime(request: Request):
    """Set this mind's provider, default model, voice and speech engine.

    The console pushes here rather than reaching into a bind-mounted file,
    so a mind on another host configures exactly like one in this stack.
    Sessions already running keep the model they spawned with; the next one
    the gateway creates uses this.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    # Any subset of the fields the console writes, at least one. A voice is
    # settable without restating the model, and a model still lands with its
    # provider in one write so a mind never holds a provider that lacks it.
    fields = {}
    for field in runtime_config.CONSOLE_FIELDS:
        value = str(body.get(field) or "").strip()
        if value:
            fields[field] = value
    if not fields:
        return JSONResponse(
            {"error": f"one of {', '.join(sorted(runtime_config.CONSOLE_FIELDS))} required"},
            status_code=400,
        )
    model = fields.get("default_model", "")
    provider = fields.get("provider", "")
    harness = fields.get("harness", "")
    # A provider alone would leave this mind on an upstream that does not host
    # its model. The fields are individually optional so a voice can be set
    # without restating a model, but these two still travel together.
    if provider and not model:
        return JSONResponse(
            {"error": "provider requires the default_model it hosts"},
            status_code=400,
        )
    # Likewise the default harness and its model. New conversations start on
    # the pair, so a harness written beside a model it cannot run is a mind
    # whose next conversation is refused — and the check is against the
    # harness being written, not the one the file holds now.
    if harness:
        bare = harnesses.normalise(harness)
        if not bare:
            return JSONResponse({"error": f"Unknown harness: {harness}"}, status_code=400)
        if not model:
            return JSONResponse(
                {"error": "harness requires a default_model that harness offers"},
                status_code=400,
            )
        try:
            offered = {
                str(row.get("name"))
                for row in await models_api.build_catalog(MIND_NAME, harness=bare)
            }
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, status_code=502)
        if model not in offered:
            return JSONResponse(
                {"error": f"{bare} does not offer {model}"}, status_code=409,
            )
        fields["harness"] = harnesses.template_name(bare)
    # The window travels with the model, in the same write, asked of the proxy
    # because this mind holds the key the proxy answers for. A window that
    # cannot be read refuses the whole write: zero is no window rather than a
    # small one, and leaving the previous model's figure beside the new model
    # reports room the conversation does not have. A model whose window
    # nobody knows is not one this mind can be pointed at.
    if model:
        # A malformed name is the caller's mistake and answers as one, before
        # the proxy is asked about a model that could never be written.
        if not runtime_config.WRITABLE_FIELDS["default_model"].fullmatch(model):
            return JSONResponse(
                {"error": "default_model contains unsupported characters"},
                status_code=400,
            )
        window = await _declared_context_window(model, harness or None)
        if not window:
            return JSONResponse(
                {"error": f"the context window of {model} could not be read from "
                          "the inference proxy; nothing was written"},
                status_code=502,
            )
        fields["model_context_window"] = str(window)
    try:
        configuration = runtime_config.update_runtime_fields(MIND_NAME, fields)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"error": f"could not write runtime.yaml: {exc}"}, status_code=500)
    log_event(
        log, "mind.runtime.updated", mind_id=MIND_ID,
        default_model=model or None, provider=provider or None,
        harness=fields.get("harness") or None,
        voice=fields.get("voice") or None,
        voice_engine=fields.get("voice_engine") or None,
    )
    return {
        "saved": True,
        "configuration": {
            k: configuration[k] for k in runtime_config.PUBLIC_FIELDS if k in configuration
        },
    }


async def _declared_context_window(model: str, harness: str | None = None) -> int | None:
    """The chosen model's context window, as this mind's proxy reports it."""
    return (await _declared_model_limits(model, harness))[0]


async def _declared_model_limits(
    model: str, harness: str | None = None,
) -> tuple[int | None, int | None]:
    """The model's window and this mind's rotation threshold in tokens.

    The window is asked of the listing for the harness the model runs under,
    since that is the listing the model was picked from. The threshold is
    this mind's own ``rotation_threshold_percent`` of that window — the line
    in its runtime.yaml, set from its Settings card, 100 when there is no
    line — and is None unless the window is known and the line, if present,
    is a percentage. The two are read apart, so a line that is not a
    percentage costs the threshold and never the window. An unreachable proxy
    yields (None, None) rather than raising, and nothing here remembers the
    answer: a failed lookup is asked again next time rather than standing in
    for either figure.
    """
    if not model:
        return None, None
    try:
        rows = await models_api.build_catalog(MIND_NAME, harness=harness)
    except Exception:
        return None, None
    for row in rows:
        if str(row.get("name")) != model:
            continue
        window = row.get("context_window")
        if not (isinstance(window, int) and window > 0):
            return None, None
        policy = rotation_policy.read_policy(runtime_config.runtime_path(MIND_NAME))
        return window, rotation_policy.effective_threshold(window, policy["percentage"])
    return None, None


async def _settings_payload(loaded: dict) -> dict:
    """The settings panel's view, with the threshold the percentage comes to.

    Every figure here is the one a new conversation on the default model
    would be spawned with, read the way a spawn reads it: the percentage off
    the file by path, so a file that parses to nothing is no percentage here
    as it is there, and the window off the proxy's listing now. The copy of
    the window the file took when the model was saved does not stand in — a
    model the proxy no longer lists would be shown a threshold no
    conversation is given.
    """
    view = runtime_settings.settings_view(loaded)
    policy = rotation_policy.read_policy(runtime_config.runtime_path(MIND_NAME))
    model = str(loaded.get("default_model") or "")
    harness = harnesses.normalise(str(loaded.get("harness") or "")) or None
    window = await _declared_context_window(model, harness)
    view.update({
        "rotation_threshold_percent": policy["percentage"],
        "rotation_policy_error": policy["error"],
        "model": model or None,
        "context_window": window,
        "rotation_threshold_tokens": rotation_policy.effective_threshold(
            window, view["rotation_threshold_percent"]),
        "rotation_threshold_status": "known" if window is not None else "unavailable",
    })
    return view


def _limit_kwargs(window: int | None, threshold: int | None) -> dict:
    """The adapter kwargs that carry a model's window and threshold, when known."""
    extra: dict = {}
    if window:
        extra["context_window"] = window
    if threshold:
        extra["rotation_threshold"] = threshold
    return extra


@app.get("/runtime/settings")
async def get_runtime_settings(request: Request):
    """The settings panel: every control this mind's harness honours.

    Admin-guarded like the write. The payload is built from the declared
    schema rather than from the file's own keys, so a field this repo has not
    chosen to publish cannot leak by being added to the file.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        loaded = runtime_config.load_runtime(MIND_NAME)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return await _settings_payload(loaded)


@app.patch("/runtime/settings")
async def patch_runtime_settings(request: Request):
    """Write the settings panel's values into this mind's runtime.yaml."""
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    values = body.get("settings")
    if not isinstance(values, dict) or not values:
        return JSONResponse(
            {"error": "settings must be a non-empty object"}, status_code=400
        )
    try:
        loaded = runtime_config.update_settings(MIND_NAME, values)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse(
            {"error": f"could not write runtime.yaml: {exc}"}, status_code=500
        )
    log_event(log, "mind.settings.updated", mind_id=MIND_ID, settings=sorted(values))
    return {"saved": True, **await _settings_payload(loaded)}


@app.get("/models")
async def get_models(request: Request):
    """What this mind's own proxy key may address.

    Admin-guarded like every other configuration route: the listing names this
    mind's reachable deployments, which is a map of what its credential
    unlocks — not something to hand out on a port that answers across the LAN.
    """
    denied = _authorize_gateway(request)
    if denied is not None:
        return denied
    # The listing for the harness named — a conversation's own, which may not
    # be this mind's default. Unnamed, the default.
    named = request.query_params.get("harness") or ""
    if named and not harnesses.normalise(named):
        return JSONResponse({"error": f"Unknown harness: {named}"}, status_code=400)
    try:
        return {"models": await models_api.build_catalog(
            MIND_NAME, harness=harnesses.normalise(named) or None)}
    except Exception as exc:  # noqa: BLE001
        log_event(log, "mind.models.failed", level=logging.WARNING,
                  mind_id=MIND_ID, error=str(exc))
        return JSONResponse({"error": str(exc)}, status_code=502)


@app.get("/harnesses")
async def get_harnesses(request: Request):
    """Every harness, offered or not and why, and the default for new ones.

    A harness is offered only when its CLI, this mind's hooks for it and its
    login are all present here — the gateway asks before it lets a
    conversation move onto one. Admin-guarded like `/models`: the reasons name
    this machine's paths and what it is missing.
    """
    denied = _authorize_gateway(request)
    if denied is not None:
        return denied
    try:
        default = str(runtime_config.load_runtime(MIND_NAME).get("harness") or "")
    except ValueError:
        default = _DEFAULT_HARNESS
    checked = await asyncio.to_thread(harnesses.report, default)
    # A harness this server could not load an adapter for runs nothing,
    # whatever the machine has installed.
    for row in checked["harnesses"]:
        if row["available"] and row["name"] not in _ADAPTERS:
            row.update(available=False, reason="this mind could not load its adapter")
    return checked


@app.post("/skills/check")
async def post_skills_check_all(request: Request):
    """Merge every in-place skill edit and render every reference everywhere.

    The gateway runs this before it switches a conversation to another
    harness, so the incoming harness finds the mind's skills in its own form.
    The pass itself is `skills_sync.check_all`; a build without it refuses
    rather than answering a check that never ran.
    """
    denied = _authorize_gateway(request)
    if denied is not None:
        return denied
    check_all = getattr(skills_sync, "check_all", None)
    if not callable(check_all):
        return JSONResponse(
            {"error": "this mind's build has no skill render pass"}, status_code=501
        )
    try:
        return await asyncio.to_thread(check_all)
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)


def _dsh_spawn_cwd() -> str:
    """Where dsh turns run, as dsh records it — its sessions are filed by it."""
    adapter = _ADAPTERS.get("dsh")
    spawn_cwd = getattr(adapter, "_spawn_cwd", None)
    return spawn_cwd() if callable(spawn_cwd) else str(PROJECT_DIR)


@app.post("/handover")
async def post_handover(request: Request):
    """A conversation on the named harness, rendered for the one replacing it.

    Plain text, never a native session format: prose and tool calls whole,
    tool results cut short, the summary whole in front, the oldest turns
    dropped first to fit ``budget_bytes``. The mind renders because only the
    mind can read the transcript off its own disk. A conversation with no
    transcript yet hands over its summary or nothing. 422 when a transcript
    exists and cannot be read and there is no summary to fall back on — a
    switch onto nothing would lose the conversation it was moving.
    """
    denied = _authorize_gateway(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    harness = harnesses.normalise(body.get("harness"))
    if not harness:
        return JSONResponse({"error": f"Unknown harness: {body.get('harness')!r}"},
                            status_code=400)
    try:
        budget = int(body.get("budget_bytes") or 0) or None
    except (TypeError, ValueError):
        return JSONResponse({"error": "budget_bytes must be a number"}, status_code=400)
    try:
        runtime = runtime_config.load_runtime(MIND_NAME)
    except ValueError:
        runtime = {}
    harness_sid = str(body.get("harness_sid") or "")
    if harness == "codex" and not harness_sid and body.get("session_id"):
        # The gateway may never have heard the thread a pane's codex minted;
        # this mind's own map for the session has it.
        thread_for = getattr(_ADAPTERS.get("codex"), "thread_for", None)
        if callable(thread_for):
            harness_sid = thread_for(str(body["session_id"])) or ""
    try:
        text = await asyncio.to_thread(
            functools.partial(
                transcript.handover, harness,
                conversation_id=str(body.get("conversation_id") or ""),
                harness_sid=harness_sid,
                had_turns=bool(body.get("had_turns")),
                prior_handover=str(body.get("prior_handover") or ""),
                summary=str(body.get("summary") or ""),
                budget=budget,
                project_dir=PROJECT_DIR,
                mind_name=MIND_NAME,
                dsh_cwd=_dsh_spawn_cwd(),
                runtime=runtime,
            )
        )
    except transcript.UnreadableTranscript as exc:
        log_event(log, "mind.handover.unreadable", level=logging.WARNING,
                  mind_id=MIND_ID, harness=harness, reason=str(exc))
        return JSONResponse({"detail": "unreadable"}, status_code=422)
    log_event(log, "mind.handover.rendered", mind_id=MIND_ID, harness=harness,
              bytes=len(text.encode("utf-8")))
    return {"text": text}


@app.get("/host")
async def get_host(request: Request):
    """This machine's GPU, memory and disk, as this mind can see them.

    Only the mind can answer: a container in the stack, a bare-metal mind
    here and a mind on a Windows box across the LAN are one code path
    because each reports its own host. The console collapses two minds
    sharing a machine on the `host_id` in the reply.

    Admin-guarded like every other configuration route. The reply names the
    hostname, the disk layout and every GPU installed, on a port that
    answers across the LAN — an inventory of the family's machines is not
    something to hand out unauthenticated.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    # `collect` shells out to nvidia-smi, so it runs off the event loop:
    # blocking here would stall every session this mind is serving for as
    # long as a wedged driver takes to answer.
    return await asyncio.to_thread(host_metrics.collect)


def _harness() -> str:
    """This mind's harness, from the file that is authoritative about it."""
    return str(runtime_config.load_runtime(MIND_NAME).get("harness") or "")


def _files_harness(named: str | None) -> str:
    """The harness a files request acts on: the one it names, else the default.

    A conversation can run on any harness, so the trees worth editing are
    that harness's, not only the default's.
    """
    if not named:
        return _harness()
    bare = harnesses.normalise(named)
    if not bare:
        raise skills_sync.SkillError(f"Unknown harness: {named!r}")
    return harnesses.template_name(bare)


def _files_failure(exc: Exception) -> JSONResponse:
    """As `_skill_failure`, except that a harness fault is not a 404.

    The console maps a 404 on the listing route to "this Mind is running a
    version without the file editor API", which is a confident and wrong
    diagnosis for a `runtime.yaml` that has lost its `harness` key.
    """
    if isinstance(exc, skills_sync.SkillError) and str(exc).startswith(
        "Unknown harness"
    ):
        return JSONResponse({"error": str(exc)}, status_code=500)
    return _skill_failure(exc)


def _skill_failure(exc: Exception) -> JSONResponse:
    """One mapping for every skills failure, so the console reads one shape."""
    if isinstance(exc, skills_sync.SkillUnavailable):
        return JSONResponse({"error": str(exc)}, status_code=503)
    # An edit that would overwrite a newer reference, and a skill no harness
    # may be handed, are refusals of a real skill — never "no such skill".
    if isinstance(exc, skills_sync.SkillConflict):
        return JSONResponse({"error": str(exc)}, status_code=409)
    if isinstance(exc, skills_sync.SkillRefused):
        return JSONResponse({"error": str(exc)}, status_code=422)
    # A harness this mind declares no home for: a fact about the mind, not
    # a missing skill and not a missing route.
    if isinstance(exc, skills_sync.SkillHarnessUndeclared):
        return JSONResponse({"error": str(exc)}, status_code=409)
    if isinstance(exc, skills_sync.SkillError):
        return JSONResponse({"error": str(exc)}, status_code=404)
    if isinstance(exc, OSError):
        return JSONResponse({"error": str(exc)}, status_code=500)
    # A malformed runtime.yaml reaches here as a bare ValueError, and a bare
    # 500 with FastAPI's own body tells the console nothing.
    return JSONResponse({"error": str(exc)}, status_code=500)


def _skills_harness(harness: str | None) -> str:
    """The harness a skills request acts on: the one named, else this mind's.

    A mind renders every skill into all three harnesses, so the console says
    which copy it is looking at; a caller that names none means the harness
    this mind runs by default.
    """
    return harness or _harness()


@app.get("/skills")
async def get_skills(request: Request, harness: str | None = None):
    """Every skill this mind knows: the repo's, its own, and the harness copy.

    The console cannot see any of them — a mind on another machine has no
    bind mount to offer — so the mind reports all three and the console just
    renders them.

    Guarded like the writes: this returns the full text of every skill the
    mind runs, and the port is reachable from anywhere on the LAN.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        chosen = _skills_harness(harness)
        return {
            "harness": skills_sync.harness_directory(chosen),
            "skills": [pair.as_dict() for pair in skills_sync.list_skills(chosen)],
        }
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)


@app.get("/skills/{name}/diff")
async def get_skill_diff(request: Request, name: str, harness: str | None = None):
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        return {"name": name, "diff": skills_sync.diff_skill(_skills_harness(harness), name)}
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)


@app.post("/skills/{name}/install")
async def post_skill_install(request: Request, name: str, harness: str | None = None):
    """Take the repo's reference onto this mind — apply and revert alike."""
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        # Off the event loop: this loop also carries the Telegram bot and
        # every pty heartbeat, and rendering three harnesses is not instant.
        pair = await asyncio.to_thread(
            skills_sync.install_skill, _skills_harness(harness), name
        )
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)
    log_event(log, "mind.skill.installed", mind_id=MIND_ID, skill=name)
    return {"saved": True, "skill": pair.as_dict()}


@app.post("/skills/{name}/write-back")
async def post_skill_write_back(request: Request, name: str, harness: str | None = None):
    """Copy this mind's reference into its repo checkout, uncommitted."""
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        pair = await asyncio.to_thread(
            skills_sync.write_back_skill, _skills_harness(harness), name
        )
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)
    log_event(log, "mind.skill.written_back", mind_id=MIND_ID, skill=name)
    return {"saved": True, "skill": pair.as_dict()}


@app.post("/skills/{name}/resolve")
async def post_skill_resolve(
    request: Request, name: str, from_: str = Query(..., alias="from")
):
    """Settle a conflict: the named harness's copy becomes the reference.

    Every other copy is regenerated from it. This is what a conflict
    notification asks the operator, or the mind, to decide.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        pair = await asyncio.to_thread(skills_sync.resolve_skill, from_, name)
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)
    log_event(log, "mind.skill.resolved", mind_id=MIND_ID, skill=name, harness=from_)
    return {"saved": True, "skill": pair.as_dict()}


async def _skills_check_at_start() -> None:
    """Render this mind's references once at start, off the event loop.

    Never fatal: a mind that cannot render its skills still answers, and
    the pass reports and notifies its own failures.
    """
    try:
        await asyncio.to_thread(skills_sync.check_all)
    except Exception as exc:  # noqa: BLE001
        log_event(log, "mind.skill.check_failed", level=logging.WARNING,
                  mind_id=MIND_ID, error=str(exc))


@app.delete("/skills/{name}")
async def delete_skill(request: Request, name: str, harness: str | None = None):
    """Remove this mind's reference and copies. The repo keeps whatever it had."""
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        await asyncio.to_thread(skills_sync.remove_skill, _skills_harness(harness), name)
    except (ValueError, OSError) as exc:
        return _skill_failure(exc)
    log_event(log, "mind.skill.removed", mind_id=MIND_ID, skill=name)
    return {"removed": True, "name": name}


@app.get("/surface-token")
async def get_surface_token(request: Request, surface: str = "telegram"):
    """Whether this mind's surface has a token the bot API accepts.

    Never the token. A route that returned one would put every bot in the
    hive one admin credential away from being impersonated, and the operator
    does not need the value — they need to know whether the surface has one
    that works, and which bot it belongs to, so they can see it is the mind
    they meant.

    Three states, because "nothing is stored" and "what is stored is not
    accepted" have different remedies: one is a token nobody supplied, the
    other is one that was revoked or pasted wrong and is failing on every
    poll behind a surface that still looks up.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        state = await surface_token.status(surface=surface)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return {
        # Echoed, so a console asking a mind that predates this parameter
        # cannot read a Telegram answer as a Discord one.
        "surface": surface,
        "stored": state.stored,
        "accepted": state.accepted,
        "bot_username": state.bot_username,
        "where": state.where,
        "detail": state.detail,
        "preview": state.preview,
    }


@app.put("/surface-token")
async def put_surface_token(request: Request, surface: str = "telegram"):
    """Replace the token this mind's surface authenticates with.

    The console cannot write this itself: the token has to land where *this*
    mind's surface looks for it, which is its own `.env` on an edge install
    and a per-mind keyring key in the containerised stack, and neither is
    visible from the console. So the mind writes, exactly as it does for
    `runtime.yaml` and its own skill files.

    Verified against the bot API before anything is stored, so a paste with a
    character missing leaves the working token in place instead of arriving
    at the next restart as a surface that 401s on every poll and reads as an
    outage. Storing it does not touch the running process — the surface read
    its token at startup and keeps it until restarted.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    token = str(body.get("token") or "").strip()
    if not token:
        return JSONResponse({"error": "token required"}, status_code=400)
    try:
        state = await surface_token.replace(token, surface=surface)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except surface_token.TokenUnverifiable as exc:
        # Nothing was stored, and nothing is wrong with what was pasted as
        # far as anyone here can tell. 502, not 400: the remedy is the
        # provider or this host's egress, and telling the operator their
        # token was refused sends them to reissue one that works — which
        # revokes the token the mind is actually running on.
        log_event(
            log, "mind.surface_token.unverifiable", level=logging.WARNING,
            mind_id=MIND_ID, surface=surface, reason=str(exc),
        )
        return JSONResponse({"error": str(exc), "stored": False}, status_code=502)
    except surface_token.TokenRefused as exc:
        # 400, not 401: the credential that reached this route was fine. What
        # was refused is the payload, and a 401 here would send the operator
        # off to check the key they just used successfully.
        log_event(
            log, "mind.surface_token.refused", level=logging.WARNING,
            mind_id=MIND_ID, surface=surface, reason=str(exc),
        )
        return JSONResponse({"error": str(exc), "stored": False}, status_code=400)
    except OSError as exc:
        return JSONResponse(
            {"error": f"could not store the token: {exc}"}, status_code=500
        )
    log_event(
        log, "mind.surface_token.replaced", mind_id=MIND_ID, surface=surface,
        bot_username=state.bot_username, where=state.where,
    )
    return {
        "saved": True,
        "stored": True,
        "accepted": True,
        "bot_username": state.bot_username,
        "where": state.where,
        "preview": state.preview,
        "restart_required": True,
    }


@app.get("/github-token")
async def get_github_token(request: Request):
    """Whether this mind has a GitHub token the API accepts.

    Never the token. The operator does not need the value — they need to know
    whether this mind has one that works and which account it belongs to, so
    they can see it is the one they meant. Three states for the same reason
    the surface token has three: a token nobody supplied and one revoked or
    pasted wrong have different remedies.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    state = await github_token.status()
    return {
        "stored": state.stored,
        "accepted": state.accepted,
        "login": state.login,
        "where": state.where,
        "detail": state.detail,
        "preview": state.preview,
        "settable": True,
    }


@app.put("/github-token")
async def put_github_token(request: Request):
    """Replace the GitHub token this mind pushes with.

    An edge mind's token lives in its own `.env`, one mind per host, which is
    why the mind writes rather than the console: that file is not visible from
    there. It is written and nothing else is — the home directory on an edge
    install belongs to the operator, their own `~/.git-credentials` is a
    credential the console manages by itself, and a mind rewriting it would
    put two writers on one file.

    Verified against GitHub before anything is stored, so a paste with a
    character missing leaves the working token in place. The running process
    keeps the value it booted with, which the response says rather than
    implying otherwise.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    token = str(body.get("token") or "").strip()
    if not token:
        return JSONResponse({"error": "token required"}, status_code=400)
    try:
        state = await github_token.replace(token)
    except github_token.TokenRefused as exc:
        # 400, not 401: the credential that reached this route was fine, and a
        # 401 would send the operator off to check the key they just
        # used successfully.
        log_event(
            log, "mind.github_token.refused", level=logging.WARNING,
            mind_id=MIND_ID, reason=str(exc),
        )
        return JSONResponse({"error": str(exc), "stored": False}, status_code=400)
    except github_token.TokenUnverifiable as exc:
        # 503, not 400: nothing is wrong with the paste and nothing was
        # stored. GitHub did not answer, and telling the operator their token
        # is bad is how a working one gets revoked.
        log_event(
            log, "mind.github_token.unverifiable", level=logging.WARNING,
            mind_id=MIND_ID, reason=str(exc),
        )
        return JSONResponse({"error": str(exc), "stored": False}, status_code=503)
    except OSError as exc:
        return JSONResponse(
            {"error": f"could not store the token: {exc}"}, status_code=500
        )
    log_event(
        log, "mind.github_token.replaced", mind_id=MIND_ID,
        login=state.login, where=state.where,
    )
    return {
        "saved": True,
        "stored": True,
        "accepted": True,
        "login": state.login,
        "where": state.where,
        "configured": state.configured,
        "preview": state.preview,
        "restart_required": True,
    }


@app.get("/files/{tree}")
async def get_files(request: Request, tree: str, harness: str | None = None):
    """Every file under one of this mind's two editable trees.

    `skills` and `hooks` only. The console cannot see either directory —
    a mind on another machine has no bind mount to offer — so the mind
    reports the tree and the console renders it.

    Guarded like the skills routes, and for the same reason: this names
    every hook and skill file the mind runs, on a LAN-reachable port.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        return mind_files.list_tree(_files_harness(harness), tree)
    except (ValueError, OSError) as exc:
        return _files_failure(exc)


@app.get("/files/{tree}/content")
async def get_file_content(request: Request, tree: str, path: str = "",
                           harness: str | None = None):
    """One file's text, or the reason it cannot be shown as text.

    The path rides as a query parameter rather than in the route: a file
    inside a skill is `memory/scripts/recall.sh`, and a path parameter
    would have to be re-joined from segments to say the same thing.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        return mind_files.read_file(_files_harness(harness), tree, path)
    except (ValueError, OSError) as exc:
        return _files_failure(exc)


@app.put("/files/{tree}/content")
async def put_file_content(request: Request, tree: str, harness: str | None = None):
    """Replace one existing file's contents. Live for the next turn."""
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be an object"}, status_code=400)
    path = str(body.get("path") or "")
    text = body.get("text")
    if not isinstance(text, str):
        return JSONResponse({"error": "text required"}, status_code=400)
    # Required, not optional. A staleness check nobody has to send is not a
    # staleness check: a curl or a refactored fetch that omits it silently
    # overwrites whatever landed since the file was read.
    revision = body.get("revision")
    if not isinstance(revision, str) or not revision:
        return JSONResponse(
            {"error": "revision required — reread the file and send its revision"},
            status_code=400,
        )
    try:
        result = await asyncio.to_thread(
            mind_files.write_file, _files_harness(harness), tree, path, text, revision
        )
    except mind_files.FileTooLarge as exc:
        return JSONResponse({"error": str(exc)}, status_code=413)
    except mind_files.StaleWrite as exc:
        # 409, not 404: the file is there and the caller may retry once it
        # has reread it. A refusal that read as "no such file" would send
        # the console looking for the wrong problem.
        return JSONResponse({"error": str(exc)}, status_code=409)
    except (ValueError, OSError) as exc:
        return _files_failure(exc)
    log_event(log, "mind.file.saved", mind_id=MIND_ID, tree=tree, path=path)
    return result


@app.get("/symbols")
async def get_symbol(request: Request, repo: str = "", path: str = "", name: str = ""):
    """Resolve one named function to the source actually on this mind's disk.

    The console cannot do this itself — it holds no checkout and a mind on
    another machine has no bind mount to offer — so the mind answers, the
    same shape as `/skills`, `/files`, `/models` and `/host`.

    Admin-guarded, because the reply is the contents of a source file and
    this port answers across the LAN.

    A name that is simply absent comes back as an unresolved answer with a
    200, not as an error: "no such function" is a state page two renders,
    and a 4xx in its place reads to the console as a mind that is broken.
    """
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    if not path or not name:
        return JSONResponse({"error": "path and name are required"}, status_code=400)
    try:
        symbol = await asyncio.to_thread(code_symbols.resolve_symbol, repo, path, name)
    except code_symbols.SymbolError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except OSError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return symbol.as_dict()


@app.get("/symbols/roots")
async def get_symbol_roots(request: Request):
    """The checkouts this mind will read for a design session."""
    denied = await _authorize_admin(request)
    if denied is not None:
        return denied
    return {"roots": [str(root) for root in code_symbols.repo_roots()]}


@app.get("/sessions")
async def list_sessions():
    return [
        {"id": sid, "mind_id": MIND_ID, "model": s.get("model", "unknown"), "status": "running"}
        for sid, s in _sessions.items()
    ]


_PTY_CHUNK = 4096
# Winsize clamps: a hostile or confused client must not be able to set a
# degenerate or absurd terminal geometry on the pty.
_PTY_MIN_COLS, _PTY_MAX_COLS = 20, 500
_PTY_MIN_ROWS, _PTY_MAX_ROWS = 5, 200

# How often to collect registry entries for terminals whose harness exited.
_PTY_REAP_INTERVAL_S = 60.0

# A tmux client repaints only the cells tmux believes changed. Shifting the
# pane up a line is a scroll-region shortcut plus one new bottom row, and
# everything else is left to the emulator to move; where the emulator gets
# that wrong, the stale characters survive every later partial paint because
# tmux has no reason to touch those cells again. tmux's own model stays
# clean, so asking it to redraw the whole client clears them — which is why
# resizing the browser window has always fixed this by hand.
#
# Off unless a mind asks for it. This treats the symptom on a timer rather
# than fixing whatever makes the emulator diverge, so it is opted into per
# install and not inherited by every mind sharing this file.
_PTY_REPAINT_ENABLED = (
    os.environ.get("PTY_REPAINT_SWEEP", "").strip().lower() in {"1", "true", "yes", "on"}
)
def _repaint_interval_seconds() -> float:
    """The sweep's period, defaulting rather than refusing to boot.

    Parsed at import, which is before the switch above is consulted, so a
    typo in this one optional variable would otherwise take down a mind
    that never asked for the sweep at all.
    """
    raw = os.environ.get("PTY_REPAINT_INTERVAL_SECONDS", "").strip()
    try:
        value = float(raw) if raw else 0.5
    except ValueError:
        log.warning("PTY_REPAINT_INTERVAL_SECONDS=%r is not a number — using 0.5s", raw)
        return 0.5
    if value <= 0:
        log.warning("PTY_REPAINT_INTERVAL_SECONDS=%r is not positive — using 0.5s", raw)
        return 0.5
    return value


_PTY_REPAINT_INTERVAL_S = _repaint_interval_seconds()

# Queue sentinels for the per-attachment output pump.
_PTY_EOF = object()       # the claude process exited
_PTY_EVICTED = object()   # a newer attachment took this session over


def _clamp_winsize(cols: int, rows: int) -> tuple[int, int]:
    return (
        max(_PTY_MIN_COLS, min(_PTY_MAX_COLS, cols)),
        max(_PTY_MIN_ROWS, min(_PTY_MAX_ROWS, rows)),
    )


def _set_pty_winsize(fd: int, cols: int, rows: int) -> None:
    """Set the pty's window size; the kernel delivers SIGWINCH to the client.

    tmux answers that signal by resizing the pane and repainting it from its
    own screen model, so the tile gets the current screen at its new
    geometry whether or not the app inside ever reacts to the resize.
    """
    cols, rows = _clamp_winsize(cols, rows)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


# How often to send a keepalive byte to an attached socket. A mobile
# rotation or a network blip leaves the TCP connection half-open — the
# browser keeps reporting it OPEN and doesn't fire onclose for ~30s — so the
# tile can't tell a dead socket from a merely idle one. A NUL on a fixed
# cadence (xterm ignores it) gives the browser a heartbeat to miss: when the
# gap since the last byte exceeds a few beats, the client knows to reattach
# instead of sitting black. See spark_to_bloom's socketIsStale watchdog.
_PTY_KEEPALIVE_S = 5.0
_PTY_KEEPALIVE_BYTE = b"\x00"


def _pty_control_frame(handle: "_PtyHandle", text: str) -> bool:
    """Apply a TEXT control frame to the pty; True if it was one.

    The attach protocol is: BINARY frames are raw terminal bytes, TEXT
    frames are JSON control messages (currently only resize). Non-JSON
    text is not a control frame — the caller writes it to the pty for
    backward compatibility with clients that send input as text.
    """
    try:
        msg = json.loads(text)
    except (ValueError, TypeError):
        return False
    if not isinstance(msg, dict) or msg.get("type") != "resize":
        return False
    try:
        handle.resize(int(msg["cols"]), int(msg["rows"]))
    except (KeyError, TypeError, ValueError, OSError):
        pass  # malformed or fd already closed — drop, never crash the pump
    return True


class _PtyHandle:
    """A session's `claude`, plus whichever browser tile is watching it now.

    The terminal itself lives in a tmux session named for the hive session
    (`impl.tmux_session_name`) and outlives every viewer. What this holds is
    the *client*: a `tmux attach` process in a pty of the current tile's
    geometry. Detaching (tab switch, phone lock, dropped wifi) ends the
    client and leaves `claude` running mid-turn; the next attach starts a
    fresh client, and tmux paints the whole screen into it at whatever size
    that tile happens to be. Nothing here has to remember the bytes: tmux
    keeps the screen and the scrollback, and is the one thing in this stack
    that can be *asked* what the terminal currently looks like.
    """

    __slots__ = ("session_id", "tmux_name", "conversation_id", "model", "effort", "proc",
                 "master_fd", "cols", "rows", "queue", "detached_at", "alive",
                 "loop", "harness")

    def __init__(self, session_id: str, tmux_name: str, conversation_id: str,
                 cols: int, rows: int, model: str = "", effort: str | None = None,
                 harness: str = ""):
        self.session_id = session_id
        self.tmux_name = tmux_name
        # Which harness's CLI runs in this pane. Every later call about the
        # pane — liveness, repaint, rotation, teardown — goes to that adapter.
        self.harness = harness or _DEFAULT_HARNESS
        # The session's conversation id, minted by the gateway and handed
        # down. The mind records it for logging; it never chooses it.
        self.conversation_id = conversation_id
        # The model this terminal's harness process was started on. A
        # rotation replaces the conversation, never the model — so when one
        # arrives without an explicit model, this is the answer.
        self.model = model
        # Likewise the effort it started at, carried across a rotation.
        self.effort = effort or None
        self.cols, self.rows = _clamp_winsize(cols, rows)
        self.proc = None                 # the attached tmux client, if any
        self.master_fd: int | None = None
        self.queue: asyncio.Queue | None = None  # set while a socket is attached
        self.detached_at: float | None = time.time()
        self.alive = True
        self.loop: asyncio.AbstractEventLoop | None = None

    def resize(self, cols: int, rows: int) -> None:
        """Retarget the client's pty and let tmux redraw for the new size."""
        cols, rows = _clamp_winsize(cols, rows)
        self.cols, self.rows = cols, rows
        if self.master_fd is not None:
            _set_pty_winsize(self.master_fd, cols, rows)

    def push(self, data: bytes) -> None:
        """Send bytes to the attached socket, if one is attached."""
        if data and self.queue is not None:
            self.queue.put_nowait(data)

    def signal(self, sentinel: object) -> None:
        if self.queue is not None:
            self.queue.put_nowait(sentinel)


_ptys: dict[str, _PtyHandle] = {}


def _register_pty_reader(handle: _PtyHandle) -> None:
    """Forward everything the attached client emits, for as long as it lives.

    Re-registered on every attach: the fd belongs to the client, and each
    attach brings a new one. EOF here means the client ended — either
    because we detached it or because `claude` exited and took the tmux
    session with it — so the socket is told and the liveness question is
    left to tmux, which is the only thing that knows.
    """
    _unregister_pty_reader(handle)
    if handle.master_fd is None:
        return
    loop = asyncio.get_event_loop()
    handle.loop = loop
    fd = handle.master_fd

    def _on_readable() -> None:
        try:
            data = os.read(fd, _PTY_CHUNK)
        except OSError:
            data = b""
        if not data:
            try:
                loop.remove_reader(fd)
            except (ValueError, OSError):
                pass
            handle.signal(_PTY_EOF)
            return
        handle.push(data)

    loop.add_reader(fd, _on_readable)


def _unregister_pty_reader(handle: _PtyHandle) -> None:
    if handle.loop is not None and handle.master_fd is not None and not handle.loop.is_closed():
        try:
            handle.loop.remove_reader(handle.master_fd)
        except (ValueError, OSError, RuntimeError):
            pass


def _detach_client(handle: _PtyHandle) -> None:
    """End the viewing client, leaving the conversation running in tmux."""
    _unregister_pty_reader(handle)
    if handle.master_fd is not None:
        try:
            os.close(handle.master_fd)
        except OSError:
            pass
        handle.master_fd = None
    proc, handle.proc = handle.proc, None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _teardown_pty(session_id: str) -> bool:
    """End a session's terminal for good. True if one existed.

    Kills the tmux session, which is what actually owns `claude` — detaching
    the client alone would leave the conversation running with nobody able
    to reach it.
    """
    handle = _ptys.pop(session_id, None)
    if handle is None:
        return False
    handle.alive = False
    handle.signal(_PTY_EOF)
    _detach_client(handle)
    _adapter(handle.harness).kill_pty_session(session_id)
    log.info("Tore down terminal for session %s (tmux=%s)", session_id, handle.tmux_name)
    return True


async def _reap_dead_ptys() -> None:
    """Drop the registry entry for any terminal whose harness has exited.

    Only ever collects what is already gone. A live terminal is ended by an
    explicit close and by nothing else — being unattached is the normal
    state between tiles, not evidence of abandonment, and a conversation the
    user simply walked away from is still theirs when they come back.
    """
    while True:
        await asyncio.sleep(_PTY_REAP_INTERVAL_S)
        # One sweep's worth of trouble must not end the sweeps. Liveness and
        # teardown both shell out to tmux, so a momentarily unavailable
        # binary or a failed fork raises here — and an unguarded raise ends
        # the task for the life of the process, after which nothing is ever
        # reaped again and the failure is invisible.
        try:
            for session_id, handle in list(_ptys.items()):
                if not _adapter(handle.harness).pty_session_alive(session_id):
                    _teardown_pty(session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Terminal reaper sweep failed")


_pty_voice = pty_voice.SessionVoice()


async def _post_pty_text(session_id: str, text: str) -> None:
    """Hand one block of a terminal's prose to the gateway for its stream."""
    import aiohttp

    comms_url = os.environ.get("COMMS_URL", "").rstrip("/")
    token = comms_credential()
    if not comms_url or not token:
        return
    try:
        async with aiohttp.ClientSession() as http:
            async with http.post(
                f"{comms_url}/sessions/{session_id}/pty-text",
                json={"text": text},
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                await resp.read()
    except Exception:
        # Speech is not the conversation. A gateway that is down, slow or
        # refusing costs this block of audio and nothing else, so it is
        # logged at debug and never raised into the sweep.
        log.debug("pty-text post failed for session %s", session_id, exc_info=True)


async def _post_pty_activity(session_id: str, blocks: list) -> None:
    """Hand one sweep's worth of a terminal's work to the gateway's feed.

    Separate from ``_post_pty_text`` on purpose, and not a widening of it:
    that route is what the tile's speaker reads, so a tool call posted there
    would be read aloud. This one reaches the dashboard and nothing else.
    """
    import aiohttp

    comms_url = os.environ.get("COMMS_URL", "").rstrip("/")
    token = comms_credential()
    if not comms_url or not token or not blocks:
        return
    try:
        async with aiohttp.ClientSession() as http:
            async with http.post(
                f"{comms_url}/sessions/{session_id}/pty-activity",
                json={"blocks": blocks},
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                await resp.read()
    except Exception:
        # A view of the conversation, never the conversation. A gateway that
        # is down costs this sweep's worth of dashboard and nothing else.
        log.debug("pty-activity post failed for session %s", session_id, exc_info=True)


async def _pty_voice_sweep() -> None:
    """Publish each terminal's prose as the harness writes it.

    Runs for every live terminal whether or not a tile is attached and
    whether or not its speaker is on. Both of those are the browser's to
    know: the tile only subscribes to the event stream while its speaker is
    on, and only then does anything reach the voice server. Tracking them
    here would mean the mind holding a copy of per-tile UI state it has no
    way to keep current, to save a JSON post against a local gateway.
    """
    while True:
        await asyncio.sleep(pty_voice.SWEEP_INTERVAL_S)
        try:
            await _sweep_voice_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Terminal voice sweep failed")


async def _sweep_voice_once() -> None:
    """One pass over every live terminal's transcript, on its own harness."""
    _pty_voice.retain_only(list(_ptys))
    for session_id, handle in list(_ptys.items()):
        if not handle.alive or not handle.conversation_id:
            continue
        # Off the event loop: a dsh log is decoded by a node process and a
        # codex rollout is found by walking its dated folders, and this loop
        # also carries every pty and the chat surfaces.
        blocks = await asyncio.to_thread(
            functools.partial(
                _pty_voice.poll_blocks,
                session_id, handle.conversation_id, PROJECT_DIR,
                harness=handle.harness,
                harness_sid=_pane_thread(handle),
                dsh_home=_dsh_home(), dsh_cwd=_dsh_spawn_cwd(),
            )
        )
        if not blocks:
            continue
        # Speech first, and never behind the dashboard. Both posts carry a
        # 10s timeout, so a gateway that hangs rather than refuses would
        # otherwise delay every spoken sentence by up to ten seconds per
        # sweep to serve a page nobody may have open.
        for block in blocks:
            # Prose only — the speaker's diet is not widened by the dashboard
            # learning to see more. And only this mind's own: a delegate's
            # report read aloud in the mind's voice is a second speaker
            # nobody announced.
            if block["kind"] == "text" and block["agent"] is None:
                await _post_pty_text(session_id, block["text"])
        await _post_pty_activity(session_id, blocks)


def _pane_thread(handle: "_PtyHandle") -> str | None:
    """The provider-native thread a pane's transcript is filed under.

    Only codex has one: it mints its own thread and names the rollout for it.
    The other harnesses write under the conversation id the pane runs on.
    """
    if handle.harness != "codex":
        return None
    thread_for = getattr(_adapter("codex"), "thread_for", None)
    return thread_for(handle.session_id) if callable(thread_for) else None


def _dsh_home() -> Path:
    try:
        runtime = runtime_config.load_runtime(MIND_NAME)
    except ValueError:
        runtime = {}
    return transcript.dsh_home(MIND_NAME, PROJECT_DIR, runtime)


def _repaint_attached_ptys() -> int:
    """Force a full tmux redraw of every terminal a browser tile is watching.

    `handle.queue` is the attachment — the output pump sets it on connect
    and clears it on disconnect — so it already answers "is anyone looking
    at this", and an unwatched session is skipped rather than tracked
    separately. Returns how many were repainted, for the caller's logging.
    """
    painted = 0
    for session_id, handle in list(_ptys.items()):
        if handle.queue is None:
            continue
        refresh = getattr(_adapter(handle.harness), "refresh_pty_client", None)
        if refresh is None:
            continue
        try:
            if refresh(session_id):
                painted += 1
        except Exception:
            # A terminal that has gone away is the reaper's problem, not
            # this sweep's. Losing one repaint costs half a second of stale
            # cells; letting it raise costs every repaint after it.
            log.debug("Repaint sweep failed for session %s", session_id, exc_info=True)
    return painted


async def _sweep_pty_repaints() -> None:
    """Repaint attached terminals forever, on a fixed interval.

    Deliberately not debounced on output: the pane is never quiet during a
    turn — the harness spinner repaints continuously — and a turn is exactly
    when the pane scrolls and the damage accumulates. A quiet-period trigger
    would wait out the whole turn and fire once it no longer mattered.

    The refresh shells out to tmux, so it runs in a thread; at this interval
    a blocking call in the loop would stutter the byte pump it exists to
    keep clean.
    """
    while True:
        await asyncio.sleep(_PTY_REPAINT_INTERVAL_S)
        try:
            await asyncio.get_event_loop().run_in_executor(None, _repaint_attached_ptys)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("Repaint sweep pass failed", exc_info=True)


def _start_pty_repaint_sweep():
    """Start the repaint sweep, or nothing if this mind has not asked for it."""
    if not _PTY_REPAINT_ENABLED:
        return None
    log.info("Terminal repaint sweep on, every %.2fs", _PTY_REPAINT_INTERVAL_S)
    return asyncio.ensure_future(_sweep_pty_repaints())


async def _fetch_carry_forward(session_id: str, conversation_id: str) -> str:
    """The rotation seed comms is still holding for this conversation, if any.

    A terminal rotation composes a carry-forward and hands it to the
    respawned pane as a system prompt. That copy reaches no transcript and
    dies with the process, so until the conversation's first turn lands, the
    row in comms is the only durable record of it. Asking here is what lets a
    pane that died before that first turn — restart, crash, tab closed and
    never reopened — come back carrying what the rotation composed.

    Empty string means nothing to apply, which is the ordinary case.
    """
    import aiohttp

    comms_url = os.environ.get("COMMS_URL", "").rstrip("/")
    token = comms_credential()
    if not comms_url or not token or not conversation_id:
        return ""
    async with aiohttp.ClientSession() as http:
        async with http.get(
            f"{comms_url}/sessions/{session_id}/carry-forward",
            params={"conversation_id": conversation_id},
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            if resp.status == 401:
                _log_key_refused("GET /sessions/{id}/carry-forward")
            if resp.status >= 400:
                log.warning("carry-forward lookup for session %s returned %s",
                            session_id, resp.status)
                return ""
            body = await resp.json()
    return (body or {}).get("carry_forward") or ""


async def _open_pty_session_seeded(
    session_id: str, model: str, resume_sid: str | None, cols: int, rows: int,
    harness: str = "", **kwargs,
) -> _PtyHandle:
    """``_open_pty_session``, first re-applying any carry-forward it is owed.

    Losing the seed is bad; refusing to open the terminal is worse. The
    transcript is the primary recovery path and needs no gateway, so an
    unreachable comms degrades to an unseeded pane rather than a failed
    attach.

    A live terminal is not asked about at all. Its harness process is already
    running, so a seed could only be discarded — and the round trip would sit
    between the socket's accept and its first painted byte on every reattach,
    which is the common case. Only a cold open can use an answer, and a cold
    open is exactly when the wait is worth it.
    """
    carry_forward = ""
    harness = harnesses.normalise(harness) or _DEFAULT_HARNESS
    adapter = _adapter(harness)
    # One live harness per conversation. A chat process idling on it gives
    # way to the pane; the opening turn it was holding reaches the pane as
    # the carry-forward comms keeps for the conversation.
    chat = _sessions.get(session_id)
    if chat is not None and not chat.get("in_flight"):
        await _teardown_stream_process(session_id)
    existing = _ptys.get(session_id)
    cold = (existing is not None and existing.harness != harness) or \
        not adapter.pty_session_alive(session_id)
    try:
        if cold:
            carry_forward = await _fetch_carry_forward(session_id, resume_sid or "")
        if carry_forward:
            log.info("Seeding terminal for session %s with a stored "
                     "carry-forward (%d chars)", session_id, len(carry_forward))
    except Exception:
        log.warning("Could not read a stored carry-forward for session %s",
                    session_id, exc_info=True)
        carry_forward = ""
    # Only a pane being started can carry it: a live pane's environment was
    # fixed when its process began.
    if cold:
        kwargs.update(_limit_kwargs(*await _declared_model_limits(model, harness)))
    return _open_pty_session(
        session_id, model, resume_sid, cols, rows,
        opening_turn=carry_forward, harness=harness, **kwargs,
    )


def _open_pty_session(
    session_id: str, model: str, resume_sid: str | None, cols: int, rows: int,
    client_ref: str | None = None, surface: str | None = None, surface_id: str | None = None,
    harness_sid: str | None = None, opening_turn: str = "",
    effort: str | None = None, harness: str = "", context_window: int | None = None,
    rotation_threshold: int | None = None,
) -> _PtyHandle:
    """Attach this tile to the session's terminal, starting one if needed.

    The `claude` process is keyed by session and reused; only the viewing
    client is per-attach. A tile arriving while another holds the session
    evicts it first — one conversation, one keyboard — and the eviction is
    announced before the old client dies so the displaced tile is told it
    was replaced rather than that the terminal exited.
    """
    harness = harnesses.normalise(harness) or _DEFAULT_HARNESS
    adapter = _adapter(harness)
    handle = _ptys.get(session_id)
    if handle is not None and handle.harness != harness:
        # The conversation moved to another harness while this pane held it.
        # One live harness per conversation: the old pane goes before the new
        # one starts, and the tile watching it is told it was replaced.
        handle.signal(_PTY_EVICTED)
        _teardown_pty(session_id)
        handle = None
    if handle is not None:
        handle.signal(_PTY_EVICTED)
        _detach_client(handle)
    else:
        handle = _PtyHandle(session_id, adapter.tmux_session_name(session_id),
                            resume_sid or "", cols, rows, model=model, effort=effort,
                            harness=harness)
        _ptys[session_id] = handle

    registry, config_obj, mcp_config = _load_registry_and_mcp_config()
    extra = _limit_kwargs(context_window, rotation_threshold)
    proc, master_fd = adapter.spawn_pty(
        session_id=session_id,
        model=model,
        resume_sid=resume_sid,
        mcp_config=mcp_config,
        registry=registry,
        config_obj=config_obj,
        mind_id=MIND_ID,
        mind_name=MIND_NAME,
        cols=cols,
        rows=rows,
        client_ref=client_ref,
        surface=surface,
        surface_id=surface_id,
        harness_sid=harness_sid,
        opening_turn=opening_turn,
        effort=effort,
        **extra,
    )
    handle.proc = proc
    handle.master_fd = master_fd
    handle.cols, handle.rows = _clamp_winsize(cols, rows)
    handle.queue = None
    handle.alive = True
    _register_pty_reader(handle)
    return handle


@app.websocket("/sessions/{session_id}/attach-pty")
async def attach_pty(
    websocket: WebSocket,
    session_id: str,
    resume_sid: str | None = None,
    model: str = "",
    cols: int = 80,
    rows: int = 24,
    client_ref: str | None = None,
    surface: str | None = None,
    surface_id: str | None = None,
    harness_sid: str | None = None,
    effort: str | None = None,
    harness: str | None = None,
):
    """Bidirectional raw-byte bridge between a browser terminal and this
    session's interactive harness CLI — whichever ``harness`` names.

    The terminal is keyed by ``session_id`` and outlives the socket: it runs
    in tmux, so attaching starts a client on the *existing* conversation and
    tmux paints the current screen into it, rather than spawning a second
    `claude` on the same transcript. Only an explicit kill ends it — so
    switching tiles mid-turn no longer throws the turn away, and two open
    tiles can never end up driving each other's conversation.

    Independent of the non-interactive stream-json process tracked in
    `_sessions` — the caller (hive-comms) supplies `resume_sid`/`model` as
    query params so this route never needs its own session lookup. Both
    processes append to the same conversation file; only one writes at a
    time.

    ``cols``/``rows`` size the pty the client runs in; later TEXT frames
    carrying ``{"type":"resize","cols":N,"rows":M}`` retarget it live, and
    tmux redraws the pane for the new geometry.
    """
    # The thing knocking is the gateway proxying a tile, not the browser.
    # Either credential opens it: the session token for the proxy, the admin
    # token so the console or the operator can attach to a wedged pane.
    denied = _authorize_session(websocket)
    if denied is not None:
        log.warning("attach-pty for session %s refused", session_id)
        await _refuse_session_websocket(websocket, denied)
        return

    # Echo the subprotocol back when one was offered. A browser that offers
    # subprotocols and gets a response carrying none fails the handshake in
    # both Chrome and Firefox — so without this, the one channel a direct
    # browser attach has for its credential cannot be used.
    await websocket.accept(subprotocol=_negotiated_protocol(websocket))

    try:
        adapter = _adapter(harness or None)
    except UnknownHarness as exc:
        await websocket.close(code=1008, reason=str(exc))
        return
    if not hasattr(adapter, "spawn_pty"):
        await websocket.close(code=1011, reason=f"attach-pty not supported by mind {MIND_NAME}")
        return

    # Attaching means attaching. Without the session's conversation id there
    # is nothing to attach TO, and opening a terminal anyway is how a live
    # session came up blank — so refuse and let the caller show the failure.
    if not (resume_sid or "").strip():
        log.warning("attach-pty for session %s carried no conversation id", session_id)
        await websocket.close(code=1008, reason="no conversation id for this session")
        return

    # Same rule as the stream-json spawn: the model comes from the session
    # the gateway resolved, or the attach fails loudly. A default here spawns
    # a terminal on a model the session never agreed to.
    if not (model or "").strip():
        log.warning("attach-pty for session %s carried no model", session_id)
        await websocket.close(code=1008, reason="no model for this session")
        return

    # hive-comms has no chat-id-like concept for a browser tile — Telegram/
    # Discord send a real client_ref, a terminal attach never will. Without
    # one, rotation_check's missing-client_ref guard bails on every fire and
    # the transcript just grows until Claude's own native compaction steps
    # in. session_id (the gateway's conversation id) is already unique and
    # stable for this conversation's lifetime, so it doubles as the key.
    client_ref = client_ref or session_id

    cols, rows = _clamp_winsize(cols, rows)
    try:
        handle = await _open_pty_session_seeded(
            session_id, model, resume_sid, cols, rows,
            harness=harness or "",
            client_ref=client_ref, surface=surface, surface_id=surface_id,
            harness_sid=harness_sid, effort=effort,
        )
    except role_guard.NotStarted as exc:
        # Said to whoever opened the terminal, not only to the log. Nothing
        # was started, so no handle is left standing for a pane that is not
        # there.
        log.warning("attach-pty refused for session %s: %s", session_id, exc)
        stale = _ptys.get(session_id)
        if stale is not None and getattr(stale, "proc", None) is None:
            _ptys.pop(session_id, None)
        await websocket.close(code=1008, reason=str(exc)[:120])
        return
    except Exception:
        log.exception("Failed to open terminal for session %s", session_id)
        await websocket.close(code=1011, reason="failed to start terminal")
        return

    queue: asyncio.Queue = asyncio.Queue()
    handle.queue = queue
    handle.detached_at = None

    async def pump_to_ws() -> None:
        # No backlog to replay: the client was spawned at this tile's
        # geometry and tmux draws the whole screen into it on attach.
        while True:
            item = await queue.get()
            if item is _PTY_EOF:
                await websocket.close(code=1000, reason="terminal exited")
                return
            if item is _PTY_EVICTED:
                await websocket.close(code=1012, reason="attached elsewhere")
                return
            await websocket.send_bytes(item)

    async def keepalive() -> None:
        # A heartbeat the browser can miss: the NUL rides the same queue as
        # real output (so the pump stays the only sender) and xterm ignores
        # it. Its absence is how a half-open socket is detected client-side
        # long before the browser's own ~30s dead-connection timeout would
        # fire onclose.
        while True:
            await asyncio.sleep(_PTY_KEEPALIVE_S)
            queue.put_nowait(_PTY_KEEPALIVE_BYTE)

    pump_out_task = asyncio.ensure_future(pump_to_ws())
    keepalive_task = asyncio.ensure_future(keepalive())

    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data is None and msg.get("text") is not None:
                if _pty_control_frame(handle, msg["text"]):
                    continue
                data = msg["text"].encode()
            if data and handle.master_fd is not None:
                os.write(handle.master_fd, data)
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        pump_out_task.cancel()
        keepalive_task.cancel()
        # Detach only — `claude` keeps running inside tmux, so the turn in
        # flight survives and the next attach sees how it finished. Clear
        # the queue first so ending the client doesn't look like an exit.
        if handle.queue is queue:
            handle.queue = None
            handle.detached_at = time.time()
            _detach_client(handle)
        log.info("Detached from terminal for session %s (tmux=%s, still running=%s)",
                 session_id, handle.tmux_name,
                 _adapter(handle.harness).pty_session_alive(session_id))


def _extract_assistant_texts(event: dict) -> list[str]:
    """Return the text of every ``text`` content block in an assistant event.

    Deterministically ignores non-assistant events (system, result,
    stream_event deltas, etc.) and non-text blocks (tool_use, tool_result).
    """
    if event.get("type") != "assistant":
        return []
    message = event.get("message") or {}
    content = message.get("content")
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if text:
                texts.append(text)
    return texts


def _owner_label() -> str:
    """Who the person on this mind's surfaces is, as the terminal labels them.

    The owner this mind's runtime.yaml registers it under (story 2.1.19):
    one `OWNER_NAME` per host labelled every mind on it as the operator,
    including a mind that belongs to somebody else. `OWNER_NAME` is kept
    only for a runtime.yaml that names no owner.
    """
    try:
        owner = str(runtime_config.load_runtime(MIND_NAME).get("owner") or "").strip()
    except Exception:  # noqa: BLE001 - a label never breaks a mirrored turn
        owner = ""
    if owner:
        return owner[:1].upper() + owner[1:]
    return os.environ.get("OWNER_NAME", "user")


def _mirror_turn_to_pty(session_id: str | None, user_text: str | None, assistant_texts: list[str]) -> None:
    """Render a stream-json-surface turn into this session's live terminal, if any.

    The interactive terminal only shows what its own `claude` process drew.
    A turn delivered through the non-interactive stream-json path (Telegram
    today; any future non-terminal surface) never touches that process, so
    without this the terminal silently drifts out of sync with what was
    actually said and heard.

    Written straight to the attached socket rather than into the pane: tmux
    owns the pane's contents and has no way to be told about bytes it didn't
    produce, so this is a live overlay for whoever is watching now, cleared
    by the next repaint the way it always was by the next paint. A no-op
    when nobody is attached, which is the common case — most Telegram
    sessions never get a terminal.
    """
    if not assistant_texts or not session_id:
        return
    handle = _ptys.get(session_id)
    if handle is None:
        return
    owner_label = _owner_label()
    parts = ["\r\n"]
    if user_text:
        parts.append(
            f"\x1b[36m[telegram] {owner_label}:\x1b[0m "
            + user_text.replace("\n", "\r\n") + "\r\n"
        )
    reply = "\n\n".join(assistant_texts).replace("\n", "\r\n")
    parts.append(f"\x1b[32m[telegram] {MIND_NAME}:\x1b[0m {reply}\r\n")
    handle.push("".join(parts).encode())


def _proactive_chat_id(session: dict) -> int | None:
    """Telegram chat id for this session, or None if the surface can't take one.

    ``chat_id`` holds the surface's ``client_ref``, which means something
    different on every surface, and the proactive queue has exactly one
    consumer: the Telegram bot. So the surface is asked first and only
    ``telegram`` yields a destination.

    Parsing as an integer is not that question. The web terminal's
    ``terminal-<uuid>`` tile ref fails it and was the whole guard, but
    Discord's ``client_ref`` is a channel snowflake — a perfectly good
    integer, and not a chat the bot can reach. Handing one over spent three
    hours of retry budget on `Chat not found` per turn and lost the answer in
    the journal, while the channel it belonged to was never told anything.
    """
    if session.get("chat_surface") != "telegram":
        return None
    chat_id = session.get("chat_id")
    try:
        return int(chat_id)
    except (TypeError, ValueError):
        return None


async def _post_record_turn(payload: dict) -> dict:
    """One turn to the gateway's ledger. The transport, and nothing else."""
    import aiohttp

    comms_url = os.environ.get("COMMS_URL", "").rstrip("/")
    token = comms_credential()
    if not comms_url or not token:
        return {"ok": False, "error": "no gateway configured"}
    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"{comms_url}/sessions/record-turn", json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            return await resp.json()


async def _record_unsolicited(session: dict, session_id: str | None,
                              texts: list[str]) -> None:
    """Write a turn the mind took by itself into the gateway's history.

    A turn nobody asked for - a background job finishing - has no request
    stream to travel on, and only Telegram has a queue to push it down. On
    every other surface the gateway's turn ledger is the one place whoever
    holds the conversation can still find the answer, so it goes there. The
    journal keeps its copy whenever the gateway did not take it, or took it
    for a different conversation than the one that said it.
    """
    for text in texts:
        try:
            answer = await _post_record_turn({
                "client_type": str(session.get("chat_surface") or ""),
                "client_ref": str(session.get("chat_id") or ""),
                "role": "assistant", "content": text,
            })
        except Exception as exc:  # noqa: BLE001 - the journal is the fallback
            answer = {"ok": False, "error": repr(exc)}
        if answer.get("ok") and answer.get("session_id") == session_id:
            continue
        log.warning(
            "undeliverable unsolicited turn on session %s (surface %r, "
            "gateway said %r): %s",
            session_id, session.get("chat_surface"), answer, text,
        )


def _record_unsolicited_soon(session: dict, session_id: str | None,
                             texts: list[str]) -> None:
    """Queue that write behind the session's earlier ones, off the stdout lock.

    In order, because a turn's blocks are recorded one row each; and not
    awaited, because the caller holds the lock a new request is waiting on.
    """
    earlier = session.get("unsolicited_writer")

    async def _after() -> None:
        if earlier is not None:
            await asyncio.gather(earlier, return_exceptions=True)
        await _record_unsolicited(session, session_id, texts)

    session["unsolicited_writer"] = asyncio.create_task(_after())


async def _flush_unsolicited(session: dict, proc: object, session_id: str) -> int:
    """Consume harness output produced before this turn was requested.

    Called with the stdout lock held, immediately before writing a user
    message. Any line already waiting belongs to an unsolicited turn (a
    background task notification, a proactive turn). Assistant text is
    mirrored into any live tile and routed to the proactive queue when the
    surface can take one; everything else is dropped. Returns the number of
    lines consumed, for logging and tests.
    """
    from hive_surfaces import proactive

    stdout = getattr(proc, "stdout", None)
    if stdout is None:
        return 0

    chat_id = _proactive_chat_id(session)
    consumed = 0
    while True:
        try:
            line = await asyncio.wait_for(stdout.readline(), timeout=0.2)
        except asyncio.TimeoutError:
            break
        if not line:  # EOF — subprocess exited
            break
        consumed += 1
        decoded = line.decode().strip()
        if not decoded:
            continue
        try:
            event = json.loads(decoded)
        except json.JSONDecodeError:
            continue
        texts = _extract_assistant_texts(event)
        if not texts:
            continue
        # The mirror does not depend on the proactive destination: a session
        # with nowhere to deliver an unsolicited turn may still have a tile
        # open, and that is where the turn is visible.
        _mirror_turn_to_pty(session_id, None, texts)
        if chat_id is None:
            # The last copy. The queue is process memory and the harness has
            # already let go of this text, so a surface with nowhere to
            # deliver it means the record is the only place that answer will
            # ever exist — and a line naming only a count loses the answer
            # itself. This is the same reason the surfaces core writes the
            # text when its own retry budget runs out.
            _record_unsolicited_soon(session, session_id, texts)
            continue
        for text in texts:
            proactive.enqueue(chat_id, text)

    if consumed:
        log.warning(
            "Flushed %d unsolicited line(s) before send on session %s",
            consumed, session_id,
        )
    return consumed


async def _idle_drain(session: dict) -> None:
    """Push unsolicited assistant output to Telegram while no request is live.

    Runs per CLI session for its lifetime. When a request is in flight the
    solicited reader in ``send_message`` owns stdout, so this backs off. When
    idle it acquires the stdout lock, reads harness stream-json lines, and
    enqueues assistant ``text`` blocks for proactive delivery. Cancelled by
    ``kill_session``.
    """
    from hive_surfaces import proactive

    proc = session.get("proc")
    if proc is None or getattr(proc, "stdout", None) is None:
        return

    lock: asyncio.Lock = session["stdout_lock"]
    while True:
        if session.get("in_flight"):
            await asyncio.sleep(0.2)
            continue

        async with lock:
            # Re-check after acquiring: a request may have started while we
            # were waiting for the lock. If so, back off and let it read.
            if session.get("in_flight"):
                await asyncio.sleep(0.2)
                continue
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            if not line:  # EOF — subprocess exited
                return
            decoded = line.decode().strip()
            if not decoded:
                continue
            try:
                event = json.loads(decoded)
            except json.JSONDecodeError:
                continue
            texts = _extract_assistant_texts(event)
            if texts:
                _mirror_turn_to_pty(session.get("session_id"), None, texts)
            chat_id = _proactive_chat_id(session)
            if chat_id is None:
                # Same reason as `_flush_unsolicited`: this is the last copy.
                if texts:
                    _record_unsolicited_soon(
                        session, session.get("session_id"), texts)
                continue
            for text in texts:
                proactive.enqueue(chat_id, text)


async def _drain_stderr(session: dict, session_id: str) -> None:
    """Log subprocess stderr and keep a tail for post-mortem error reporting.

    stderr is a pipe; without a reader the harness's death reason is lost
    (and a chatty subprocess would block on a full pipe buffer). Runs per
    CLI session for its lifetime; exits on EOF when the subprocess dies.
    """
    from collections import deque

    proc = session.get("proc")
    if proc is None or getattr(proc, "stderr", None) is None:
        return

    tail: deque[str] = deque(maxlen=40)
    session["stderr_tail"] = tail
    while True:
        line = await proc.stderr.readline()
        if not line:  # EOF — subprocess exited
            rc = getattr(proc, "returncode", None)
            if rc not in (None, 0):
                log.error(
                    "Session %s subprocess (pid=%s) exited rc=%s; stderr tail:\n%s",
                    session_id, getattr(proc, "pid", "?"), rc, "\n".join(tail),
                )
            return
        decoded = line.decode(errors="replace").rstrip()
        if decoded:
            tail.append(decoded)
            log.warning("Session %s stderr: %s", session_id, decoded)


def _dead_proc_response(session_id: str, session: dict, proc) -> JSONResponse:
    """Clean up a session whose subprocess died and report why.

    Returns 404 (not 500) so the NS gateway's respawn-on-404 path recreates
    the session instead of surfacing an opaque failure to the user.
    """
    rc = getattr(proc, "returncode", None) if proc else None
    stderr_tail = "\n".join(session.get("stderr_tail") or []) or "<no stderr captured>"
    log.error(
        "Session %s: harness subprocess is dead (returncode=%s) — removing session. "
        "stderr tail:\n%s",
        session_id, rc, stderr_tail,
    )
    _sessions.pop(session_id, None)
    for task_key in ("drain_task", "stderr_task"):
        task = session.get(task_key)
        if task is not None and not task.done():
            task.cancel()
    return JSONResponse(
        {
            "error": (
                f"Session {session_id} harness subprocess exited "
                f"(returncode={rc}). stderr tail: {stderr_tail[-2000:]}"
            )
        },
        status_code=404,
    )


def _load_registry_and_mcp_config() -> tuple[object | None, object | None, str]:
    """Build the model registry and resolve the MCP config path, if configured.

    Shared by every route that spawns a harness process (session create, pty
    attach) — kept in one place so the two spawn paths can't drift apart.
    """
    registry = None
    config_obj = None
    mcp_config = ""
    try:
        from config import config as _config
        config_obj = _config
        from models import Provider, ProviderRegistry
        providers = {}
        for pname, pdata in _config.providers.items():
            env_overrides = pdata.get("env", {}) if isinstance(pdata, dict) else {}
            api_base = pdata.get("api_base") if isinstance(pdata, dict) else None
            providers[pname] = Provider(
                name=pname, env_overrides=env_overrides, api_base=api_base
            )
        # This mind's own file names the provider; the model name never
        # decides it. The proxy routes a request from the model name, so all
        # a spawn needs is the credential and base URL of the upstream it is
        # configured against. An unreadable runtime.yaml leaves the registry
        # unbuilt rather than raising — the spawn paths already treat a
        # missing registry as "no env overrides", which is the same answer a
        # provider with none would give.
        try:
            mind_provider = str(
                runtime_config.load_runtime(MIND_NAME).get("provider") or ""
            )
        except ValueError:
            mind_provider = ""
        registry = (
            ProviderRegistry(providers=providers, mind_provider=mind_provider)
            if mind_provider
            else None
        )
        mcp_config_path = PROJECT_DIR / ".mcp.container.json"
        if not mcp_config_path.exists():
            mcp_config_path = PROJECT_DIR / ".mcp.json"
        mcp_config = str(mcp_config_path) if mcp_config_path.exists() else ""
    except ImportError:
        pass
    return registry, config_obj, mcp_config


@app.post("/sessions")
async def create_session(request: Request):
    body = await request.json()
    # Ids are the gateway's to mint — both of them. A mind that invents a
    # session id or a conversation id creates a session nothing else knows
    # about, which is exactly how a terminal ends up talking to itself.
    session_id = (body.get("session_id") or "").strip()
    if not session_id:
        return JSONResponse({"error": "session_id required"}, status_code=400)
    # No default. A spawn that arrives without a model has already lost the
    # one the gateway resolved from the mind's runtime.yaml, and quietly
    # substituting a house favourite is how that goes unnoticed for weeks.
    model = str(body.get("model") or "").strip()
    if not model:
        return JSONResponse(
            {"error": "model required — the gateway resolves it per session"},
            status_code=400,
        )
    resume_sid = (body.get("resume_sid") or "").strip()
    harness_sid = (body.get("harness_sid") or "").strip() or None
    if not resume_sid:
        return JSONResponse(
            {"error": "resume_sid (conversation id) required — the gateway mints it"},
            status_code=400,
        )
    # The conversation's harness, named by the gateway per session. A spawn
    # naming none is from a gateway that predates harness switching, and runs
    # on this mind's default.
    try:
        adapter = _adapter(body.get("harness") or None)
    except UnknownHarness as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    harness = harnesses.normalise(body.get("harness")) or _DEFAULT_HARNESS
    # A harness switch's handover, or a carry-forward the gateway still holds:
    # the opening of this conversation, delivered ahead of its first message.
    opening_turn = str(body.get("opening_turn") or "")
    surface_prompt = body.get("surface_prompt")
    allowed_directories = body.get("allowed_directories")
    client_ref = body.get("client_ref")
    # The raw surface address (``telegram:<uuid>``, ``web``, ``broker``) and
    # the id on it. The label a process is told (HIVE_SURFACE) is derived
    # from the address, never sent separately.
    surface = body.get("surface")
    surface_id = body.get("surface_id")
    # NS composes the system-prompt content (soul + standing + recent +
    # session-memory) per-mind in comms/bootstrap_loader.py and ships it
    # here. The mind passes it straight to `claude --append-system-prompt`.
    system_prompt_blocks = body.get("system_prompt_blocks", "")

    log_event(
        log,
        "session.create.started",
        session_id=session_id,
        mind_id=MIND_ID,
        model=model,
        surface=surface,
        harness=harness,
    )
    if harness in ("codex", "dsh"):
        # A per-turn harness starts nothing here, so a spawn that answered 200
        # would only fail at the first message — after the gateway had
        # committed a switch it could no longer take back. Checked now, the
        # refusal reaches the gateway while it can still restore the old one.
        refused = await _preflight(harness, model)
        if refused:
            log_event(log, "session.create.refused", level=logging.WARNING,
                      session_id=session_id, mind_id=MIND_ID, harness=harness,
                      reason=refused)
            return JSONResponse({"error": refused}, status_code=503)
    try:
        registry, config_obj, mcp_config = _load_registry_and_mcp_config()
        # The window of the model this conversation runs on, and its rotation
        # threshold, off the proxy's row for it under this harness. Every
        # adapter hands them to the harness process as
        # HIVE_MODEL_CONTEXT_WINDOW and HIVE_ROTATION_THRESHOLD_TOKENS; the
        # rotation hooks rotate at the second. dsh also sizes compaction from
        # the window.
        window, threshold = await _declared_model_limits(model, harness)

        proc = await adapter.spawn(
            session_id=session_id,
            model=model,
            resume_sid=resume_sid,
            harness_sid=harness_sid,
            surface_prompt=surface_prompt,
            allowed_directories=allowed_directories,
            mind_id=MIND_ID,
            mind_name=MIND_NAME,
            system_prompt_blocks=system_prompt_blocks,
            mcp_config=mcp_config,
            registry=registry,
            config_obj=config_obj,
            client_ref=client_ref,
            surface=surface,
            surface_id=surface_id,
            effort=(body.get("effort") or None),
            **_limit_kwargs(window, threshold),
        )
        if window and isinstance(proc, dict):
            proc["context_window_model"] = model

        session = {
            "proc": proc,
            "session_id": session_id,
            "harness": harness,
            "opening_turn": opening_turn,
            "model": model,
            "resume_sid": resume_sid,
            "cancel_event": asyncio.Event(),
            # client_ref is the surface's chat id (Telegram chat_id). Persist it
            # so unsolicited (proactive) turns can be routed back to the user,
            # with the surface that ref belongs to — the only consumer of the
            # proactive queue is the Telegram bot, and every other surface's
            # ref is undeliverable there.
            "chat_id": client_ref,
            "chat_surface": chat_surface(surface),
            # Serialises stdout access between the live request reader
            # (send_message) and the background idle drain.
            "stdout_lock": asyncio.Lock(),
            "in_flight": False,
        }
        _sessions[session_id] = session

        # CLI-based minds expose a real subprocess with .stdout we can drain.
        # SDK/Codex minds route output through impl.send instead — skip them.
        if not hasattr(adapter, "send") and getattr(proc, "stdout", None) is not None:
            session["drain_task"] = asyncio.ensure_future(_idle_drain(session))
        if getattr(proc, "stderr", None) is not None:
            session["stderr_task"] = asyncio.ensure_future(_drain_stderr(session, session_id))

        log_event(
            log,
            "session.created",
            session_id=session_id,
            mind_id=MIND_ID,
            model=model,
            surface=surface,
            harness=harness,
            process_id=getattr(proc, "pid", None),
        )
        return {"session_id": session_id, "mind_id": MIND_ID, "status": "running",
                "model": model, "harness": harness}

    except Exception as exc:
        log_event(
            log,
            "session.create.failed",
            level=logging.ERROR,
            session_id=session_id,
            mind_id=MIND_ID,
            model=model,
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return JSONResponse({"error": str(exc)}, status_code=500)


async def _preflight(harness: str, model: str) -> str:
    """Why a spawn on this harness and model cannot start, or "" if it can."""
    for check in harnesses.PREFLIGHT:
        reason = await asyncio.to_thread(check, harness)
        if reason:
            return reason
    try:
        offered = {str(row.get("name"))
                   for row in await models_api.build_catalog(MIND_NAME, harness=harness)}
    except Exception as exc:  # noqa: BLE001
        return f"could not list {harness}'s models: {exc}"
    # An empty listing — no proxy configured, or one that did not answer —
    # refuses nothing; a listing that names other models but not this one
    # is the proxy saying no.
    if offered and model not in offered:
        return f"{harness} does not offer {model}"
    return ""


async def _follow_turn_window(state: object, harness: str | None) -> None:
    """Point a per-turn session's window and threshold at its next turn's model.

    A per-turn harness starts a process per turn, so each one is handed the
    window and rotation threshold anew — and they have to be those of the
    model *this* turn runs. Both are kept only beside the model they were
    read for; ones read for another model are dropped rather than carried
    over. A lookup that fails
    stores nothing, so the next turn asks again instead of running on a
    failure remembered from the spawn.
    """
    if not isinstance(state, dict):
        return
    model = str(state.get("model") or "")
    if state.get("context_window") and state.get("context_window_model") == model:
        return
    window, threshold = await _declared_model_limits(model, harness)
    if window:
        state["context_window"] = window
        state["rotation_threshold"] = threshold
        state["context_window_model"] = model
    elif state.get("context_window_model") != model:
        state["context_window"] = None
        state["rotation_threshold"] = None


def _turn_succeeded(events: list) -> bool:
    """Whether a per-turn adapter's events end in a result that is no error."""
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "result"]
    return bool(results) and not results[-1].get("is_error")


@app.post("/sessions/{session_id}/message")
async def send_message(session_id: str, request: Request):
    started = time.monotonic()
    body = await request.json()
    content = body.get("content", "")
    images: list[dict] | None = body.get("images")

    session = _sessions.get(session_id)
    if not session:
        return JSONResponse({"error": f"Session {session_id} not found"}, status_code=404)

    # Turn-bleed guard. If a previous turn's stream was abandoned mid-response
    # (client disconnect, voice timeout, etc.), the underlying claude/codex
    # subprocess kept generating, and its output is still buffered in proc.stdout.
    # A second message arriving now would write to stdin and immediately read
    # the *previous* turn's queued result. Refuse to start a second turn while
    # one is in flight; caller retries.
    if session.get("in_flight"):
        log_event(log, "turn.rejected", level=logging.WARNING, session_id=session_id, reason="in_flight")
        return JSONResponse(
            {"error": "Turn in progress, retry shortly"},
            status_code=409,
        )

    proc = session["proc"]
    adapter = _adapter(session.get("harness"))
    # The conversation's opening — a harness switch's handover — rides in
    # front of the first message the harness is sent, whatever the harness:
    # through stdin, stream-json or a task file, never an argument, so it
    # lands in the new transcript and survives the next switch. A per-turn
    # harness holds it until a turn carrying it completes without error — a
    # failed turn starts a fresh codex thread that needs it again. Claude's
    # long-lived process has it once it is written in; it is held again only
    # if that process dies before answering.
    opening_turn = session.get("opening_turn") or ""
    if opening_turn:
        content = f"{opening_turn}\n\n---\n\n{content}"
    log_event(
        log,
        "turn.started",
        session_id=session_id,
        mind_id=MIND_ID,
        content_chars=len(content),
        image_count=len(images or []),
        transport="implementation" if hasattr(adapter, "send") else "subprocess",
    )

    # Per-turn adapters (codex, dsh) carry their own send.
    if hasattr(adapter, "send"):
        await _follow_turn_window(proc, session.get("harness"))
        # A goal is the dispatch's to ask for, turn by turn. Handed over on
        # the session's state, which only an adapter that drives goals reads.
        if isinstance(proc, dict):
            proc["goal_rounds"] = body.get("goal_rounds")
        # SDK implementations (Bilby) require the async generator to be consumed
        # in the same task that created it (anyio cancel scope constraint).
        # Collect all events first, then stream them out.
        session["in_flight"] = True
        try:
            collected_events = []
            async for event in adapter.send(session_id, content, images=images, db=None):
                collected_events.append(event)
            if opening_turn and _turn_succeeded(collected_events):
                session["opening_turn"] = ""
        except Exception as exc:
            log_event(
                log,
                "turn.failed",
                level=logging.ERROR,
                session_id=session_id,
                mind_id=MIND_ID,
                elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                error_type=type(exc).__name__,
                exc_info=True,
            )
            raise
        finally:
            session["in_flight"] = False

        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        log_event(
            log,
            "turn.completed",
            session_id=session_id,
            mind_id=MIND_ID,
            elapsed_ms=elapsed_ms,
            event_count=len(collected_events),
        )
        log_if_slow(
            log, "turn.slow", elapsed_ms, session_id=session_id, mind_id=MIND_ID,
        )

        async def stream_collected():
            for event in collected_events:
                yield f"data: {json.dumps(event)}\n\n"
        return StreamingResponse(stream_collected(), media_type="text/event-stream")

    # CLI-based minds: write to stdin, read from stdout
    if not proc or not proc.stdin or proc.returncode is not None:
        return _dead_proc_response(session_id, session, proc)

    # Send the message as a stream-json input
    content_blocks: list[dict] = []
    if images:
        for img in images:
            content_blocks.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": img["media_type"],
                    "data": img["data"],
                },
            })
    content_blocks.append({"type": "text", "text": content})
    msg = json.dumps({
        "type": "user",
        "message": {"role": "user", "content": content_blocks},
    })
    session["in_flight"] = True

    async def stream_response():
        cancel_event = session.get("cancel_event")
        stdout_lock = session.get("stdout_lock")
        assistant_texts: list[str] = []
        result_received = False
        try:
            # Hold the stdout lock for the whole read so the idle drain can
            # never consume this turn's output concurrently.
            if stdout_lock is not None:
                await stdout_lock.acquire()
            # Anything already in the pipe belongs to a turn nobody asked for
            # — a completed background task notification is a full turn with
            # its own `result` event. Left there it would satisfy and close
            # this request, and our real answer would be handed to whatever
            # the user sends next: a permanent one-turn lag. Flush it first.
            await _flush_unsolicited(session, proc, session_id)
            proc.stdin.write(msg.encode() + b"\n")
            await proc.stdin.drain()
            # In the live process's transcript now: the process holds it, so
            # the session no longer does — unless the process dies before
            # answering, when the next process needs it again.
            if opening_turn:
                session["opening_turn"] = ""
            while not (cancel_event and cancel_event.is_set()):
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if not line:  # EOF — subprocess exited
                    break
                decoded = line.decode().strip()
                if not decoded:
                    continue
                try:
                    event = json.loads(decoded)
                except json.JSONDecodeError:
                    yield f"data: {decoded}\n\n"
                    continue
                if not isinstance(event, dict):
                    yield f"data: {decoded}\n\n"
                    continue
                if event.get("type") == "result" and hasattr(adapter, "classify_result"):
                    coded = adapter.classify_result(event)
                    if isinstance(coded, dict) and coded is not event:
                        event, decoded = coded, json.dumps(coded)
                yield f"data: {decoded}\n\n"
                assistant_texts.extend(_extract_assistant_texts(event))
                if event.get("type") == "result":
                    result_received = True
                    break
        except Exception as exc:
            log_event(
                log,
                "turn.failed",
                level=logging.ERROR,
                session_id=session_id,
                mind_id=MIND_ID,
                elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                error_type=type(exc).__name__,
                exc_info=True,
            )
            raise
        finally:
            # Mirror the completed turn into this session's terminal, if one
            # is open — a Telegram exchange must not go invisible to a
            # browser tile watching the same conversation. Skipped on an
            # aborted turn (cancel/disconnect before any text arrived).
            if opening_turn and not result_received and getattr(proc, "returncode", None) is not None:
                session["opening_turn"] = opening_turn
            if assistant_texts:
                _mirror_turn_to_pty(session_id, content, assistant_texts)
            if stdout_lock is not None and stdout_lock.locked():
                stdout_lock.release()
            # Clear in_flight on every exit path: normal completion, generator
            # cancellation (client disconnect), interrupt, or exception.
            session["in_flight"] = False
            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            log_event(
                log,
                "turn.completed" if result_received else "turn.ended_incomplete",
                level=logging.INFO if result_received else logging.WARNING,
                session_id=session_id,
                mind_id=MIND_ID,
                elapsed_ms=elapsed_ms,
                result_received=result_received,
            )
            log_if_slow(
                log, "turn.slow", elapsed_ms, session_id=session_id, mind_id=MIND_ID,
            )

    return StreamingResponse(stream_response(), media_type="text/event-stream")


@app.post("/sessions/{session_id}/proactive")
async def hand_to_surface(session_id: str, body: dict):
    """Queue for Telegram what this mind said in a turn nobody was reading.

    The gateway calls it after a turn it started itself, to wake this mind
    because a session it briefed stopped. Nobody reads that turn's stream, so
    the mind's closing words reached its person only if the mind remembered
    to send them by a command in its skill; on 2026-11-24 a chief of staff
    took eight wake turns and sent none. They join the queue the Telegram
    bot in this process drains, and are posted and spoken like any other
    turn the mind takes unprompted. The gateway names the chat, because it
    is the gateway that knows which surface the conversation is on.
    """
    from hive_surfaces import proactive

    text = body.get("text")
    try:
        chat_id = int(body.get("chat_id"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "chat_id must be a number"}, status_code=422)
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"error": "text must not be empty"}, status_code=422)
    proactive.enqueue(chat_id, text)
    log_event(log, "proactive.queued", session_id=session_id, mind_id=MIND_ID,
              client_ref=chat_id, content_chars=len(text), source="gateway")
    return {"queued": True}


@app.post("/sessions/{session_id}/interrupt")
async def interrupt_session(session_id: str):
    session = _sessions.get(session_id)
    if not session:
        return JSONResponse({"error": f"Session {session_id} not found"}, status_code=404)

    if not session.get("in_flight"):
        log_event(log, "session.interrupt.noop", session_id=session_id, mind_id=MIND_ID)
        return {"ok": True, "session_id": session_id, "message": "nothing_running"}

    log_event(log, "session.interrupt.started", session_id=session_id, mind_id=MIND_ID)

    # A per-turn adapter's turn is its process, and stopping it is the
    # adapter's to do: the session's `proc` slot holds its state, not a pid.
    adapter = _adapter(session.get("harness"))
    if hasattr(adapter, "send"):
        interrupt = getattr(adapter, "interrupt", None)
        if interrupt is not None:
            await interrupt(session_id)
        for _ in range(30):
            if not session.get("in_flight"):
                break
            await asyncio.sleep(0.1)
        session["in_flight"] = False
        log_event(log, "session.interrupted", session_id=session_id, mind_id=MIND_ID)
        return {"ok": True, "session_id": session_id, "ready": True}

    # 1. Signal the streaming generator to exit on its next timeout tick
    cancel_event = session.get("cancel_event")
    if cancel_event:
        cancel_event.set()

    # 2. Send SIGINT to the Claude subprocess so it stops generating
    proc = session.get("proc")
    if proc and (not hasattr(proc, "returncode") or proc.returncode is None):
        try:
            proc.send_signal(signal.SIGINT)
            log.info("Sent SIGINT to session %s", session_id)
        except ProcessLookupError:
            pass

    # 3. Wait for the generator's finally block to clear in_flight (up to 3s)
    for _ in range(30):
        if not session.get("in_flight"):
            break
        await asyncio.sleep(0.1)
    session["in_flight"] = False  # force-clear if still stuck

    # 4. Drain any buffered subprocess output to prevent turn-bleed
    if proc and (not hasattr(proc, "returncode") or proc.returncode is None):
        try:
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=0.2)
                    if not line:
                        break
                except asyncio.TimeoutError:
                    break
        except Exception:
            pass

    # 5. Reset the cancel event so the next turn starts clean
    if cancel_event:
        cancel_event.clear()

    log_event(log, "session.interrupted", session_id=session_id, mind_id=MIND_ID)
    return {"ok": True, "session_id": session_id, "ready": True}


async def _teardown_stream_process(session_id: str) -> bool:
    """End the non-interactive (stream-json) harness process. True if one ran.

    The conversation is untouched: it lives in the transcript, and the next
    spawn resumes it. This is what a surface handover ends — the *process*,
    not the thread of conversation.
    """
    session = _sessions.pop(session_id, None)
    if not session:
        return False

    # Cancel per-session reader tasks so no orphan keeps a pipe open.
    for task_key in ("drain_task", "stderr_task"):
        task = session.get(task_key)
        if task is not None and not task.done():
            task.cancel()

    proc = session.get("proc")
    proc_pid = getattr(proc, "pid", None)
    adapter = _adapter(session.get("harness"))
    log.info("KILL_DIAG: popped session %s — proc.pid=%s proc.returncode=%s impl.has_kill=%s",
             session_id, proc_pid, getattr(proc, "returncode", "n/a"), hasattr(adapter, "kill"))
    try:
        if hasattr(adapter, "kill"):
            # Per-turn adapters have a custom kill that takes session_id
            if "session_id" in adapter.kill.__code__.co_varnames:
                log.info("KILL_DIAG: calling impl.kill(session_id=%s)", session_id)
                await adapter.kill(session_id)
            else:
                log.info("KILL_DIAG: calling impl.kill(proc) for pid=%s", proc_pid)
                await adapter.kill(proc)
        elif proc and proc.returncode is None:
            log.info("KILL_DIAG: fallback proc.terminate() for pid=%s", proc_pid)
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                log.warning("KILL_DIAG: SIGTERM timed out, sending SIGKILL to pid=%s", proc_pid)
                proc.kill()
                await proc.wait()
    except Exception:
        log.exception("KILL_DIAG: Error killing session %s", session_id)

    log.info("KILL_DIAG: kill complete for session=%s pid=%s post_returncode=%s",
             session_id, proc_pid, getattr(proc, "returncode", "n/a") if proc else "no-proc")
    return True


@app.post("/sessions/{session_id}/release")
async def release_session_surface(session_id: str, surface: str):
    """End one surface's process for a session, leaving the conversation open.

    A conversation may only ever have one live harness process — two would
    both hold it in memory, neither would see the other's turns, and each
    would append turns the other doesn't know happened. So handing a session
    from the browser terminal to Telegram (or back) means ending the
    outgoing process first, which is what this does. The transcript is the
    handover medium: the incoming surface spawns with `--resume` and reads
    everything the outgoing one said.

    `surface=terminal` ends the tmux session; `surface=stream` ends the
    stream-json process. Idempotent — releasing a surface that isn't running
    reports `released: false` rather than failing.
    """
    if surface == "terminal":
        released = _teardown_pty(session_id)
    elif surface == "stream":
        released = await _teardown_stream_process(session_id)
    else:
        return JSONResponse(
            {"error": f"Unknown surface: {surface!r} (expected 'terminal' or 'stream')"},
            status_code=400,
        )
    log_event(
        log,
        "session.surface.released",
        session_id=session_id,
        mind_id=MIND_ID,
        surface=surface,
        released=released,
    )
    return {"session_id": session_id, "surface": surface, "released": released}


@app.post("/sessions/{session_id}/rotate-pty")
async def rotate_pty(session_id: str, request: Request):
    """Turn a live terminal's conversation over without disturbing the tile.

    Rotation replaces the conversation; the session and the terminal stay.
    The pane's process is swapped for one on a fresh harness conversation,
    seeded with the carry-forward, while the tmux client — and so the pty,
    the socket, and the browser tile holding them — is left alone. The
    session id never changes, so nothing above this has to be told anything:
    the user keeps typing into the same pane, and only the context behind it
    turned over.

    Reports ``rotated: false`` when there is no live terminal here. That is
    the normal answer for a conversation nobody has a tile open on.
    """
    body = await request.json()
    new_conversation_id = (body.get("new_conversation_id") or "").strip()
    if not new_conversation_id:
        return JSONResponse({"error": "new_conversation_id required"}, status_code=400)

    handle = _ptys.get(session_id)
    adapter = _adapter(handle.harness) if handle is not None else None
    if handle is None or not hasattr(adapter, "rotate_pty_session"):
        return {"session_id": session_id, "rotated": False}
    # A rotation turns over the conversation on the harness the pane runs. One
    # naming another harness is refused as stale — unless it says it is a
    # switch, which moves the pane onto that harness in place: the new
    # harness's adapter respawns it, reaching the same tmux session on the
    # mind's one socket, and the attached client and tile never notice.
    named = harnesses.normalise(body.get("harness"))
    switching = False
    if named and named != handle.harness:
        try:
            target_adapter = _adapter(named) if body.get("switch") else None
        except UnknownHarness:
            target_adapter = None
        if target_adapter is None or not hasattr(target_adapter, "rotate_pty_session"):
            log.warning("rotate-pty for session %s named %s, but its pane runs %s",
                        session_id, named, handle.harness)
            return JSONResponse(
                {"error": f"the terminal runs {handle.harness}, not {named}",
                 "session_id": session_id, "rotated": False},
                status_code=409,
            )
        adapter, switching = target_adapter, True
    harness = named if switching else handle.harness

    model = body.get("model") or handle.model
    # A switch lands on another model, so the old pane's effort is not
    # carried over: the gateway names the one the new model takes, if any.
    effort = body.get("effort") or (None if switching else getattr(handle, "effort", None))
    extra = _limit_kwargs(*await _declared_model_limits(model, harness))
    registry, _config_obj, mcp_config = _load_registry_and_mcp_config()
    rotated = await asyncio.to_thread(
        functools.partial(
            adapter.rotate_pty_session,
            session_id=session_id,
            new_conversation_id=new_conversation_id,
            # A rotation turns over the conversation, never the model. Absent
            # an explicit one the pane keeps what it started on, rather than
            # falling back to this mind's current default — which would
            # silently switch a live terminal's model the moment someone
            # edited that default in the console.
            model=model,
            # The effort the conversation was on, unless the gateway names a
            # newer one — the same carry-over rule as the model above.
            effort=effort,
            system_prompt=body.get("system_prompt") or "",
            # A staged rotation carries the user's own message, so its seed
            # enters as the successor's opening user turn rather than as a
            # system prompt the pane would never submit.
            user_prompt=body.get("user_prompt") or "",
            mcp_config=mcp_config,
            registry=registry,
            client_ref=body.get("client_ref"),
            surface=body.get("surface"),
            surface_id=body.get("surface_id"),
            **extra,
        )
    )
    if not rotated:
        return {"session_id": session_id, "rotated": False}
    if switching:
        previous, handle.harness = handle.harness, harness
        if previous == "codex":
            # The thread the pane ran on belongs to the conversation the
            # switch replaced; a later codex spawn must not resume it.
            forget = getattr(_ADAPTERS.get("codex"), "forget_thread", None)
            if callable(forget):
                forget(session_id)
        log.info("Switched session %s's terminal from %s to %s", session_id,
                 previous, harness)
    handle.model, handle.effort = model, effort or None

    # The respawn took the pane's screen and scrollback with it. What was on
    # that screen is replayed by the gateway, to the browser tile, as a banner
    # beside the terminal — not from here and not into the pane, which the
    # harness owns and repaints.

    # The pty, its reader task and the attached queue all belong to a tmux
    # client that survived the swap, so the handle carries over untouched —
    # only the conversation it is pinned to changed.
    handle.conversation_id = new_conversation_id

    log.info("Rotated the conversation in session %s's terminal onto %s",
             session_id, new_conversation_id)
    return {"session_id": session_id, "rotated": True, "conversation_id": new_conversation_id}


#: A conversation id as the hooks key their files by: a harness's UUID or the
#: gateway's. Anything else could name a path outside the state directory.
_CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _rotation_state_dir() -> Path:
    """Where the rotation hooks hand state to each other, as they resolve it."""
    return Path(os.environ.get("HIVE_PROJECT_DIR") or PROJECT_DIR) / "data" / "auto-remember"


@app.delete("/sessions/{session_id}/rotation-marker")
async def drop_rotation_marker(session_id: str, conversation_id: str = ""):
    """Drop the staged-rotation marker of a conversation a handover replaced.

    A handover moves the conversation onto a fresh one, and a rotation the
    old one had staged would otherwise fire on the next typed message and
    rotate away the conversation the handover just made. Only that
    conversation's marker goes — its re-entrancy lock may still be held by a
    composing hook and is left to it. 204 whether there was one or not: the
    gateway's question is "is it gone", and the answer is yes either way.
    """
    if not _CONVERSATION_ID_RE.fullmatch(conversation_id or ""):
        return JSONResponse({"error": "conversation_id required"}, status_code=400)
    directory = _rotation_state_dir()
    for name in (f"rotation-staged-{conversation_id}.json", f"rotation-staged-{conversation_id}.tmp"):
        try:
            (directory / name).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            return JSONResponse({"error": f"could not drop {name}: {exc}"}, status_code=500)
    log_event(log, "session.rotation_marker.dropped", session_id=session_id,
              mind_id=MIND_ID, conversation_id=conversation_id)
    return Response(status_code=204)


@app.delete("/sessions/{session_id}")
async def kill_session(session_id: str, forget_thread: int = 0):
    log.info("KILL_DIAG: DELETE called for session_id=%s; _sessions has keys=%s",
             session_id, list(_sessions.keys()))
    if forget_thread:
        # A harness switch: the codex thread this session ran on belongs to
        # the conversation being replaced, and a later spawn must not resume
        # it. Dropped whatever harness the session is on now — the map
        # outlives the session that wrote it.
        forget = getattr(_ADAPTERS.get("codex"), "forget_thread", None)
        if callable(forget):
            forget(session_id)
    # The terminal is keyed by session, not by socket, so ending the session
    # is the only thing that ends it. Do this before the _sessions lookup —
    # a terminal-born session never had a stream-json process to track.
    had_pty = _teardown_pty(session_id)
    had_stream = await _teardown_stream_process(session_id)

    if not had_stream:
        if had_pty:
            log.info("KILL_DIAG: session %s was terminal-only — pty killed, no stream-json proc", session_id)
            return {"session_id": session_id, "status": "closed"}
        log.warning("KILL_DIAG: session %s NOT in _sessions — returning 404, NO subprocess kill attempted", session_id)
        return JSONResponse({"error": f"Session {session_id} not found"}, status_code=404)

    log_event(
        log,
        "session.closed",
        session_id=session_id,
        mind_id=MIND_ID,
        terminal_closed=had_pty,
        stream_closed=had_stream,
    )
    return {"session_id": session_id, "status": "closed"}



if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("MIND_SERVER_PORT", "8420"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info", log_config=None, access_log=False)
