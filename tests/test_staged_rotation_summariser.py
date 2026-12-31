"""The rotation hook asks its summariser through the inference proxy.

Every staged copy of ``rotation_check.py`` composes a rotation's carry-forward
by asking a model. On 2026-12-29 the model moved from one server to another
and six minds' rotation summaries would have gone with the old server, because
the hooks named the model server's own address. The summariser is now asked at
the proxy, with the mind's own key, in the proxy's request format.

The transport is the only thing stood in for: what is asserted on is the
request the hook built and what it made of the answer.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
import urllib.error
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
COPIES = {name: STAGED / name / "rotation_check.py"
          for name in ("claude", "codex", "dsh", "mordecai-codex")}
PROXY = "http://proxy.test:8899"
KEY = "the-minds-own-key-0001"


class _Reply(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture(params=sorted(COPIES))
def hook(request, tmp_path, monkeypatch):
    for var in ("ROTATION_SPAWN", "HIVEMIND_SCHEDULED_TASK", "MIND_KEY_FILE",
                "DSH_PROXY_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SKIPPY_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("MORDECAI_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("HIVE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("AUTO_REMEMBER_LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setenv("INFERENCE_PROXY_URL", PROXY + "/v1/")
    monkeypatch.setenv("MIND_KEY", KEY)
    monkeypatch.setenv("OLLAMA_ROTATION_MODEL", "the-rotation-model")
    if request.param == "dsh":
        # The dsh copy imports a sibling installed beside it; asking the
        # summariser never touches it.
        monkeypatch.setitem(sys.modules, "dsh_transcript", types.ModuleType("dsh_transcript"))
    spec = importlib.util.spec_from_file_location(f"_summ_{request.param}", COPIES[request.param])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _answering(hook, monkeypatch, content):
    """Stand in for the wire; return the list the hook's requests land in."""
    sent = []

    def urlopen(req, timeout=None):
        sent.append(req)
        return _Reply(json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": content}}]}).encode())

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)
    return sent


def test_a_chunk_summary_is_asked_of_the_proxy_with_the_minds_key(hook, monkeypatch):
    sent = _answering(hook, monkeypatch, "what happened, briefly")

    text = hook._summarise_plain(hook._cfg(), "summarise this")

    (req,) = sent
    assert req.full_url == PROXY + "/v1/chat/completions"
    assert req.get_header("Authorization") == f"Bearer {KEY}"
    body = json.loads(req.data)
    assert body["model"] == "the-rotation-model"
    assert body["messages"] == [{"role": "user", "content": "summarise this"}]
    assert text == "what happened, briefly"


def test_a_structured_summary_carries_its_schema_to_the_proxy_and_comes_back_parsed(
    hook, monkeypatch
):
    schema = {"type": "object", "properties": {"topic": {"type": "string"}},
              "required": ["topic"]}
    sent = _answering(hook, monkeypatch, json.dumps({"topic": "the move to vLLM"}))

    answer = hook._summarise_structured(hook._cfg(), "what was this about", schema)

    (req,) = sent
    assert req.full_url == PROXY + "/v1/chat/completions"
    assert json.loads(req.data)["response_format"]["json_schema"]["schema"] == schema
    assert answer == {"topic": "the move to vLLM"}


def test_a_proxy_that_refuses_leaves_the_summary_empty_and_says_so_in_the_log(
    hook, monkeypatch
):
    logged = []
    monkeypatch.setattr(hook, "_log", logged.append)

    def refuse(req, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(hook.urllib.request, "urlopen", refuse)

    assert hook._summarise_plain(hook._cfg(), "summarise this", retries=0) == ""
    assert any("summariser call failed" in line and "connection refused" in line
               for line in logged)
    assert not any(KEY in line for line in logged)


def test_every_summariser_call_is_memory_work_sent_ahead_and_given_fifteen_minutes(
    hook, monkeypatch
):
    """Feature 1119: a rotation summary is memory work. The local model server
    (vLLM, priority scheduling) serves a lower priority sooner and gives every
    request that names none the default 0, and the call waits as long as a
    request on that shared card can be held before it is answered."""
    sent, waits = [], []

    def urlopen(req, timeout=None):
        sent.append(req)
        waits.append(timeout)
        return _Reply(json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": '{"topic": "t"}'}}]}).encode())

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)

    hook._summarise_plain(hook._cfg(), "summarise this")
    hook._summarise_structured(hook._cfg(), "what was this about", {"type": "object"})

    assert [json.loads(r.data)["priority"] < 0 for r in sent] == [True, True]
    assert waits == [15 * 60, 15 * 60]


@pytest.mark.parametrize("ran_out", [
    TimeoutError("timed out"),
    urllib.error.URLError(TimeoutError("timed out")),
], ids=["reading", "connecting"])
@pytest.mark.parametrize("kind", ["plain", "structured"])
def test_a_summariser_call_that_used_its_whole_wait_is_not_asked_again(
    hook, monkeypatch, ran_out, kind
):
    """Feature 1119: fifteen minutes is the most a summary call waits before it
    counts as failed; a retry after a timeout would make it thirty."""
    asked = []

    def urlopen(req, timeout=None):
        asked.append(req)
        raise ran_out

    monkeypatch.setattr(hook.urllib.request, "urlopen", urlopen)

    if kind == "plain":
        assert hook._summarise_plain(hook._cfg(), "summarise this") == ""
    else:
        assert hook._summarise_structured(hook._cfg(), "what", {"type": "object"}) is None
    assert len(asked) == 1
