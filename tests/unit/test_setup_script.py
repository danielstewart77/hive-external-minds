"""End-to-end tests for setup.sh's scaffold + installer emission.

Each test copies the repo skeleton into a tmp dir and runs setup.sh
unattended (all answers as flags, stdin closed), then asserts on the
artifacts. No sudo, no venv build (a fake .venv/bin/python3 short-circuits
it), no network.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# The minimum tree setup.sh touches.
_SKELETON = [
    "setup.sh",
    ".env.example",
    "config.yaml.example",
    "souls/example.md",
    "mind_templates/claude_cli.py",
    "mind_templates/codex_cli.py",
    "mind_templates/dsh_cli.py",
]


@pytest.fixture()
def repo(tmp_path):
    for rel in _SKELETON:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)
    (tmp_path / "minds").mkdir()
    # Short-circuit the venv build in the systemd path.
    fake_python = tmp_path / ".venv" / "bin" / "python3"
    fake_python.parent.mkdir(parents=True)
    fake_python.symlink_to(Path("/usr/bin/python3"))
    fake_tmux = tmp_path / ".test-bin" / "tmux"
    fake_tmux.parent.mkdir()
    fake_tmux.write_text("#!/bin/sh\nexit 0\n")
    fake_tmux.chmod(0o755)
    return tmp_path


def _run(repo: Path, *flags: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PATH"] = f"{repo / '.test-bin'}:{env['PATH']}"
    # A mind's key file goes in a folder of its own outside the checkout; the
    # test's is inside its scratch folder, never the real home.
    env["MIND_KEY_DIR"] = str(repo.parent / f"{repo.name}-keys")
    return subprocess.run(
        ["bash", str(repo / "setup.sh"), *flags],
        cwd=repo, capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL, env=env,
    )


def test_scaffolds_mind_and_stamps_env(repo):
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--surfaces", "telegram", "--port", "8425")
    assert result.returncode == 0, result.stderr

    runtime = (repo / "minds/atlas/runtime.yaml").read_text()
    assert "name: atlas" in runtime
    assert "profile: standard" in runtime
    assert "role: sandboxed" in runtime
    assert "deployment: systemd" in runtime
    assert "harness: claude_cli" in runtime
    assert "- telegram" in runtime

    env = (repo / ".env").read_text()
    assert "MIND_NAME=atlas" in env
    assert "MIND_SERVER_PORT=8425" in env
    # MIND_ID stamped with a real uuid, not left blank
    mind_id_line = [line for line in env.splitlines() if line.startswith("MIND_ID=")][0]
    assert len(mind_id_line.split("=", 1)[1]) == 36

    assert (repo / "souls/atlas.md").exists()


def test_a_scaffolded_mind_starts_with_a_rotation_threshold_of_thirty_percent(repo):
    """A runtime.yaml with no line rotates at the whole window, so a new mind
    is written one, in the form the mind's own reader accepts."""
    import rotation_policy

    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--surfaces", "telegram", "--port", "8425")
    assert result.returncode == 0, result.stderr

    policy = rotation_policy.read_policy(repo / "minds/atlas/runtime.yaml")
    assert (policy["status"], policy["percentage"]) == ("ok", 30)


def test_stamps_the_owner_lowercased_into_runtime_yaml(repo):
    result = _run(repo, "--name", "atlas", "--owner", "Robin",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--surfaces", "none", "--port", "8421")
    assert result.returncode == 0, result.stderr
    assert "owner: robin" in (
        repo / "minds/atlas/runtime.yaml"
    ).read_text().splitlines()


def test_a_mind_with_no_owner_is_refused_before_anything_is_written(repo):
    """Comms would refuse its registration; setup says so first."""
    result = _run(repo, "--name", "atlas",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--surfaces", "none", "--port", "8421")
    assert result.returncode != 0
    assert "owner" in result.stderr.lower()
    assert not (repo / "minds/atlas").exists()


def test_omitted_profile_defaults_to_standard_when_unattended(repo):
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "windows-task", "--harness", "codex_cli",
                  "--surfaces", "none", "--port", "8421")
    assert result.returncode == 0, result.stderr
    assert "profile: standard" in (repo / "minds/atlas/runtime.yaml").read_text()


def test_systemd_emits_unit_with_repo_paths(repo):
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "operator",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--surfaces", "none", "--port", "8421")
    assert result.returncode == 0, result.stderr
    unit = (repo / "deploy/atlas.service").read_text()
    assert f"WorkingDirectory={repo}" in unit
    assert f"EnvironmentFile={repo}/.env" in unit
    assert "launch_mind_server_and_bots.py" in unit
    assert "/home/" not in unit.split("Environment=PATH=")[0]  # no foreign homes outside PATH


def test_container_emits_compose_with_operator_host_mount(repo):
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "operator",
                  "--deployment", "container", "--harness", "codex_cli",
                  "--surfaces", "telegram", "--port", "8432")
    assert result.returncode == 0, result.stderr
    compose = (repo / "docker-compose.yml").read_text()
    assert "container_name: hive-edge-mind-atlas" in compose
    assert "- /:/host" in compose          # operator posture
    assert '- "8432:8432"' in compose
    assert "http://hive-comms:8424" not in compose
    assert "http://hive-lucent:8424" not in compose
    assert "name: hivemind" not in compose
    assert 'driver: json-file' in compose
    assert 'max-size: "20m"' in compose
    assert 'max-file: "5"' in compose


def test_container_satellite_gets_project_mount_only(repo):
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "container", "--harness", "codex_cli",
                  "--surfaces", "telegram", "--port", "8432")
    assert result.returncode == 0, result.stderr
    compose = (repo / "docker-compose.yml").read_text()
    assert "- /:/host" not in compose
    assert "- .:/usr/src/app:rw" in compose


def test_windows_task_emits_ps1_installer(repo):
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "windows-task", "--harness", "codex_cli",
                  "--surfaces", "telegram", "--port", "8433")
    assert result.returncode == 0, result.stderr
    ps1 = (repo / "deploy/setup-task.ps1").read_text()
    assert "atlasBot" in ps1
    assert "launch_windows.py" in ps1
    assert "New-ScheduledTaskTrigger -AtLogOn" in ps1


def test_sentinel_profile_is_recorded_without_changing_runtime_shape(repo):
    result = _run(repo, "--name", "hex", "--owner", "daniel", "--profile", "sentinel",
                  "--role", "operator", "--deployment", "container",
                  "--harness", "codex_cli", "--surfaces", "telegram",
                  "--port", "8433")
    assert result.returncode == 0, result.stderr

    runtime = (repo / "minds/hex/runtime.yaml").read_text()
    assert "profile: sentinel" in runtime
    assert "container_name: hive-edge-mind-hex" in (
        repo / "docker-compose.yml"
    ).read_text()


def test_rejects_bad_inputs(repo):
    assert _run(repo, "--name", "Bad Name!", "--owner", "daniel", "--role", "sandboxed",
                "--deployment", "systemd", "--harness", "claude_cli",
                "--surfaces", "none", "--port", "8421").returncode != 0
    assert _run(repo, "--name", "atlas", "--owner", "daniel", "--profile", "unknown",
                "--role", "sandboxed", "--deployment", "systemd",
                "--harness", "claude_cli", "--surfaces", "none",
                "--port", "8421").returncode != 0
    assert _run(repo, "--name", "ok", "--owner", "daniel", "--role", "emperor",
                "--deployment", "systemd", "--harness", "claude_cli",
                "--surfaces", "none", "--port", "8421").returncode != 0
    assert _run(repo, "--name", "ok", "--owner", "daniel", "--role", "sandboxed",
                "--deployment", "cloud", "--harness", "claude_cli",
                "--surfaces", "none", "--port", "8421").returncode != 0
    assert _run(repo, "--name", "ok", "--owner", "daniel", "--role", "sandboxed",
                "--deployment", "systemd", "--harness", "no_such_harness",
                "--surfaces", "none", "--port", "8421").returncode != 0


@pytest.mark.parametrize(
    "harness,provider,model",
    [
        ("claude_cli", "anthropic", "claude-sonnet-5"),
        ("claude_cli", "ollama", "qwen3:8b"),
        ("codex_cli", "openai", "gpt-5.4"),
        ("codex_cli", "ollama", "qwen3:8b"),
    ],
)
@pytest.mark.parametrize("deployment", ["systemd", "container", "windows-task"])
def test_every_harness_provider_pair_scaffolds(
    repo, harness, provider, model, deployment
):
    """Harness and provider are orthogonal — all four pairs install, on
    every deployment. Provider used to be baked into the harness name, which
    made codex-on-ollama unreachable."""
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "operator",
                  "--deployment", deployment, "--harness", harness,
                  "--provider", provider, "--surfaces", "telegram",
                  "--port", "8421")
    assert result.returncode == 0, result.stderr

    runtime = (repo / "minds/atlas/runtime.yaml").read_text()
    assert f"harness: {harness}" in runtime
    assert f"provider: {provider}" in runtime
    assert f"default_model: {model}" in runtime


def test_rejects_harness_provider_pairs_the_cli_cannot_serve(repo):
    for harness, provider in [("claude_cli", "openai"), ("codex_cli", "anthropic")]:
        result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "operator",
                      "--deployment", "systemd", "--harness", harness,
                      "--provider", provider, "--surfaces", "none",
                      "--port", "8421")
        assert result.returncode != 0, f"{harness}+{provider} should be rejected"
        assert provider in result.stderr

    bogus = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "operator",
                 "--deployment", "systemd", "--harness", "claude_cli",
                 "--provider", "bogus", "--surfaces", "none", "--port", "8421")
    assert bogus.returncode != 0


def test_satellite_role_is_accepted_and_normalised(repo):
    """The Hive console emits --role satellite; setup.sh's word is sandboxed.
    The console's spelling has to install, and only one reaches runtime.yaml."""
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "satellite",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--provider", "anthropic", "--surfaces", "none",
                  "--port", "8421")
    assert result.returncode == 0, result.stderr

    runtime = (repo / "minds/atlas/runtime.yaml").read_text()
    assert "role: sandboxed" in runtime
    assert "satellite" not in runtime


def test_existing_env_mind_id_is_reused(repo):
    (repo / ".env").write_text("MIND_NAME=old\nMIND_ID=11111111-2222-3333-4444-555555555555\n")
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "windows-task", "--harness", "codex_cli",
                  "--surfaces", "none", "--port", "8421")
    assert result.returncode == 0, result.stderr
    runtime = (repo / "minds/atlas/runtime.yaml").read_text()
    assert "mind_id: 11111111-2222-3333-4444-555555555555" in runtime
    env = (repo / ".env").read_text()
    assert env.count("MIND_ID=") == 1
    assert "MIND_ID=11111111-2222-3333-4444-555555555555" in env


def test_next_steps_names_the_surfaces_upgrade(repo):
    """Installing requirements.txt does not move the surfaces core.

    It tracks `main`, so the version never changes between commits and pip
    compares versions — a mind that re-ran its install stayed on whatever
    commit it first received, silently. An operator reading these steps is
    the one who has to know that, because nothing in pip's output says it.
    """
    result = _run(repo, "--name", "atlas", "--owner", "daniel", "--role", "sandboxed",
                  "--deployment", "systemd", "--harness", "claude_cli",
                  "--surfaces", "telegram", "--port", "8425")

    assert result.returncode == 0, result.stderr
    assert "scripts/upgrade-surfaces.sh" in result.stdout


def _flags(name="atlas"):
    return ("--name", name, "--owner", "daniel", "--role", "sandboxed", "--deployment", "systemd",
            "--harness", "claude_cli", "--surfaces", "telegram", "--port", "8425")


def test_codex_and_dsh_homes_are_declared_inside_the_install(repo):
    """~/.codex and ~/.dsh are every mind's on this machine; never a default."""
    result = _run(repo, *_flags())
    assert result.returncode == 0, result.stderr

    env = (repo / ".env").read_text().splitlines()
    assert f"CODEX_HOME={repo}/minds/atlas/.codex" in env
    assert (repo / "minds" / "atlas" / ".dsh").is_dir()

    (repo / ".env").write_text("\n".join(
        "CODEX_HOME=/elsewhere/.codex" if line.startswith("CODEX_HOME=") else line
        for line in env) + "\n")
    assert _run(repo, *_flags()).returncode == 0
    assert "CODEX_HOME=/elsewhere/.codex" in (repo / ".env").read_text().splitlines()


def test_an_installed_skill_with_no_reference_is_adopted_not_replaced(repo, tmp_path):
    for rel in ("skill_reference.py", "tools/stateless/skill_render/skill_render.py",
                "specs/skills/remember/SKILL.md", "specs/skills/save-session/SKILL.md"):
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)
    claude = tmp_path / "claude-home"
    tuned = claude / "skills" / "remember" / "SKILL.md"
    tuned.parent.mkdir(parents=True)
    tuned.write_text("---\nname: remember\ndescription: mine\n---\nTuned for this mind.\n")
    shutil.copy2(repo / ".env.example", repo / ".env")
    with open(repo / ".env", "a") as env:
        env.write(f"CLAUDE_CONFIG_DIR={claude}\n")

    result = _run(repo, *_flags())
    assert result.returncode == 0, result.stderr

    reference = repo / "minds" / "atlas" / "reference" / "skills"
    assert (reference / "remember" / "SKILL.md").read_text().endswith("Tuned for this mind.\n")
    assert tuned.read_text().endswith("Tuned for this mind.\n")
    assert (reference / "save-session" / "SKILL.md").read_bytes() == (
        REPO_ROOT / "specs" / "skills" / "save-session" / "SKILL.md").read_bytes()


def test_no_dsh_variable_is_written_into_the_env_dsh_starts_beside(repo):
    """dsh refuses to start from a directory whose .env sets a DSH_ variable.

    A mind spawns dsh in its own install, beside this .env — so one written
    here is a dsh that dies on its first import, every turn, while the
    listing reports it available.
    """
    result = _run(repo, *_flags())
    assert result.returncode == 0, result.stderr

    env = (repo / ".env").read_text().splitlines()
    assert [line for line in env if line.startswith("DSH_")] == []


# Q13
def test_a_rerun_keeps_an_existing_reference(repo):
    for rel in ("skill_reference.py", "tools/stateless/skill_render/skill_render.py",
                "specs/skills/save-session/SKILL.md"):
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)
    assert _run(repo, *_flags()).returncode == 0
    reference = repo / "minds" / "atlas" / "reference" / "skills" / "save-session" / "SKILL.md"
    reference.write_text(reference.read_text() + "Tuned after install.\n")

    assert _run(repo, *_flags()).returncode == 0

    assert reference.read_text().endswith("Tuned after install.\n")


@pytest.mark.parametrize("key", ["~abc", "abc:~def", "--key"])
def test_a_key_a_sourcing_shell_would_rewrite_is_refused_and_not_written(repo, key):
    result = _run(repo, *_flags(), "--key", key)
    assert result.returncode != 0
    assert ("tilde" in result.stderr) == ("~" in key)
    env = repo / ".env"
    lines = env.read_text().splitlines() if env.exists() else []
    assert not [l for l in lines if l.startswith("MIND_KEY=") and len(l) > len("MIND_KEY=")]


def _key_file(repo: Path) -> Path:
    return repo.parent / f"{repo.name}-keys" / "key"


def test_a_key_is_written_to_a_private_file_in_a_folder_of_its_own_and_never_to_env(repo):
    assert _run(repo, *_flags(), "--key", "abc.DEF-123_x~y=z").returncode == 0

    key_file = _key_file(repo)
    assert key_file.read_text() == "abc.DEF-123_x~y=z\n"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(key_file.parent.stat().st_mode) == 0o700
    env = (repo / ".env").read_text()
    assert "abc.DEF-123_x~y=z" not in env and "\nMIND_KEY=" not in "\n" + env
    assert f"MIND_KEY_FILE={key_file}\n" in env
    assert [p.name for p in key_file.parent.iterdir()] == ["key"]


def test_a_key_file_already_there_is_not_replaced_by_a_rerun(repo):
    assert _run(repo, *_flags(), "--key", "first-key-0123456789").returncode == 0

    again = _run(repo, *_flags(), "--key", "other-key-0123456789")

    assert again.returncode == 0
    assert _key_file(repo).read_text() == "first-key-0123456789\n"
    assert "already holds" in again.stderr


def test_a_key_an_older_setup_left_in_env_moves_into_the_file_and_leaves_env(repo):
    assert _run(repo, *_flags()).returncode == 0
    with (repo / ".env").open("a") as stream:
        stream.write("MIND_KEY=older-key-0123456789\n")

    assert _run(repo, *_flags()).returncode == 0

    assert _key_file(repo).read_text() == "older-key-0123456789\n"
    assert "older-key-0123456789" not in (repo / ".env").read_text()


def test_a_key_too_short_to_be_a_key_is_refused_and_no_file_is_made(repo):
    result = _run(repo, *_flags(), "--key", "abc")

    assert result.returncode != 0
    assert not _key_file(repo).exists()


def test_the_flag_refusal_does_not_tell_the_person_to_pass_it_as_key(repo):
    result = _run(repo, *_flags(), "--key", "--oops")
    assert "pass it as --key" not in result.stderr
