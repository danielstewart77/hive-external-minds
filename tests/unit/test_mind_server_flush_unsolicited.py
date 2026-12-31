"""Unit tests for the pre-send flush of unsolicited harness output.

A completed background task notification is a full harness turn: assistant
text followed by its own ``result`` event. If that output is still sitting in
the pipe when the next user message is written, the request reader stops at
*that* ``result``, hands the notification back as the answer, and leaves the
real reply for whatever the user sends next — a permanent one-turn lag.

``_flush_unsolicited`` drains that stale output before the write, routing
assistant text to the proactive queue when the surface can deliver it.
"""

import sys
import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from hive_surfaces import proactive


@pytest.fixture()
def _mock_mind_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MIND_ID", "ada")
    monkeypatch.setenv("MIND_NAME", "ada")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


@pytest.fixture()
def mind_server_mod(_mock_mind_env):
    with patch.dict("sys.modules", {"minds.ada.implementation": MagicMock()}):
        with patch("mind_server._setup_config_dir"):
            import importlib
            import mind_server
            importlib.reload(mind_server)
            # The default harness's adapter, stubbed for this route's tests.
            mind_server.impl = sys.modules["minds.ada.implementation"]
            mind_server._ADAPTERS[mind_server._DEFAULT_HARNESS] = mind_server.impl
            yield mind_server


@pytest.fixture(autouse=True)
def _fresh_queue():
    proactive._reset()
    yield
    proactive._reset()


def _assistant_text_event(text: str) -> bytes:
    return (json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
    }) + "\n").encode()


def _result_event() -> bytes:
    return (json.dumps({"type": "result", "session_id": "abc"}) + "\n").encode()


class _FakeStdout:
    """Serves queued byte lines, then blocks — a live but silent subprocess."""

    def __init__(self, lines):
        self._lines = list(lines)
        self._idle = asyncio.Event()

    async def readline(self):
        if self._lines:
            return self._lines.pop(0)
        await self._idle.wait()
        return b""


def _make_session(lines, chat_id=555, chat_surface="telegram"):
    proc = MagicMock()
    proc.stdout = _FakeStdout(lines)
    proc.returncode = None
    return {
        "proc": proc,
        "model": "sonnet",
        "chat_id": chat_id,
        "chat_surface": chat_surface,
        "in_flight": False,
        "stdout_lock": asyncio.Lock(),
        "cancel_event": asyncio.Event(),
    }


async def test_stale_notification_turn_is_consumed_before_send(mind_server_mod):
    """The whole stale turn, result event included, is drained."""
    session = _make_session([
        _assistant_text_event("background agent finished"),
        _result_event(),
    ])
    consumed = await mind_server_mod._flush_unsolicited(
        session, session["proc"], "sess-1"
    )
    assert consumed == 2
    # Nothing left to satisfy the request that is about to be written.
    remaining = session["proc"].stdout._lines
    assert remaining == []


async def test_flushed_assistant_text_goes_to_proactive_queue(mind_server_mod):
    """Unsolicited text is delivered, not silently dropped, on a chat surface."""
    session = _make_session([_assistant_text_event("unprompted thought")], chat_id=777)
    await mind_server_mod._flush_unsolicited(session, session["proc"], "sess-1")
    assert not proactive._queue.empty()
    assert await proactive.get() == (777, "unprompted thought", 0)


async def test_what_the_gateway_hands_over_after_a_wake_goes_to_the_telegram_queue(
        mind_server_mod):
    """Daniel, 2026-11-24: a planner's question, said in a wake turn, never
    reached Telegram. Nobody reads the stream of a turn the gateway started."""
    answer = await mind_server_mod.hand_to_surface(
        "sess-1", {"chat_id": "5550001", "text": "The planner asks."})

    assert answer == {"queued": True}
    assert await proactive.get() == (5550001, "The planner asks.", 0)


async def test_quiet_pipe_flushes_nothing(mind_server_mod):
    """The common case — no stale output — consumes nothing and returns fast."""
    session = _make_session([])
    consumed = await asyncio.wait_for(
        mind_server_mod._flush_unsolicited(session, session["proc"], "sess-1"),
        timeout=2.0,
    )
    assert consumed == 0
    assert proactive._queue.empty()


async def test_web_tile_client_ref_does_not_raise(mind_server_mod):
    """A non-numeric client_ref has nowhere to deliver; it must not blow up.

    Web terminal tiles carry a ``terminal-<uuid>`` client_ref. int() on that
    raises ValueError, which would kill the flush mid-turn.
    """
    session = _make_session(
        [_assistant_text_event("dropped")],
        chat_id="terminal-9f2c1e40-0000-4000-8000-000000000000",
    )
    consumed = await mind_server_mod._flush_unsolicited(
        session, session["proc"], "sess-1"
    )
    assert consumed == 1
    assert proactive._queue.empty()


async def test_missing_stdout_is_a_noop(mind_server_mod):
    """SDK-backed minds expose no subprocess stdout."""
    session = {"proc": None, "chat_id": 1, "chat_surface": "telegram"}
    assert await mind_server_mod._flush_unsolicited(session, None, "sess-1") == 0


def test_proactive_chat_id_rejects_non_numeric(mind_server_mod):
    tg = {"chat_surface": "telegram"}
    assert mind_server_mod._proactive_chat_id({**tg, "chat_id": "555"}) == 555
    assert mind_server_mod._proactive_chat_id({**tg, "chat_id": 555}) == 555
    assert mind_server_mod._proactive_chat_id({**tg, "chat_id": "terminal-abc"}) is None
    assert mind_server_mod._proactive_chat_id({**tg, "chat_id": None}) is None
    assert mind_server_mod._proactive_chat_id({}) is None


def test_proactive_chat_id_refuses_every_surface_but_telegram(mind_server_mod):
    """The queue's only consumer is the Telegram bot, so only its refs qualify.

    A Discord channel snowflake is a valid integer and an invalid Telegram
    chat; without the surface check it is handed over and retried for hours.
    """
    snowflake = 1100000000000000001
    assert mind_server_mod._proactive_chat_id(
        {"chat_surface": "discord", "chat_id": snowflake}
    ) is None
    assert mind_server_mod._proactive_chat_id(
        {"chat_surface": "console", "chat_id": 4242}
    ) is None
    assert mind_server_mod._proactive_chat_id(
        {"chat_surface": None, "chat_id": 4242}
    ) is None
    assert mind_server_mod._proactive_chat_id(
        {"chat_surface": "telegram", "chat_id": snowflake}
    ) == snowflake


def test_spawn_records_the_surface_its_client_ref_belongs_to(mind_server_mod):
    """The spawn stores the resolved chat surface beside the ref it came with.

    Without it `_proactive_chat_id` has nothing to check and every numeric ref
    looks like a Telegram chat.
    """
    assert mind_server_mod.chat_surface("discord:some-mind") == "discord"
    assert mind_server_mod.chat_surface("telegram:some-mind") == "telegram"
    assert mind_server_mod.chat_surface("terminal") == "console"
    assert mind_server_mod.chat_surface(None) == ""


@pytest.mark.asyncio
async def test_an_undeliverable_unsolicited_turn_reaches_the_journal(
    mind_server_mod, caplog
):
    """A turn with nowhere to go must not vanish without a trace.

    The queue is process memory and the harness has already let go of the
    text, so this is the last copy. A Discord-owned, scheduler or
    unnamed-surface session dropped the assistant text with no log line at
    all, and `_flush_unsolicited` logged a count that names no content — the
    same loss the surfaces core's own abandon branch writes the text for,
    precisely because it is the last copy.
    """
    import logging

    session = _make_session(
        [_assistant_text_event("the answer nobody will ever see"), _result_event()],
        chat_id=1100000000000000001,
    )
    session["chat_surface"] = "discord"

    async def refused(payload):
        return {"ok": False, "error": "no active session"}

    with caplog.at_level(logging.WARNING), \
            patch.object(mind_server_mod, "_post_record_turn", refused):
        await mind_server_mod._flush_unsolicited(
            session, session["proc"], "sess-undeliverable"
        )
        await session["unsolicited_writer"]

    assert any(
        "the answer nobody will ever see" in r.getMessage() for r in caplog.records
    ), "the text itself goes in the record, not just a count"


@pytest.mark.asyncio
async def test_a_turn_the_mind_took_by_itself_is_written_to_the_gateways_history(
    mind_server_mod, caplog
):
    """A background job's report on a session only the gateway can reach."""
    import logging

    session = _make_session(
        [_assistant_text_event("the jobs finished"),
         _assistant_text_event("and here is what they found"), _result_event()],
        chat_id="staff-1", chat_surface="web",
    )
    sent = []

    async def gateway(payload):
        sent.append(payload)
        return {"ok": True, "session_id": "sess-web"}

    with caplog.at_level(logging.WARNING), \
            patch.object(mind_server_mod, "_post_record_turn", gateway):
        await mind_server_mod._flush_unsolicited(
            session, session["proc"], "sess-web")
        await session["unsolicited_writer"]

    assert sent == [
        {"client_type": "web", "client_ref": "staff-1", "role": "assistant",
         "content": "the jobs finished"},
        {"client_type": "web", "client_ref": "staff-1", "role": "assistant",
         "content": "and here is what they found"},
    ]
    assert not any("undeliverable" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_turn_the_gateway_filed_under_another_conversation_stays_in_the_journal(
    mind_server_mod, caplog
):
    """The surface's active conversation is not always the one that spoke."""
    import logging

    session = _make_session(
        [_assistant_text_event("said on the older conversation"),
         _result_event()],
        chat_id="terminal", chat_surface="web",
    )

    async def gateway(payload):
        return {"ok": True, "session_id": "some-other-session"}

    with caplog.at_level(logging.WARNING), \
            patch.object(mind_server_mod, "_post_record_turn", gateway):
        await mind_server_mod._flush_unsolicited(
            session, session["proc"], "sess-web")
        await session["unsolicited_writer"]

    assert any("said on the older conversation" in r.getMessage()
               for r in caplog.records)
