"""
Hive Mind — Centralized configuration.

Reads NON-SECRET settings from config.yaml.
Secrets: keyring first (via 'hive-mind' service), env fallback.
"""

import logging
import os

import yaml
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from hive_logging import log_event

load_dotenv()


def _get_secret(key: str, default: str = "") -> str:
    """Get a secret from the environment. Keyring layer was retired in Phase B6."""
    return os.environ.get(key, default)

PROJECT_DIR = Path(__file__).parent.resolve()

# Load config.yaml (non-secrets)
CONFIG_FILE = PROJECT_DIR / "config.yaml"
_yaml_config = {}
if CONFIG_FILE.exists():
    with open(CONFIG_FILE) as f:
        _yaml_config = yaml.safe_load(f) or {}


@dataclass
class HiveMindConfig:
    # Gateway server
    server_port: int = 8420
    default_model: str = "sonnet"

    # Provider configs: {name: {env: {...}, api_base: "..."}}
    providers: dict = field(default_factory=dict)

    # Static model -> provider mappings

    # Telegram bot
    telegram_allowed_users: list[int] = field(default_factory=list)
    telegram_owner_chat_id: int = 0  # DM chat ID for owner notifications

    # Discord bot
    discord_allowed_users: list[int] = field(default_factory=list)
    discord_allowed_channels: list[int] = field(default_factory=list)  # empty = all
    # Channels this mind answers in without an at-mention. A channel here
    # exists for one conversation with one mind, so requiring a mention on
    # every reply would make the continuity it was created for cost a
    # keystroke nobody keeps paying. Listed per mind in this mind's own
    # config.yaml, which is what keeps one mind's channels from going
    # mention-free for another.
    discord_task_channels: list[int] = field(default_factory=list)

    @classmethod
    def from_yaml(cls) -> "HiveMindConfig":
        """Load config from config.yaml."""
        return cls(
            server_port=_yaml_config.get("server_port", 8420),
            default_model=_yaml_config.get("default_model", "sonnet"),
            providers=_yaml_config.get("providers", {}),
            telegram_allowed_users=_yaml_config.get("telegram_allowed_users", []),
            telegram_owner_chat_id=_yaml_config.get("telegram_owner_chat_id", 0),
            discord_allowed_users=_yaml_config.get("discord_allowed_users", []),
            discord_allowed_channels=_yaml_config.get("discord_allowed_channels", []),
            discord_task_channels=_yaml_config.get("discord_task_channels", []),
        )


config = HiveMindConfig.from_yaml()


# The resident-channel list, re-read rather than remembered.
#
# ``config`` above is built once at import, which made adding a resident
# channel cost a service restart — and on an edge mind a restart kills the
# conversation in flight, which is usually the conversation that asked for
# the channel. The surfaces accept a callable here and call it per inbound
# message, so the file is the live answer.
_log = logging.getLogger(__name__)
_task_channels_cache: tuple[tuple[float, int], list[int]] | None = None


def _channel_id(entry: object) -> int:
    """One declared id, or ``ValueError``.

    Narrow on purpose. ``int()`` will quietly normalise a float, a bool and a
    string of digits alike, and a snowflake written as a float comes back
    plausible and wrong — ``1.556059692373901e+18`` is 92 short of the channel
    it was meant to be, in a file where it still reads correct. A quoted id is
    accepted because Discord's own payloads quote them; nothing else is.
    """
    if isinstance(entry, bool):
        raise ValueError("a boolean is not a channel id")
    if isinstance(entry, int):
        return entry
    if isinstance(entry, str) and entry.strip().isdigit():
        return int(entry.strip())
    raise ValueError(f"not a channel id: {entry!r}")


def discord_task_channels_live() -> list[int]:
    """Channel ids this mind answers in without an at-mention, as of now.

    Re-reads ``config.yaml`` when its mtime or size has moved, so the common
    case is a ``stat`` rather than a YAML parse on every message. Both halves
    of that key matter: swapping one id for another of the same width moves
    the mtime and nothing else.

    A read that does not yield a usable declaration keeps the last list that
    did. Until one has, there is no resident channel — this refuses rather
    than reaching for the list loaded at import. A channel is taken off that
    list precisely because someone decided this mind should stop speaking
    there unprompted, and an unreadable file in the seconds after that edit
    would otherwise put it back. Refusing costs an at-mention until the next
    message re-reads the file; the other direction costs a room nobody meant
    this mind to be resident in.

    "Usable" is deliberately narrow, because the dangerous inputs parse
    *cleanly*. A zero-byte file loads as ``None``, and a file truncated above
    the key loads as a mapping without it; read either as a declaration and a
    mid-write window silently empties the list — permanently, if the writer
    died there. So only a mapping that actually carries the key is a
    declaration. An explicit empty list is one, and is honoured: that is an
    operator saying this mind has no resident channels.

    Every refresh and every refusal is logged. None of the failures above is
    visible from the outside — the mind simply stops answering without being
    named, which reads as Discord being Discord — and one line here is the
    difference between a minute and an evening.
    """
    global _task_channels_cache

    def _last_good(reason: str) -> list[int]:
        held = list(_task_channels_cache[1]) if _task_channels_cache else []
        log_event(
            _log, "surface.resident_channels.unusable", level=logging.WARNING,
            surface="discord", reason=reason, holding=held,
        )
        return held

    try:
        stat = CONFIG_FILE.stat()
        key = (stat.st_mtime, stat.st_size)
    except OSError as exc:
        return _last_good(f"cannot stat config.yaml: {exc.strerror}")

    if _task_channels_cache is not None and _task_channels_cache[0] == key:
        return list(_task_channels_cache[1])

    try:
        with open(CONFIG_FILE) as handle:
            loaded = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        return _last_good(f"config.yaml did not parse: {exc}")

    # A list or a scalar at the top level has no ``.get``; an isinstance
    # check rather than catching AttributeError, since that exception would
    # also swallow a genuine bug inside this function.
    if not isinstance(loaded, dict):
        return _last_good("config.yaml is not a mapping")
    if "discord_task_channels" not in loaded:
        return _last_good("config.yaml carries no discord_task_channels key")

    declared = loaded["discord_task_channels"]
    if declared is None:
        declared = []
    # A bare string is the one shape that would survive coercion and mean
    # something else entirely: iterating "111" yields its digits, so the
    # list of channels becomes [1, 1, 1].
    if isinstance(declared, (str, bytes)):
        return _last_good("discord_task_channels is a string, not a list")
    if not isinstance(declared, (list, tuple)):
        return _last_good(f"discord_task_channels is a {type(declared).__name__}")

    try:
        channels = [_channel_id(entry) for entry in declared]
    except ValueError as exc:
        return _last_good(str(exc))

    if _task_channels_cache is None or _task_channels_cache[1] != channels:
        log_event(
            _log, "surface.resident_channels.refreshed",
            surface="discord", channels=channels,
        )
    _task_channels_cache = (key, channels)
    return list(channels)

