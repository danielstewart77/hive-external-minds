"""The composed prompt has to survive ``execve``.

Linux caps a *single* exec argument at ``MAX_ARG_STRLEN`` — 32 pages, 131,072
bytes on a 4k-page host — independently of ``ARG_MAX``, which bounds the
argument list as a whole. The claude harness takes the whole composed system
prompt as one ``--append-system-prompt`` argument, so the per-argument cap is
the one that decides whether a mind can speak.

Exceeding it is not a degraded prompt. ``execve`` fails before the process
exists, the gateway reports ``session.create.failed``, and the mind's service
goes on reporting healthy — a mind that is up and mute.

**The constants are anchored against the real kernel, not against themselves.**
An earlier version of this file asserted ``result <= MODULE.CONSTANT`` while
building its input from that same constant; the whole suite then passed with
the cap set 64× too high, reproducing the original bug in full. Every ceiling
here is pinned by actually calling ``execve``.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
STAGED_CHECK = REPO / "staged-hooks" / "claude" / "rotation_check.py"
LIVE_HOOKS_DIR = Path.home() / ".claude" / "hooks"


def _load_staged_check():
    """The rotation check as this repo has it, not as the host has it."""
    if str(LIVE_HOOKS_DIR) not in sys.path:
        sys.path.insert(0, str(LIVE_HOOKS_DIR))
    spec = importlib.util.spec_from_file_location(
        "staged_rotation_check", STAGED_CHECK
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _execve_takes(nbytes: int) -> bool:
    """Whether the kernel on this host will carry one argument of ``nbytes``.

    The ground truth every ceiling in this change is derived from. /bin/true
    is used rather than `claude` so the probe costs nothing and cannot fail
    for a reason of its own.
    """
    try:
        subprocess.run(["/bin/true", "x" * nbytes], check=True)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# The constants are the kernel's, not ours
# ---------------------------------------------------------------------------


def test_the_declared_arg_ceiling_is_the_one_the_kernel_actually_enforces():
    """Pins MAX_ARG_STRLEN to reality. Breaks if the constant drifts either way."""
    from mind_templates import claude_cli

    limit = claude_cli.MAX_ARG_STRLEN
    assert _execve_takes(limit - 1), "one byte under the declared limit must exec"
    assert not _execve_takes(limit), "the declared limit itself must not exec"


def test_the_carry_forward_ceiling_leaves_room_for_the_rest_of_the_prompt():
    """The carry-forward is one block among several in an argument the kernel
    bounds. A ceiling at or above the kernel's is not a ceiling."""
    check = _load_staged_check()
    from mind_templates import claude_cli

    # Room for the soul, the recent-memory block and the surface prompt
    # beside it, all inside one execve argument.
    assert check.CARRY_FORWARD_MAX_BYTES < claude_cli.MAX_ARG_STRLEN * 3 // 4
    assert check.CARRY_FORWARD_TURNS_MAX_BYTES < check.CARRY_FORWARD_MAX_BYTES
    assert _execve_takes(check.CARRY_FORWARD_MAX_BYTES)


# ---------------------------------------------------------------------------
# The rotation check does not record a carry-forward too large to be used
# ---------------------------------------------------------------------------


def _transcript(tmp_path: Path, turns: list[tuple[str, str]]) -> Path:
    path = tmp_path / "transcript.jsonl"
    with path.open("w") as fh:
        for role, text in turns:
            fh.write(json.dumps({
                "type": role,
                "message": {"content": [{"type": "text", "text": text}]},
            }) + "\n")
    return path


@pytest.mark.skipif(not STAGED_CHECK.is_file(), reason="no staged rotation check")
def test_a_carry_forward_of_enormous_turns_is_capped_and_keeps_the_newest(tmp_path):
    """Six turns is not a size. One paste-heavy turn reached 129KB on its own."""
    check = _load_staged_check()
    path = _transcript(tmp_path, [
        ("user", "A" * 50_000),
        ("assistant", "B" * 50_000),
        ("user", "C" * 50_000),
        ("assistant", "THE NEWEST THING SAID"),
    ])

    turns = check._read_turns(path, n=6,
                              max_bytes=check.CARRY_FORWARD_TURNS_MAX_BYTES)

    total = sum(len(t["text"].encode("utf-8")) for t in turns)
    assert total <= check.CARRY_FORWARD_TURNS_MAX_BYTES
    assert _execve_takes(total)
    assert turns[-1]["text"].endswith("THE NEWEST THING SAID")


@pytest.mark.skipif(not STAGED_CHECK.is_file(), reason="no staged rotation check")
def test_turns_dropped_to_fit_are_counted_in_the_carry_forward(tmp_path):
    """Six turns asked for and two delivered must not read as complete."""
    check = _load_staged_check()
    path = _transcript(tmp_path, [
        ("user", "A" * 50_000),
        ("assistant", "B" * 50_000),
        ("user", "C" * 50_000),
        ("assistant", "THE NEWEST THING SAID"),
    ])

    turns = check._read_turns(path, n=6,
                              max_bytes=check.CARRY_FORWARD_TURNS_MAX_BYTES)

    note = turns[0]["text"]
    assert "dropped" in note
    assert "2" in note, f"should name how many were dropped, got {note!r}"


@pytest.mark.skipif(not STAGED_CHECK.is_file(), reason="no staged rotation check")
def test_a_single_turn_larger_than_the_whole_budget_survives_as_its_tail(tmp_path):
    """Dropping the latest exchange entirely is worse than showing it short."""
    check = _load_staged_check()
    cap = check.CARRY_FORWARD_TURNS_MAX_BYTES
    path = _transcript(tmp_path, [
        ("user", "D" * (cap * 2) + " WHAT THEY ASKED LAST"),
    ])

    turns = check._read_turns(path, n=6, max_bytes=cap)

    assert len(turns) == 1
    assert len(turns[0]["text"].encode("utf-8")) <= cap
    assert turns[0]["text"].endswith(" WHAT THEY ASKED LAST")
    assert "trimmed" in turns[0]["text"]


@pytest.mark.skipif(not STAGED_CHECK.is_file(), reason="no staged rotation check")
def test_the_whole_rendered_carry_forward_is_capped_not_just_its_dialogue(tmp_path):
    """The summary, projects, decisions and next step are rendered beside the
    dialogue and none of them is bounded anywhere else."""
    check = _load_staged_check()
    bloated = "## Summary of the previous session\nSUMMARY-TEXT\n" \
              + ("padding line\n" * 20_000) \
              + "\n---\nROTATION EPILOGUE TAIL"

    out = check._cap_carry_forward(bloated)

    assert len(out.encode("utf-8")) <= check.CARRY_FORWARD_MAX_BYTES
    assert _execve_takes(len(out.encode("utf-8")))
    # Both ends survive: the summary the epilogue refers to, and the epilogue.
    assert "SUMMARY-TEXT" in out
    assert out.endswith("ROTATION EPILOGUE TAIL")
    assert "trimmed" in out


@pytest.mark.skipif(not STAGED_CHECK.is_file(), reason="no staged rotation check")
def test_a_carry_forward_that_already_fits_is_not_touched():
    check = _load_staged_check()
    text = "## Summary of the previous session\nshort and whole"
    assert check._cap_carry_forward(text) == text


@pytest.mark.skipif(not STAGED_CHECK.is_file(), reason="no staged rotation check")
def test_the_whole_conversation_summariser_declines_the_carry_forward_budget(tmp_path):
    """``_transcript_blob_full`` feeds summarisation and must see everything.

    Pinned at the caller, not at a default argument: capping it there passed
    the previous version of this test and silently truncated every summary.
    """
    check = _load_staged_check()
    big = "E" * (check.CARRY_FORWARD_TURNS_MAX_BYTES * 2)
    path = _transcript(tmp_path, [("user", big)])

    blob = check._transcript_blob_full(path)

    assert len(blob.encode("utf-8")) > check.CARRY_FORWARD_TURNS_MAX_BYTES
    assert big in blob


# ---------------------------------------------------------------------------
# The spawn refuses an oversized argument, and names the right one
# ---------------------------------------------------------------------------


def _spawn(**kwargs):
    from mind_templates import claude_cli

    return asyncio.run(claude_cli.spawn(
        session_id="sess-1",
        model="claude-opus-5",
        resume_sid="conv-1",
        mcp_config="",
        **kwargs,
    ))


def test_an_oversized_prompt_is_refused_by_name_rather_than_as_an_errno():
    from mind_templates import claude_cli

    oversized = "z" * (claude_cli.MAX_ARG_STRLEN + 1)

    with pytest.raises(claude_cli.SpawnArgTooLarge) as caught:
        _spawn(system_prompt_blocks=oversized)

    assert caught.value.flag == "--append-system-prompt"
    assert caught.value.size == len(oversized.encode("utf-8"))
    # The whole point: not the kernel's errno, which names no argument and
    # points the reader at ARG_MAX, which is not the limit being hit.
    assert not isinstance(caught.value, OSError)
    assert "ARG_MAX" in str(caught.value)


def test_a_prompt_counted_in_characters_would_slip_past_the_guard():
    """The kernel counts bytes. A prompt of multi-byte characters is under the
    limit by length and over it by size, which is the case a character count
    lets through."""
    from mind_templates import claude_cli

    # Three bytes per character: under the limit in characters, over in bytes.
    chars = (claude_cli.MAX_ARG_STRLEN // 2)
    prompt = "→" * chars
    assert len(prompt) < claude_cli.MAX_ARG_STRLEN < len(prompt.encode("utf-8"))

    with pytest.raises(claude_cli.SpawnArgTooLarge) as caught:
        _spawn(system_prompt_blocks=prompt)

    assert caught.value.size == len(prompt.encode("utf-8"))

    # And again at the argv guard, which measures independently of the
    # prompt check above and has its own chance to count characters.
    with pytest.raises(claude_cli.SpawnArgTooLarge) as caught:
        claude_cli._refuse_oversized_args(["claude", "--mcp-config", prompt])

    assert caught.value.size == len(prompt.encode("utf-8"))


def test_the_guard_refuses_exactly_what_the_kernel_refuses_and_no_more():
    """The boundary is ``>=``, because the kernel's ceiling covers the NUL.

    A guard one byte loose passes an argument execve then rejects — the bug
    this change exists to remove. A guard one byte tight refuses an argument
    that would have worked, and the mind goes mute for no reason. Both ends
    are pinned, and ``_execve_takes`` above proves the constant is the
    kernel's.
    """
    from mind_templates import claude_cli

    limit = claude_cli.MAX_ARG_STRLEN

    # Largest argument the kernel carries: accepted.
    claude_cli._refuse_oversized_args(["claude", "--flag", "z" * (limit - 1)])

    # Smallest the kernel refuses: refused here too, before execve sees it.
    with pytest.raises(claude_cli.SpawnArgTooLarge):
        claude_cli._refuse_oversized_args(["claude", "--flag", "z" * limit])


def test_the_surface_prompt_is_blamed_when_it_is_the_half_that_overflows():
    """The gateway sizes the prompt blocks and knows nothing of the surface
    prompt appended after them. Blaming the gateway sends the reader to the
    carry-forward for a field the gateway never saw."""
    from mind_templates import claude_cli

    blocks = "b" * (claude_cli.MAX_ARG_STRLEN // 2)
    surface = "s" * (claude_cli.MAX_ARG_STRLEN // 2 + 10)

    with pytest.raises(claude_cli.SpawnArgTooLarge) as caught:
        _spawn(system_prompt_blocks=blocks, surface_prompt=surface)

    message = str(caught.value)
    assert "surface" in message.lower()
    assert f"{len(surface):,}" in message


def test_an_oversized_argument_that_is_not_the_prompt_is_named_correctly():
    """The class exists to name which argument was too large. Reporting the
    system prompt for an oversized --mcp-config is a wrong answer dressed as
    a diagnostic."""
    from mind_templates import claude_cli

    cmd = ["claude", "-p", "--mcp-config", "m" * (claude_cli.MAX_ARG_STRLEN + 1)]

    with pytest.raises(claude_cli.SpawnArgTooLarge) as caught:
        claude_cli._refuse_oversized_args(cmd)

    assert caught.value.flag == "--mcp-config"
