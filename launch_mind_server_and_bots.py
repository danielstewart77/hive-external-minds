"""Entry point — launches the mind server and its surface bots inside one
asyncio event loop.

Which surfaces run comes from `minds/$MIND_NAME/runtime.yaml` (`surfaces:`).
An empty list means the mind is reachable only through hive-comms — its
bot runs elsewhere (e.g. in the hive's own stack).

SIGTERM (systemd stop, docker stop, schtasks /end) shuts everything down
gracefully via uvicorn's signal handling.

Gateway/sessions/broker live in the hive-comms container and are reached
over HTTP at COMMS_URL with COMMS_BEARER_TOKEN. Lucent (vector store + KG)
lives in the hive-lucent container at LUCENT_URL_SELF.
"""
import asyncio
import logging
import os
from pathlib import Path

import uvicorn
import yaml

import mind_key
from hive_logging import configure_logging, log_event
from mind_server import app as mind_app

PROJECT_DIR = Path(__file__).resolve().parent
log = configure_logging("hive-mind-launcher")

_SURFACE_RUNNERS = {
    "telegram": lambda: __import__(
        "hive_surfaces.telegram_bot", fromlist=["run_telegram_bot"]
    ).run_telegram_bot(),
    "discord": lambda: __import__(
        "hive_surfaces.discord_bot", fromlist=["run_discord_bot"]
    ).run_discord_bot(),
}


def _configure_surfaces() -> None:
    """Hand the shared surfaces the fields of this mind's config they read.

    The core carries no notion of this host. Its defaults authorize nobody on
    purpose, so skipping this call is a mind whose bots refuse every message
    rather than one that answers everyone's — which is why it runs before any
    surface is started rather than inside whichever one happens to start
    first.
    """
    from hive_surfaces import SurfaceConfig, configure

    import config as mind_cfg_module
    from config import config as mind_config

    configure(SurfaceConfig(
        default_model=mind_config.default_model,
        telegram_allowed_users=mind_config.telegram_allowed_users,
        telegram_owner_chat_id=mind_config.telegram_owner_chat_id,
        discord_allowed_users=mind_config.discord_allowed_users,
        discord_allowed_channels=mind_config.discord_allowed_channels,
        # The resolver, not a copy of the list: the core calls it per
        # message, so a channel added to config.yaml works without a restart.
        discord_task_channels=mind_cfg_module.discord_task_channels_live,
        photo_dir=str(PROJECT_DIR / "data" / "telegram_photos"),
        state_dir=str(PROJECT_DIR / "data"),
        models_catalog=_models_catalog,
    ))
    _install_claim_resolvers()


def _install_claim_resolvers() -> None:
    """Point the surfaces at the gateway row that says who they answer.

    Only the host knows its gateway and its own mind id, so the host builds
    these. One per surface: a mind holding a Telegram bot and a Discord bot
    has two claims, because each is claimed by sending a phrase to that bot.

    A mind with no gateway or no id installs none, and the surfaces fall back
    to the allow-lists above — which is a host that configured neither, never
    an install.
    """
    from hive_surfaces import surface_claim

    comms_url = os.environ.get("COMMS_URL", "").strip()
    mind_key.refresh()
    token = mind_key.resolve("COMMS_BEARER_TOKEN")
    mind_id = os.environ.get("MIND_ID", "").strip()
    if not comms_url or not mind_id:
        log.warning("surfaces: no claim resolver installed (COMMS_URL or MIND_ID unset)")
        return
    for surface in ("telegram", "discord"):
        surface_claim.install(
            surface_claim.ClaimResolver(comms_url, token, mind_id, surface), surface
        )


#: How long adoption waits between asks, and how many asks a gateway with no
#: claim routes at all is worth before this mind falls back to its
#: allow-list. The routes are not going to appear while the surfaces are held.
ADOPT_DELAY_SECONDS = 5.0
UNSUPPORTED_ADOPT_ATTEMPTS = 3


async def _adopt_existing_allow_lists(
    *, attempts: int | None = None, sleep=None
) -> dict[str, str]:
    """Carry this install's existing single allow-list entry across as a claim.

    Every bot in the hive is already answering somebody, recorded as one
    entry in this mind's `config.yaml`. Without this, the deploy that stops
    reading that file leaves every bot refusing its own owner — including the
    one the operator fixes things through — and re-claiming needs a console
    phrase typed into a surface that is down.

    Only an unclaimed bot adopts, so a second boot changes nothing, and only
    a list naming exactly one person: guessing which of several owns the bot
    is how somebody else's bot changes hands in silence.
    """
    from hive_surfaces import surface_claim

    from config import config as mind_config

    lists = {
        "telegram": mind_config.telegram_allowed_users,
        "discord": mind_config.discord_allowed_users,
    }
    outcomes: dict[str, str] = {}
    for surface, allowed in lists.items():
        resolver = surface_claim.installed(surface)
        if resolver is None or len(allowed or []) != 1:
            continue
        outcomes[surface] = await _adopt_one(
            resolver, surface, allowed[0], attempts=attempts, sleep=sleep
        )
    return outcomes


async def _adopt_one(resolver, surface: str, allowed_ref, *, attempts, sleep) -> str:
    """Ask the gateway to adopt this surface's one allowed person.

    Keeps asking while the gateway has not answered. `skippy.service`
    declares only `After=network-online.target` and the gateway is a Docker
    container, so on a host reboot this mind starts first every time — and a
    single ask there is not a transient failure but a permanent one: the
    resolver's fallback expires, the first read afterwards succeeds with an
    empty claim, and this mind then refuses its own operator for the life of
    the process. This is the mind he fixes things through.
    """
    waiter = asyncio.sleep if sleep is None else sleep
    reason = ""
    asked = 0
    unsupported_asks = 0
    while True:
        answer = await resolver.adopt(allowed_ref)
        reason = answer.reason or ""
        asked += 1
        if reason == "adopted":
            log.info("surfaces: %s claim adopted from this mind's allow-list", surface)
            return reason
        if reason == "already_decided":
            # The gateway's answer whenever this bot has been decided: claimed
            # here on an earlier boot, released on purpose, or holding a
            # phrase. Expected on every boot after the first, so it is not a
            # failure — and `answer.claimed` is true in the case where the
            # standing claim is already ours, which made "adopted" the line
            # the operator read on every restart for a write that never
            # happened.
            log.info("surfaces: %s claim left as it stands", surface)
            return reason
        if reason == "unsupported":
            unsupported_asks += 1
            if unsupported_asks >= UNSUPPORTED_ADOPT_ATTEMPTS:
                log.warning(
                    "surfaces: %s claim routes absent after %d asks; this mind "
                    "is answering its configured allow-list",
                    surface, unsupported_asks,
                )
                return reason
        elif reason != "unreachable":
            log.warning("surfaces: %s claim not adopted (%s)", surface, reason)
            return reason
        if attempts is not None and asked >= max(1, attempts):
            log.warning(
                "surfaces: %s claim not adopted after %d asks (%s)",
                surface, asked, reason,
            )
            return reason
        if asked == 1 or asked % 12 == 0:
            log.warning(
                "surfaces: %s waiting on the gateway to adopt this bot's claim "
                "(%s, ask %d)",
                surface, reason, asked,
            )
        await waiter(ADOPT_DELAY_SECONDS)


async def _models_catalog() -> list[dict]:
    """What `/models` lists on this mind.

    `models_api` is the host's, not a surface's: it relays the inference
    proxy's own listing for this mind's credential, and a surface shared by
    every mind cannot import a module that exists in one mind's repo. So the
    host hands the call over and the core asks for it.
    """
    import models_api

    return await models_api.build_catalog(os.environ.get("MIND_NAME", ""))


def configured_surfaces() -> list[str]:
    """The runtime.yaml surfaces list for this mind; telegram if unreadable.

    The fallback keeps a pre-runtime.yaml install working unchanged — the
    telegram-only single mind is what every edge mind was before the contract
    carried a surfaces list.
    """
    mind_name = os.environ.get("MIND_NAME", "")
    runtime = PROJECT_DIR / "minds" / mind_name / "runtime.yaml"
    try:
        loaded = yaml.safe_load(runtime.read_text()) or {}
    except OSError:
        return ["telegram"]
    surfaces = loaded.get("surfaces")
    if surfaces is None:
        return ["telegram"]
    return [s for s in surfaces if s in _SURFACE_RUNNERS]


async def main() -> None:
    mind_port = int(os.environ["MIND_SERVER_PORT"])

    mind_cfg = uvicorn.Config(
        mind_app, host="0.0.0.0", port=mind_port, log_level="info",
        log_config=None, access_log=False,
    )
    mind_server = uvicorn.Server(mind_cfg)

    coros = [mind_server.serve()]
    surfaces = configured_surfaces()
    claims: dict[str, str] = {}
    if surfaces:
        _configure_surfaces()
        # Before either surface starts taking messages, so a bot that was
        # already answering its owner keeps answering them across this deploy.
        claims = await _adopt_existing_allow_lists()
    log_event(
        log, "service.started", component="mind-runtime", port=mind_port,
        surfaces=surfaces, surface_claims=claims,
    )
    coros.extend(_SURFACE_RUNNERS[s]() for s in surfaces)
    try:
        await asyncio.gather(*coros)
    except Exception as exc:
        log_event(
            log, "service.failed", level=logging.CRITICAL, component="mind-runtime",
            error_type=type(exc).__name__, exc_info=True,
        )
        raise
    finally:
        log_event(log, "service.stopped", component="mind-runtime")


if __name__ == "__main__":
    asyncio.run(main())
