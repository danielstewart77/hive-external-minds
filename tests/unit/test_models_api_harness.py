"""A mind's picker asks the merged listing for its own harness.

Requirement 4, consumer half: the proxy can only filter to what this mind
can address if the mind says which harness it is. Nothing in the URL
identifies it any more, so a request that forgets the parameter gets the
union — every model, including ones this harness cannot send a request in.
"""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlparse

import pytest

import models_api

#: Where the mind under test keeps its runtime.yaml, for this test only.
_MIND_DIR: list = []


@pytest.fixture(autouse=True)
def _mind_dir(tmp_path):
    _MIND_DIR[:] = [tmp_path]
    yield
    _MIND_DIR.clear()


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """Records the URL and headers asked with, and answers with a catalog."""

    def __init__(self, recorder, payload, status=200, headers=None):
        self._recorder = recorder
        self._payload = payload
        self._status = status
        self.headers = headers

    def get(self, url, **_kwargs):
        self._recorder.append(url)
        return _Response(self._payload, self._status)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _install(
    monkeypatch,
    *,
    harness: str,
    payload,
    status: int = 200,
    base_url: str = "http://proxy.test:8899",
    seen_headers: list | None = None,
    percent_line: str | bytes = "",
) -> list[str]:
    urls: list[str] = []
    runtime = _MIND_DIR[0] / "runtime.yaml"
    runtime.write_bytes(f"harness: {harness}\n".encode() + (
        percent_line if isinstance(percent_line, bytes) else percent_line.encode()))
    monkeypatch.setattr(
        models_api,
        "_provider_env",
        lambda _name: {
            "INFERENCE_PROXY_URL": base_url,
            "MIND_PROXY_KEY": "hmp-test",
        },
    )
    monkeypatch.setattr(
        models_api.runtime_config, "load_runtime", lambda _name: {"harness": harness}
    )
    # The mind's own file, for what is read off it by path: one that says
    # nothing about rotation unless a test writes the line.
    monkeypatch.setattr(models_api.runtime_config, "runtime_path", lambda _name: runtime)

    def _make(**kw):
        if seen_headers is not None:
            seen_headers.append(kw.get("headers"))
        return _Session(urls, payload, status)

    monkeypatch.setattr(models_api.aiohttp, "ClientSession", _make)
    return urls


@pytest.mark.parametrize(
    "harness,expected",
    [("claude_cli", "claude"), ("codex_cli", "codex"), ("dsh_cli", "dsh")],
)
def test_the_picker_names_its_own_harness_on_the_merged_listing(
    monkeypatch, harness, expected
):
    urls = _install(monkeypatch, harness=harness, payload={"data": []})

    asyncio.run(models_api.build_catalog("skippy"))

    assert len(urls) == 1
    parsed = urlparse(urls[0])
    assert parsed.path == "/v1/models"
    assert parse_qs(parsed.query)["harness"] == [expected]


@pytest.mark.parametrize("named", ["claude", "codex", "dsh"])
def test_a_listing_for_a_named_harness_asks_as_that_harness(monkeypatch, named):
    """A conversation's own harness, not the mind's default, decides the ask.

    /model and /effort on a conversation running codex on a claude mind must
    list codex's models — and dsh asks as dsh, never folded into codex.
    """
    urls = _install(monkeypatch, harness="claude_cli", payload={"data": []})

    asyncio.run(models_api.build_catalog("skippy", harness=named))

    assert parse_qs(urlparse(urls[0]).query)["harness"] == [named]


def test_the_picker_relays_what_the_merged_listing_returned(monkeypatch):
    """The catalog is the proxy's answer, not a locally assembled one."""
    _install(
        monkeypatch,
        harness="claude_cli",
        payload={
            "data": [
                {
                    "id": "qwen35-131k",
                    "label": "Qwen 3.5",
                    "provider": "ollama",
                    "provider_label": "Ollama",
                    "wires": ["anthropic_messages", "openai_responses"],
                    "context_window": 131072,
                    "rotation_threshold_percent": 30,
                }
            ]
        },
    )

    rows = asyncio.run(models_api.build_catalog("skippy"))

    assert rows == [
        {
            "name": "qwen35-131k",
            "label": "Qwen 3.5",
            "provider": "ollama",
            "provider_label": "Ollama",
            # Relayed, not mapped: the window belongs to the model and the
            # proxy is the only thing that knows it.
            "context_window": 131072,
            # Not relayed: the percentage is this mind's, and a mind whose
            # file has no line rotates at the whole window.
            "rotation_threshold_percent": 100,
            # The proxy's row says nothing about images: unknown, not no.
            "accepts_images": None,
            # No levels on the proxy's row: the model takes no effort setting.
            "effort_levels": [],
        }
    ]


def test_each_row_carries_the_effort_levels_the_proxy_declares(monkeypatch):
    """The effort picker draws from this list, so the levels survive the
    relay in the proxy's order."""
    _install(
        monkeypatch,
        harness="claude_cli",
        payload={"data": [
            {"id": "claude-opus-5", "effort_levels": ["low", "medium", "high", "max"]},
        ]},
    )

    rows = asyncio.run(models_api.build_catalog("skippy"))

    assert rows[0]["effort_levels"] == ["low", "medium", "high", "max"]


def test_every_row_carries_this_mind_s_percentage_whatever_the_proxy_row_names(
    monkeypatch,
):
    """The gateway reads the rotation percentage off this listing, so it has
    to be the mind's own on every model the mind may run."""
    _install(
        monkeypatch,
        harness="claude_cli",
        payload={"data": [
            {"id": "glm-5.3", "context_window": 200_000, "rotation_threshold_percent": 30},
            {"id": "claude-opus-5", "context_window": 1_000_000},
        ]},
        percent_line="rotation_threshold_percent: 55\n",
    )

    rows = asyncio.run(models_api.build_catalog("skippy"))

    assert [row["rotation_threshold_percent"] for row in rows] == [55, 55]


@pytest.mark.parametrize("line", [
    "rotation_threshold_percent: 250\n",
    # A byte that is not UTF-8, as a hand edit on another machine leaves.
    b"rotation_threshold_percent: 30\ndescription: caf\xe9\n",
])
def test_a_file_that_gives_no_percentage_is_listed_as_unknown_and_keeps_its_windows(
    monkeypatch, line
):
    """The gateway multiplies this by the window: a bad line or an unreadable
    file is no rotation point, never the default and never the proxy's
    figure — and never the loss of the listing."""
    _install(
        monkeypatch,
        harness="claude_cli",
        payload={"data": [
            {"id": "glm-5.3", "context_window": 200_000, "rotation_threshold_percent": 30},
        ]},
        percent_line=line,
    )

    rows = asyncio.run(models_api.build_catalog("skippy"))

    assert rows[0]["context_window"] == 200_000
    assert rows[0]["rotation_threshold_percent"] is None


def test_the_picker_presents_this_mind_s_own_credential(monkeypatch):
    """Requirement 4 — the listing is filtered by the key, so it must carry one.

    What makes the picker equal to the permission is that the proxy sees this
    mind's own ``hmp-`` key. An unauthenticated request is a different question
    with a different answer.
    """
    headers: list = []
    _install(
        monkeypatch, harness="claude_cli", payload={"data": []}, seen_headers=headers,
    )

    asyncio.run(models_api.build_catalog("skippy"))

    assert headers[0]["Authorization"] == "Bearer hmp-test"


def test_a_mind_asking_on_a_retired_path_is_not_shown_as_empty(monkeypatch):
    """Requirement 3, consumer half — the 410 exists to be seen.

    The proxy answers a retired listing path with 410 precisely so a stale
    client does not read a 200 as an empty catalog. Swallowing it into an
    empty list defeats the retirement and renders a working mind as one with
    no models.
    """
    _install(monkeypatch, harness="claude_cli", payload={}, status=410)

    with pytest.raises(RuntimeError) as refused:
        asyncio.run(models_api.build_catalog("skippy"))

    assert "410" in str(refused.value)


def test_an_unreachable_proxy_is_an_empty_picker_not_an_error(monkeypatch):
    """Requirement 4 — the documented failure mode, asserted.

    "Nothing offered" and "the mind is down" need different words on screen,
    which only holds if this genuinely does not raise.
    """
    _install(monkeypatch, harness="claude_cli", payload={}, status=503)

    assert asyncio.run(models_api.build_catalog("skippy")) == []


def test_a_body_that_is_not_a_catalog_does_not_escape_as_an_error(monkeypatch):
    """Requirement 4 — a reachable proxy answering wrongly is still empty.

    A captive portal or a reverse proxy's own error page arrives as a 200
    carrying something that is not a listing, and reading it as one raised
    out of the route.
    """
    _install(monkeypatch, harness="claude_cli", payload="not a catalog")

    assert asyncio.run(models_api.build_catalog("skippy")) == []


def test_a_row_with_no_usable_name_is_not_offered(monkeypatch):
    """Requirement 4 — a blank row in a picker is a model nobody can choose."""
    _install(
        monkeypatch,
        harness="claude_cli",
        payload={"data": [{"id": "   "}, {"id": "real-model"}]},
    )

    rows = asyncio.run(models_api.build_catalog("skippy"))

    assert [row["name"] for row in rows] == ["real-model"]


def test_an_openai_configured_mind_does_not_ask_for_a_doubled_version(monkeypatch):
    """Requirement 4 — the version segment belongs to the SDK, not the listing.

    ``OPENAI_BASE_URL`` ends in ``/v1`` because that is what the OpenAI client
    is given; appending the listing path to it asks for ``/v1/v1/models`` and
    the mind shows an empty picker beside a claude mind that works.
    """
    urls = _install(
        monkeypatch,
        harness="codex_cli",
        payload={"data": []},
        base_url="http://proxy.test:8899/v1",
    )

    asyncio.run(models_api.build_catalog("skippy"))

    assert urlparse(urls[0]).path == "/v1/models"


def test_each_row_relays_whether_the_model_takes_images(monkeypatch):
    """Three states, relayed as the proxy gave them.

    The gateway hands a conversation holding images over rather than resume
    it on a text-only model, and treats unknown as text-only only then — so
    a no the proxy said must arrive as False, and silence as None.
    """
    _install(
        monkeypatch,
        harness="claude_cli",
        payload={"data": [
            {"id": "sees", "accepts_images": True},
            {"id": "blind", "accepts_images": False},
            {"id": "unmeasured"},
        ]},
    )

    rows = asyncio.run(models_api.build_catalog("skippy"))

    assert {row["name"]: row["accepts_images"] for row in rows} == {
        "sees": True, "blind": False, "unmeasured": None,
    }
