"""The context-budget gate's verdict, which is what cron acts on."""

import importlib.util
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools/stateless/context_budget/context_budget.py"


@pytest.fixture()
def budget(monkeypatch):
    spec = importlib.util.spec_from_file_location("context_budget", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # No lucent in a test run: the two remote sources must come back
    # unmeasured rather than silently scoring nothing.
    monkeypatch.delenv("LUCENT_URL_SELF", raising=False)
    monkeypatch.delenv("LUCENT_URL", raising=False)
    return mod


def test_frontmatter_counts_only_name_and_description(budget, tmp_path):
    """The harness listing carries those two fields, so only they are charged."""
    skill = tmp_path / "SKILL.md"
    skill.write_text(
        "---\nname: thing\ndescription: does a thing\n---\n\n" + ("body. " * 400),
        encoding="utf-8",
    )
    size, counted = budget._frontmatter_bytes([skill])
    assert counted == 1
    assert size < 60, "the body must not be charged to the listing"


def test_a_file_with_no_frontmatter_is_not_counted(budget, tmp_path):
    loose = tmp_path / "SKILL.md"
    loose.write_text("just prose, no frontmatter\n", encoding="utf-8")
    assert budget._frontmatter_bytes([loose]) == (0, 0)


def test_unreadable_source_is_reported_rather_than_scored_zero(budget, tmp_path):
    """An absent source must fail the gate: zero bytes is not a clean pass."""
    budget.MEMORY_INDEX = tmp_path / "nope" / "MEMORY.md"
    report = budget.collect(ceiling_tokens=10_000_000)
    assert "memory_index" in report["unmeasured"]
    memory_row = next(s for s in report["sources"] if s["source"] == "memory_index")
    assert memory_row["bytes"] is None
    assert memory_row["state"] == "absent"
    assert report["over_budget"] is False


def test_over_budget_tracks_the_ceiling(budget, tmp_path):
    big = tmp_path / "CLAUDE.md"
    big.write_text("x" * 40_000, encoding="utf-8")
    budget.PROJECT_DIR = tmp_path
    tight = budget.collect(ceiling_tokens=100)
    assert tight["over_budget"] is True
    assert tight["over_by_tokens"] == tight["total_tokens_est"] - 100
    loose = budget.collect(ceiling_tokens=10_000_000)
    assert loose["over_budget"] is False
    assert loose["over_by_tokens"] == 0

