"""The handover's budget, trimming and walk rules, driven by entries built in
the test itself."""

from __future__ import annotations

import json
import shutil

import pytest

import transcript

def _entries(count: int) -> list[dict]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "kind": "text",
         "text": f"turn {i:04d} " + "x" * 2000, "name": None}
        for i in range(count)
    ]


def test_an_oversized_handover_keeps_the_summary_and_drops_the_oldest_first(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    sid = "11111111-2222-4333-8444-555555555555"
    path = transcript.claude_path(sid, project)
    path.parent.mkdir(parents=True)
    with path.open("w") as handle:
        for entry in _entries(200):
            handle.write(json.dumps({
                "type": entry["role"],
                "message": {"role": entry["role"], "content": [
                    {"type": "text", "text": entry["text"]}]},
            }) + "\n")
    summary = "SUMMARY: the user asked for a harness switch.\n" + "s" * 3000
    window = 40_000

    budget = transcript.budget_bytes(window)
    rendered = transcript.handover("claude", conversation_id=sid, summary=summary,
                                   budget=budget, project_dir=project)

    assert len(rendered.encode()) <= window * 4 // 2
    assert len(rendered.encode()) <= 120_000
    assert summary in rendered
    assert rendered.index(summary) < rendered.index("turn 0199")
    assert "turn 0199" in rendered
    assert "turn 0000" not in rendered


def test_an_unknown_window_caps_the_handover_at_120000_bytes():
    rendered = transcript.render(_entries(200), summary="kept", harness="codex",
                                 budget=transcript.budget_bytes(None))

    assert 100_000 < len(rendered.encode()) <= 120_000
    assert "kept" in rendered
    assert "turn 0199" in rendered


def test_a_conversation_with_no_transcript_yet_hands_over_its_summary_or_nothing(
    tmp_path, monkeypatch
):
    """A conversation that never had a turn has no file yet, and must stay
    switchable: that is an empty conversation, not an unreadable one."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    thread = "01a12667-0000-7000-8000-000000000000"

    bare = transcript.handover("codex", harness_sid=thread, project_dir=tmp_path)
    summarised = transcript.handover("codex", harness_sid=thread, summary="what happened",
                                     project_dir=tmp_path)

    assert bare == ""
    assert summarised.endswith("what happened")


def test_a_transcript_that_exists_but_cannot_be_read_is_refused_without_a_summary(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    thread = "01a12667-0000-7000-8000-000000000000"
    day = tmp_path / "codex" / "sessions" / "2026" / "10" / "10"
    day.mkdir(parents=True)
    (day / f"rollout-2026-10-10T00-00-00-{thread}.jsonl").write_bytes(
        b"\x28\xb5\x2f\xfd not a rollout\n\x00\x01garbage\n")

    with pytest.raises(transcript.UnreadableTranscript):
        transcript.handover("codex", harness_sid=thread, project_dir=tmp_path)
    assert transcript.handover(
        "codex", harness_sid=thread, summary="what happened", project_dir=tmp_path,
    ).endswith("what happened")


# ---------------------------------------------------------------------------
# Grill round 1 — trimming and readers
# ---------------------------------------------------------------------------

def _entry(role, kind, text, name=None):
    return {"role": role, "kind": kind, "text": text, "name": name}


def test_an_oversized_newest_block_is_cut_to_half_the_room_and_the_walk_goes_on():
    older = _entry("user", "text", "the older question")
    huge = _entry("assistant", "text", "START " + "y" * 50_000 + " THE CONCLUSION")
    budget = 6_000

    rendered = transcript.render([older, huge], harness="claude", budget=budget)

    assert len(rendered.encode()) <= budget
    assert "THE CONCLUSION" in rendered          # prose keeps its tail
    assert "START" not in rendered
    assert "[trimmed]" in rendered
    assert "the older question" in rendered       # the walk did not stop


def test_an_oversized_tool_call_keeps_its_head():
    call = _entry("assistant", "tool_use", "command: HEAD-OF-CALL " + "z" * 50_000 + " TAIL",
                  name="Bash")

    rendered = transcript.render([call], harness="claude", budget=5_000)

    assert "[tool call: Bash]\ncommand: HEAD-OF-CALL" in rendered
    assert "TAIL" not in rendered and "[trimmed]" in rendered


def test_a_previous_handover_in_the_transcript_is_trimmed_not_dropped():
    previous = transcript.render([_entry("user", "text", "x" * 80_000)], summary="FIRST SUMMARY",
                                 harness="codex")
    entries = [_entry("user", "text", previous), _entry("assistant", "text", "ok")]

    rendered = transcript.render(entries, harness="claude", budget=8_000)

    assert len(rendered.encode()) <= 8_000
    assert rendered.count("User: ") == 1 and "Assistant: ok" in rendered


def test_the_render_never_exceeds_120000_bytes_whatever_the_budget():
    entries = [_entry("user", "text", f"turn {i} " + "w" * 3000) for i in range(100)]

    rendered = transcript.render(entries, harness="dsh", budget=10_000_000)

    assert 100_000 < len(rendered.encode()) <= 120_000


@pytest.mark.parametrize("budget", [1_500, 2_000, 3_333, 5_000])
def test_the_omitted_marker_counts_against_the_budget(budget):
    entries = [_entry("user", "text", f"turn {i} " + "q" * 400) for i in range(30)]

    rendered = transcript.render(entries, harness="claude", budget=budget)

    assert "[earlier turns omitted to fit the handover]" in rendered
    assert len(rendered.encode()) <= budget


def test_a_single_line_tool_result_is_cut_to_its_byte_cap():
    result = "R" * (transcript.RESULT_BYTES * 3)

    rendered = transcript.render([_entry("user", "tool_result", result)], harness="claude")

    kept = rendered.split("[tool result]\n", 1)[1]
    assert kept.endswith("\n[trimmed]")
    assert len(kept.removesuffix("\n[trimmed]").encode()) == transcript.RESULT_BYTES


def test_a_delegate_s_sidechain_entries_are_not_handed_over(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    sid = "22222222-2222-4222-8222-222222222222"
    path = transcript.claude_path(sid, tmp_path / "project")
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "message": {"role": "user", "content": "mine to ask"}},
        {"type": "assistant", "isSidechain": True, "agentId": "a1",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "DELEGATE WORK"}]}},
        {"type": "assistant", "message": {"role": "assistant",
                                          "content": [{"type": "text", "text": "mine to answer"}]}},
    ]) + "\n")

    rendered = transcript.handover("claude", conversation_id=sid, project_dir=tmp_path / "project")

    assert "mine to ask" in rendered and "mine to answer" in rendered
    assert "DELEGATE WORK" not in rendered




def test_a_dsh_log_whose_last_frame_is_still_open_is_read(tmp_path, monkeypatch):
    if not shutil.which("zstd"):
        pytest.skip("zstd is not installed")
    monkeypatch.setenv("DSH_READ_LOG_CLI", str(tmp_path / "no-reader.js"))
    import subprocess

    closed = subprocess.run(["zstd", "-q", "-c"], input=b'{"type":"session","id":"x"}\n',
                            capture_output=True, check=True).stdout
    running = subprocess.run(["zstd", "-q", "-c"],
                             input=b"".join(b'{"type":"turn/start","n":%d}\n' % i
                                            for i in range(3000)),
                             capture_output=True, check=True).stdout
    log = tmp_path / "session.jsonl.zstd"
    log.write_bytes(closed + running[:-12])

    lines = transcript.read_dsh_log_lines(log)

    assert json.loads(lines[0]) == {"type": "session", "id": "x"}


# ---------------------------------------------------------------------------
# Grill round 2
# ---------------------------------------------------------------------------

def test_a_prior_handover_with_no_transcript_yet_is_handed_over(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

    rendered = transcript.handover("claude", conversation_id="never-spoke", project_dir=tmp_path,
                                   prior_handover="EARLIER HISTORY", had_turns=False)

    assert "EARLIER HISTORY" in rendered


def test_a_prior_handover_goes_before_the_transcript_and_keeps_its_tail(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    sid = "33333333-3333-4333-8333-333333333333"
    path = transcript.claude_path(sid, tmp_path / "project")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "user", "message": {"role": "user",
                                                            "content": "the newest question"}}) + "\n")
    prior = "PRIOR-HEAD " + "p" * 40_000 + " PRIOR-TAIL"

    rendered = transcript.handover("claude", conversation_id=sid, project_dir=tmp_path / "project",
                                   prior_handover=prior, budget=8_000)

    assert len(rendered.encode()) <= 8_000
    assert rendered.index("PRIOR-TAIL") < rendered.index("the newest question")
    assert "PRIOR-HEAD" not in rendered


def test_a_summary_over_half_the_budget_is_cut_to_its_tail():
    summary = "SUMMARY-HEAD " + "s" * 30_000 + " SUMMARY-TAIL"
    entries = [_entry("user", "text", "a recent turn")]

    rendered = transcript.render(entries, summary=summary, harness="claude", budget=10_000)

    assert len(rendered.encode()) <= 10_000
    assert "SUMMARY-TAIL" in rendered and "SUMMARY-HEAD" not in rendered
    assert "[summary]\n[trimmed]" in rendered
    assert "a recent turn" in rendered
    summary_block = rendered.split("[summary]\n", 1)[1].split("\n\n[transcript]")[0]
    assert len(("[summary]\n" + summary_block).encode()) <= 10_000 // 2






def test_an_undeclared_codex_home_has_no_rollouts(monkeypatch, tmp_path):
    monkeypatch.delenv("CODEX_HOME", raising=False)

    assert transcript.codex_home() is None
    assert transcript.codex_path("01a1262d-156a-77e3-90c9-6f1621d96390") is None


def test_a_block_too_small_to_cut_does_not_stop_the_walk():
    oldest = _entry("user", "text", "OLDEST-SMALL")
    huge = _entry("assistant", "text", "h" * 20_000)
    newest = _entry("user", "text", "NEWEST")
    alone = transcript.render([newest], harness="claude")
    omitted = len("[earlier turns omitted to fit the handover]".encode()) + 2
    # Room after the newest turn: enough for the small oldest turn, too little
    # for half of it to hold a cut of the huge one.
    budget = len(alone.encode()) + 2 + omitted + 2 + 300

    rendered = transcript.render([oldest, huge, newest], harness="claude", budget=budget)

    assert len(rendered.encode()) <= budget
    assert "NEWEST" in rendered
    assert "hhhh" not in rendered
    assert "OLDEST-SMALL" in rendered


def test_the_log_reader_is_the_one_in_the_tree_runtime_yaml_launches(tmp_path, monkeypatch):
    """The reader ships beside the launcher, so the launcher's tree names it.

    An install that keeps its dsh tree anywhere but /opt/dsh names the
    launcher in runtime.yaml, and cannot name the reader in its ``.env``:
    dsh refuses a ``DSH_`` variable there. Falling back to ``zstd`` instead
    loses the frame a running conversation has not closed — its latest
    turns — from every handover.
    """
    import runtime_config

    monkeypatch.setenv("MIND_NAME", "atlas")
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
    tree = tmp_path / "dsh-tree"
    launcher = tree / "apps" / "cli" / "lib" / "bin.js"
    reader = tree / "packages" / "session" / "session-persistence-jsonl" / "lib" / "read-log-cli.js"
    for path in (launcher, reader):
        path.parent.mkdir(parents=True)
        path.write_text("")
    (tmp_path / "minds" / "atlas").mkdir(parents=True)
    (tmp_path / "minds" / "atlas" / "runtime.yaml").write_text(
        f"name: atlas\ndsh_bin: {launcher}\n")

    assert transcript.read_log_cli() == str(reader)


def _pane_opening_handover() -> str:
    """What a pane is opened on after a chat-surface switch: the planted turn,
    then an opening turn joined to its message by the fold separator."""
    return transcript.render([
        _entry("user", "text", "Remember the codeword plumzq77."),
        _entry("assistant", "text", "OK"),
        _entry("user", "text", f"an earlier handover{transcript.FOLD_SEPARATOR}What was the codeword?"),
        _entry("assistant", "text", "plumzq77"),
    ], harness="claude")


def test_a_dsh_pane_s_opening_context_is_handed_over(tmp_path):
    log = tmp_path / "session.jsonl"
    log.write_text("\n".join(json.dumps(e) for e in [
        {"type": "session", "version": 0, "id": "c1", "cwd": "/srv"},
        {"type": "user/message", "seq": 1, "data": {
            "content": [{"type": "text", "text": _pane_opening_handover()}],
            "source": {"kind": "plugin", "plugin": "hive-terminal-context"}}},
        {"type": "assistant/message", "seq": 2, "data": {
            "message": {"content": [{"type": "text", "text": "Understood."}]}}},
    ]) + "\n")

    rendered = transcript.render(transcript.dsh_entries(log), harness="dsh")

    assert "Remember the codeword plumzq77." in rendered
    assert "Assistant: Understood." in rendered


def test_a_codex_pane_opened_on_a_handover_keeps_what_precedes_its_separators(tmp_path):
    rollout = tmp_path / "rollout-2026-10-11T16-00-00-019e0000-0000-7000-8000-000000000001.jsonl"
    rollout.write_text("\n".join(json.dumps(e) for e in [
        {"type": "response_item", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": _pane_opening_handover()}]}},
        {"type": "response_item", "payload": {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "Understood."}]}},
    ]) + "\n")

    rendered = transcript.render(transcript.codex_entries(rollout), harness="codex")

    assert "Remember the codeword plumzq77." in rendered
    assert "What was the codeword?" in rendered
