"""Shared test fixtures for Hive Mind test suite."""

import sys
import os

import pytest


# Ensure the project root is on sys.path so imports work
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Point every gateway variable at a closed port before anything imports the
# code under test.
#
# Set, never delete. `config.py` calls `load_dotenv()` at import, and that
# import happens lazily inside the first attach — so a `monkeypatch.delenv`
# in a fixture holds only until the first test that touches the config, at
# which point the operator's real `.env` refills `COMMS_URL` and the suite
# starts issuing live requests against the running hive-comms container.
# `load_dotenv` does not overwrite a variable that already has a value, so
# claiming these names here is the one thing it cannot undo.
os.environ["COMMS_URL"] = "http://127.0.0.1:9"
os.environ["COMMS_BEARER_TOKEN"] = "test-token-never-valid"

# The suite never reads an install's `.env`.
#
# `mind_server.py` and `config.py` call `load_dotenv` at import. In a checkout
# that is also a live mind that file names the mind's real key file, and the
# fixture below deletes `MIND_KEY_FILE` before each test, so the next import
# refilled it from `.env`, `mind_key.refresh()` replaced the test's key with
# the mind's real one, and every guarded route answered 401 (132 failures on
# Skippy's host, 2026-12-29, with the real key printed in the assertion
# output). Claiming names above cannot cover every line an operator's file
# may carry; not opening the file does. A file a test wrote for itself, named
# by path, is still loaded.
import dotenv  # noqa: E402

_INSTALL_ENV = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".env"))
_real_load_dotenv = dotenv.load_dotenv


def _load_dotenv_but_never_the_installs(dotenv_path=None, *args, **kwargs):
    if dotenv_path is None or os.path.abspath(os.fspath(dotenv_path)) == _INSTALL_ENV:
        return False
    return _real_load_dotenv(dotenv_path, *args, **kwargs)


dotenv.load_dotenv = _load_dotenv_but_never_the_installs

# A mind guards its session routes with what the gateway shows it, which is
# made from the mind's one key (here the legacy name the line above sets).


# What a mind's own service environment carries: its identity, its harness
# homes, the window and threshold of the model it runs, its proxy login and
# the surface it is speaking on. A shell on a mind's host exports all of
# them, so without this a test reading one picks up the host's mind instead
# of the one it built — a real CODEX_HOME, a 1M window — and passes or fails
# by where it was run. Each test starts with none of them; a test that wants
# one sets it.
_HOST_MIND_VARS = (
    "MIND_NAME", "MIND_ID", "MIND_KEY", "MIND_KEY_FILE", "MIND_PROXY_KEY",
    "MIND_SERVER_PORT",
    "HIVE_MODEL_CONTEXT_WINDOW", "HIVE_ROTATION_THRESHOLD_TOKENS",
    "HIVE_SURFACE", "HIVE_SESSION_ID", "HIVE_PROJECT_DIR",
    "HIVE_MIND_SERVER_URL", "HIVE_PROXY_KEY", "HIVE_SERVICE",
    "HIVE_TOOLS_URL", "HIVE_TOOLS_TOKEN", "HIVE_CONSOLE_URL",
    "HIVEMIND_BROKER_URL",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_HOME", "CODEX_PROFILE", "CODEX_THREAD_ID",
    "DSH_HOME", "DSH_HOOKS_CONFIG", "DSH_PROXY_BASE_URL", "DSH_API_KEY",
    "DSH_MODEL", "DSH_MODEL_CONTEXT_WINDOW", "DSH_BIN", "DSH_SPAWN_DIR",
    "DSH_READ_LOG_CLI",
    "INFERENCE_PROXY_URL", "DESIGN_REPO_ROOTS",
    "CLIENT_REF", "SURFACE", "SURFACE_ID",
    "LUCENT_URL_SELF", "LUCENT_URL_HIVE", "LUCENT_BEARER_TOKEN",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_BASE_URL", "OPENAI_API_KEY",
)


@pytest.fixture(autouse=True)
def _no_host_mind_env(monkeypatch, tmp_path_factory):
    for name in _HOST_MIND_VARS:
        monkeypatch.delenv(name, raising=False)
    # With CLAUDE_CONFIG_DIR unset, the claude adapter's config is the home
    # directory's — the operator's own ~/.claude.json, which a terminal spawn
    # under test would otherwise write to.
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


def session_auth() -> dict:
    """What the gateway presents on this mind's session routes."""
    import mind_key

    held = os.environ.get("MIND_KEY") or os.environ["COMMS_BEARER_TOKEN"]
    return {"Authorization": f"Bearer {mind_key.gateway_credential(held)}"}


class _ListingResponse:
    def __init__(self, status: int, payload):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _ListingSession:
    def __init__(self, rows, *args, **kwargs):
        self._rows = rows

    def get(self, url, **_kwargs):
        if "/v1/models" in url:
            return _ListingResponse(200, {"data": self._rows})
        return _ListingResponse(404, {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def answer_listing(monkeypatch, rows: list[dict]) -> None:
    """The inference proxy, answering this mind's model listing with ``rows``.

    Stubbed at the transport, so everything between a route and the proxy —
    the URL, the key, the relay of each row — is the code under test.
    """
    import aiohttp

    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test:8899")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    monkeypatch.setattr(aiohttp, "ClientSession",
                        lambda *a, **k: _ListingSession(rows, *a, **k))


@pytest.fixture(autouse=True)
def _gateway_says_unmanaged(monkeypatch, tmp_path_factory):
    """The gateway's answer to "what may this mind use", for every test.

    A dsh spawn asks the gateway for the mind's role grants (feature 10.18)
    and refuses to start without an answer. No test here runs a gateway, so
    the network call — and only that — answers as a gateway would for a
    mind nobody has put under role management. A test about roles replaces
    it with the answer it needs.
    """
    from mind_templates import role_guard

    monkeypatch.setattr(role_guard, "fetch", lambda *a, **k: {"managed": False})
    # And what a Claude spawn writes for the guard goes nowhere near the
    # checkout's own data directory, which a live mind may be reading.
    monkeypatch.setenv("HIVE_ROLE_STATE_DIR", str(tmp_path_factory.mktemp("role-guard")))
