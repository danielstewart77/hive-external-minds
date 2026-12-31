"""A save made when a session rotates, and fails, is told to the mind (story 952).

The rotation checks are loaded as staged, by path, and the saves they make at
rotation are run for real: the project memories, the memory of the rotation and
the record of the turn. Only the transport is stubbed (``urlopen``, the one place
the process stops being ours). What is asserted is the note left on disk for the
mind's next message, which the per-message program shows; the real note module
(``staged-hooks/shared/save_notes.py``) reads it back.
"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

STAGED = Path(__file__).resolve().parents[1] / "staged-hooks"
COPIES = {
    "claude": STAGED / "claude" / "rotation_check.py",
    "codex": STAGED / "codex" / "rotation_check.py",
    "dsh": STAGED / "dsh" / "rotation_check.py",
    "mordecai-codex": STAGED / "mordecai-codex" / "rotation_check.py",
}
KEY = "a-key-that-must-never-appear"


class _Reply(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture(params=sorted(COPIES))
def hook(request, tmp_path, monkeypatch):
    for var in ("ROTATION_SPAWN", "HIVEMIND_SCHEDULED_TASK", "MIND_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SKIPPY_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("MORDECAI_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("HIVE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("AUTO_REMEMBER_LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setenv("HIVE_SESSION_ID", "conv1")
    monkeypatch.setenv("MIND_ID", "m1")
    path = COPIES[request.param]
    if request.param == "dsh":
        # The dsh copy imports a sibling that is installed beside it; the saves
        # under test never touch it.
        import sys
        import types
        monkeypatch.setitem(sys.modules, "dsh_transcript", types.ModuleType("dsh_transcript"))
    spec = importlib.util.spec_from_file_location(f"_rot_{request.param}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.tmp = tmp_path
    return module


def _cfg():
    return {"LUCENT_URL": "http://lucent.test", "LUCENT_BEARER": KEY,
            "COMMS_URL": "http://comms.test", "COMMS_BEARER": KEY}


def _notes(hook):
    folder = hook.tmp / "log" / "save-notes"
    return [json.loads(p.read_text()) for p in sorted(folder.glob("conv1.*.json"))] \
        if folder.is_dir() else []


def _answer(monkeypatch, hook, body=b"{}", status=200, fail=None):
    def fake(req, timeout=None):
        if fail:
            raise fail
        reply = _Reply(body)
        reply.status = status
        return reply
    monkeypatch.setattr(hook.urllib.request, "urlopen", fake)


PROJECT = [{"id": "p1", "name": "gardens", "active": True, "summary": "a project"}]


def test_a_project_memory_that_fails_to_save_is_told_to_the_next_message(hook, monkeypatch):
    import urllib.error
    _answer(monkeypatch, hook, fail=urllib.error.URLError("refused"))

    hook._write_project_memories(_cfg(), projects=PROJECT, mind_id="m1")

    notes = _notes(hook)
    assert len(notes) == 1 and notes[0]["kind"] == "a project memory"
    assert "could not be reached" in notes[0]["reason"]
    assert KEY not in json.dumps(notes) and "gardens" not in json.dumps(notes)


def test_a_save_answered_saved_but_with_no_identifier_is_a_failure(hook, monkeypatch):
    _answer(monkeypatch, hook, body=b"{}")

    results = hook._write_project_memories(_cfg(), projects=PROJECT, mind_id="m1")

    notes = _notes(hook)
    assert notes and "named nothing that was saved" in notes[0]["reason"]
    assert "stored_id" not in results[0]


def test_when_the_saves_work_nothing_is_noted(hook, monkeypatch):
    _answer(monkeypatch, hook, body=b'{"id": "e1"}')

    hook._write_project_memories(_cfg(), projects=PROJECT, mind_id="m1")

    assert _notes(hook) == []


def test_a_rotation_memory_that_fails_to_save_is_told_to_the_next_message(hook, monkeypatch):
    _answer(monkeypatch, hook, status=500)
    ok = hook._write_rotation_memory(_cfg(), session_id="s", mind_id="m1",
                                     client_ref="c", body={"carry_forward": "x"})

    assert ok is False
    notes = _notes(hook)
    assert notes and notes[0]["kind"] == "the memory of the rotation"


def test_a_turn_record_that_fails_to_save_is_told_to_the_next_message(hook, monkeypatch):
    import socket
    _answer(monkeypatch, hook, fail=socket.timeout("slow"))

    ok = hook._comms_record_turn(_cfg(), client_type="terminal", client_ref="c",
                                 role="user", content="words that must not be told")

    assert ok is False
    notes = _notes(hook)
    assert notes and notes[0]["kind"] == "the record of the turn"
    assert "did not answer in time" in notes[0]["reason"]
    assert "words that must not" not in json.dumps(notes)


def test_the_check_a_rotation_runs_for_itself_neither_writes_nor_shows_notes(hook, monkeypatch):
    import urllib.error
    monkeypatch.setenv("ROTATION_SPAWN", "1")
    _answer(monkeypatch, hook, fail=urllib.error.URLError("refused"))

    hook._write_project_memories(_cfg(), projects=PROJECT, mind_id="m1")

    assert _notes(hook) == []


def test_a_note_that_cannot_be_left_is_in_the_log_not_nowhere(hook, monkeypatch):
    import urllib.error
    blocker = hook.tmp / "blocked"
    blocker.write_text("a file where the notes folder should be")
    monkeypatch.setenv("AUTO_REMEMBER_LOG_DIR", str(blocker))
    _answer(monkeypatch, hook, fail=urllib.error.URLError("refused"))

    hook._write_project_memories(_cfg(), projects=PROJECT, mind_id="m1")

    log = (hook.tmp / "data" / "auto-remember" / "rotation.log").read_text()
    assert "a failed save could not be noted" in log and "a project memory" in log


#: The notes module is kept in hive-mind (twice) and here. This digest is also
#: pinned in hive-mind's tests/unit/test_after_turn_save_failures.py. A change to
#: the module must change both, or one repository's test fails.
PINNED = "3ba2d6ed759ede7b2e4150b9e67b5c20494d3513f86fbecf01898c691b93b371"


def test_the_notes_module_here_is_the_one_hive_mind_pins():
    import hashlib
    shared = STAGED / "shared" / "save_notes.py"
    assert hashlib.sha256(shared.read_bytes()).hexdigest() == PINNED, (
        "the notes module differs from the copy hive-mind pins: change both "
        "repositories together (hive-mind tests/unit/test_after_turn_save_failures.py)")


def test_a_key_file_that_cannot_be_used_at_rotation_is_told_to_the_next_message(hook, monkeypatch):
    """Behaviour 3 for a mind that reads its key from a file: the rotation's saves
    run with the key in the environment, and the mind is told the file was the cause."""
    monkeypatch.setenv("MIND_KEY_FILE", str(hook.tmp / "no-such.key"))
    monkeypatch.setenv("MIND_KEY", KEY)

    assert hook._mind_key() == KEY
    hook._mind_key()  # told once, not on every read

    notes = _notes(hook)
    assert len(notes) == 1 and notes[0]["kind"] == "the file that holds this mind's key"
    assert "could not be read" in notes[0]["reason"] and KEY not in json.dumps(notes)


def test_a_key_file_holding_a_key_is_the_key_a_rotation_save_presents(hook, monkeypatch):
    """Behaviour 3: a save made at rotation by a mind whose key is in a file is
    presented with that key (a store that took any other would refuse it)."""
    seen = []
    key_file = hook.tmp / "mind.key"
    key_file.write_text("the-key-in-the-file-9876\n")
    monkeypatch.setenv("MIND_KEY_FILE", str(key_file))
    monkeypatch.setenv("MIND_KEY", KEY)

    def fake(req, timeout=None):
        seen.append(req.get_header("Authorization"))
        reply = _Reply(b'{"id": "e1"}')
        return reply
    monkeypatch.setattr(hook.urllib.request, "urlopen", fake)
    cfg = {"LUCENT_URL": "http://lucent.test", "LUCENT_BEARER": hook._mind_key(),
           "COMMS_URL": "http://comms.test", "COMMS_BEARER": hook._mind_key()}

    hook._write_project_memories(cfg, projects=PROJECT, mind_id="m1")

    assert seen == ["Bearer the-key-in-the-file-9876"] and _notes(hook) == []
