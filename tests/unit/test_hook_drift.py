"""Whether a deployed hook still matches the copy this repo ships.

Hooks are per-mind files outside git, so editing one is deploying it, and
nothing has ever compared the result against the staged original. On
2026-11-13 that cost a measurable amount: Hex's ``rotation_check.py``
predated the rename of ``OWNER_TYPE`` to ``SURFACE``, so it queried the
gateway with an empty client type, read the unscoped answer as "no active
session", and never rotated — its transcript reached ~950k tokens, resent
uncached on every turn, which emptied the account's five-hour allowance in
about ninety minutes.

A deployed copy is allowed to differ in exactly two things: the name of its
project-root variable and that variable's default. Those are normalized
before hashing, which is the whole reason this is a comparison and not a
``sha256sum``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.stateless.hook_drift import hook_drift


def _manifest(tmp_path: Path, targets: list[dict]) -> Path:
    path = tmp_path / "targets.json"
    path.write_text(json.dumps({"targets": targets}))
    return path


def test_a_deployed_hook_that_drifted_from_the_staged_copy_is_named(tmp_path):
    """The Hex case, reduced: a deployed copy still reading the variable the
    staged one renamed. Nothing else in the repo notices, which is why it ran
    for weeks."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    (staged_dir / "dsh" / "rotation_check.py").write_text(
        'ROOT = os.environ.get("SKIPPY_PROJECT_ROOT", "/repo")\n'
        'client_type = os.environ.get("SURFACE", "")\n'
    )
    deployed = tmp_path / "hex-rotation_check.py"
    deployed.write_text(
        'ROOT = os.environ.get("HEX_PROJECT_ROOT", "/usr/src/app")\n'
        'client_type = os.environ.get("OWNER_TYPE", "")\n'
    )
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": str(deployed), "mind": "HEX",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [r["path"] for r in report if r["status"] == "drifted"] == [str(deployed)]


def test_a_deployed_hook_differing_only_in_its_own_mind_and_root_matches(tmp_path):
    """The inverse, and the reason a plain checksum was not enough: every
    mind's copy names its own project root, so a comparison that called that
    drift would report every target forever and be ignored within a day."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    (staged_dir / "dsh" / "rotation_check.py").write_text(
        'ROOT = os.environ.get("SKIPPY_PROJECT_ROOT", "/repo")\n'
        'client_type = os.environ.get("SURFACE", "")\n'
    )
    deployed = tmp_path / "hex-rotation_check.py"
    deployed.write_text(
        'ROOT = os.environ.get("HEX_PROJECT_ROOT", "/usr/src/app")\n'
        'client_type = os.environ.get("SURFACE", "")\n'
    )
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": str(deployed), "mind": "HEX",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [r["status"] for r in report] == ["matches"]


def test_a_target_that_is_not_installed_is_reported_rather_than_passed_over(tmp_path):
    """A hook that is simply absent reads as "nothing to compare", and a
    report that quietly omits it says the fleet is clean when a mind has no
    rotation check at all."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    (staged_dir / "dsh" / "rotation_check.py").write_text("x = 1\n")
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": str(tmp_path / "nowhere.py"), "mind": "HEX",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [r["status"] for r in report] == ["missing"]


def test_a_mind_whose_name_is_an_ordinary_word_is_not_reported_over_it(tmp_path):
    """Hex, specifically. Normalizing by substituting the bare mind name turned
    ``uuid4().hex`` in a comment into ``uuid4().<<MIND>>`` on Hex's copy and
    left it alone on every other, so the one mind this tool was written for
    was reported as drifted over a word Python owns. Word boundaries are no
    defence: in ``.hex`` the name is a whole word."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    body = (
        '#   conversation_id = uuid4().hex\n'
        'client_type = os.environ.get("SURFACE", "")\n'
    )
    (staged_dir / "dsh" / "rotation_check.py").write_text(
        'ROOT = os.environ.get("SKIPPY_PROJECT_ROOT", "/repo")\n' + body
    )
    deployed = tmp_path / "hex-rotation_check.py"
    deployed.write_text(
        'ROOT = os.environ.get("HEX_PROJECT_ROOT", "/usr/src/app")\n' + body
    )
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": str(deployed), "mind": "HEX",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [r["status"] for r in report] == ["matches"]


def test_every_shape_a_mind_name_takes_in_these_files_is_normalized(tmp_path):
    """The identity is not one line. Each copy also names a ``<MIND>_ROOT``
    constant, a ``<mind>_root`` parameter and itself in prose, and a
    normalization covering only the ``_PROJECT_ROOT`` declaration reports
    every other mind as permanently drifted — which is the same way the
    hand-maintained hash column became noise nobody read."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    (staged_dir / "dsh" / "rotation_check.py").write_text(
        '"""No imports from skippy\'s core/."""\n'
        'SKIPPY_ROOT = Path(os.environ.get("SKIPPY_PROJECT_ROOT", "/opt/mind-skippy"))\n'
        'def seed(skippy_root: Path) -> None: ...\n'
    )
    deployed = tmp_path / "hex-rotation_check.py"
    deployed.write_text(
        '"""No imports from hex\'s core/."""\n'
        'HEX_ROOT = Path(os.environ.get("HEX_PROJECT_ROOT", "/usr/src/app"))\n'
        'def seed(hex_root: Path) -> None: ...\n'
    )
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": str(deployed), "mind": "HEX",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [r["status"] for r in report] == ["matches"]


def test_the_exit_code_is_what_a_scheduled_run_reads(tmp_path, capsys):
    """The module calls this the gate: a cron entry decides whether to spend a
    session on remediation from the status alone. A report that printed drift
    and still exited 0 would be read as a clean fleet forever."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    (staged_dir / "dsh" / "rotation_check.py").write_text("x = 1\n")
    deployed = tmp_path / "deployed.py"
    deployed.write_text("x = 2\n")
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": str(deployed), "mind": "BOB",
    }])

    drifted = hook_drift.main(
        ["--manifest", str(manifest), "--staged-dir", str(staged_dir)])
    deployed.write_text("x = 1\n")
    matching = hook_drift.main(
        ["--manifest", str(manifest), "--staged-dir", str(staged_dir)])

    assert (drifted, matching) == (1, 0)


def test_a_manifest_naming_no_targets_is_never_clean(tmp_path):
    """The failure this tool exists to catch, one level up. A key typo, a
    truncated write or an edit that drops the array would otherwise print
    "clean" and exit 0 over a fleet nobody checked — a stale record with no
    symptom, which is exactly how Hex's hook went unnoticed."""
    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    typo = tmp_path / "targets.json"
    typo.write_text(json.dumps({"target": [{"staged": "x", "path": "y"}]}))

    report = hook_drift.compare(typo, staged_dir)
    code = hook_drift.main(["--manifest", str(typo), "--staged-dir", str(staged_dir)])

    assert [r["status"] for r in report] == ["no-targets"]
    assert code == 1


def test_an_unreadable_manifest_is_not_reported_as_drift(tmp_path, capsys):
    """Exit 2, not 1. A gate that cannot read its own manifest has found no
    drift, and giving both the same status sends a remediation session at the
    wrong thing."""
    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    broken = tmp_path / "targets.json"
    broken.write_text("{not json")

    code = hook_drift.main(
        ["--manifest", str(broken), "--staged-dir", str(staged_dir)])

    assert code == 2
    assert json.loads(capsys.readouterr().out)["clean"] is False


def test_a_copy_declaring_no_identity_is_flagged_as_compared_bytewise(tmp_path):
    """The codex hooks read ``HIVE_PROJECT_DIR`` rather than
    ``<MIND>_PROJECT_ROOT``, so nothing is normalized and the comparison is a
    plain checksum. Correct for one target, permanent drift the moment that
    file is deployed to a second mind — so the report says which comparison
    it actually made."""
    staged_dir = tmp_path / "staged"
    (staged_dir / "codex").mkdir(parents=True)
    body = 'ROOT = Path(os.environ.get("HIVE_PROJECT_DIR", "/repo"))\n'
    (staged_dir / "codex" / "rotation_check.py").write_text(body)
    deployed = tmp_path / "deployed.py"
    deployed.write_text(body)
    manifest = _manifest(tmp_path, [{
        "staged": "codex/rotation_check.py", "host": "local",
        "path": str(deployed), "mind": "SKIPPY",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [(r["status"], r["normalized"]) for r in report] == [("matches", False)]


def test_a_target_named_from_the_home_folder_is_read_from_that_home(tmp_path, monkeypatch):
    """The manifest names no one's home: a path written from ``~`` is the
    same file the absolute path was, so the comparison still reads it."""
    home = tmp_path / "home"
    (home / "hooks").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    body = 'ROOT = os.environ.get("SKIPPY_PROJECT_ROOT", "/repo")\n'
    (staged_dir / "dsh" / "rotation_check.py").write_text(body)
    (home / "hooks" / "rotation_check.py").write_text(body)
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "local",
        "path": "~/hooks/rotation_check.py", "mind": "SKIPPY",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [(r["status"], r["path"]) for r in report] == [
        ("matches", str(home / "hooks" / "rotation_check.py"))]


def test_a_remote_host_named_by_a_variable_is_that_variable_s_value(tmp_path, monkeypatch):
    """The manifest names no address: the host comes from the environment,
    and the remote path keeps its ``~`` for the remote shell."""
    monkeypatch.setenv("HOOK_HOST_UNDER_TEST", "box.example")
    staged_dir = tmp_path / "staged"
    (staged_dir / "dsh").mkdir(parents=True)
    (staged_dir / "dsh" / "rotation_check.py").write_text("x = 1\n")
    manifest = _manifest(tmp_path, [{
        "staged": "dsh/rotation_check.py", "host": "${HOOK_HOST_UNDER_TEST}",
        "path": "~/hooks/rotation_check.py", "mind": "HEX",
    }])

    report = hook_drift.compare(manifest, staged_dir)

    assert [(r["host"], r["path"]) for r in report] == [
        ("box.example", "~/hooks/rotation_check.py")]
