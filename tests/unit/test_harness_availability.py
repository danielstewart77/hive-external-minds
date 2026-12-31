"""A harness is offered only with its CLI, the mind's hooks and a login.

Each check reads the machine at call time, so the tests build the machine:
a PATH holding (or not holding) each CLI, a config home registering (or not)
each hook, and a credential file or key.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

import harnesses

HOOK_STEMS = ("auto_remember", "rotation_check", "surface_inject", "rotation_fire")


def _executable(directory: Path, name: str) -> None:
    path = directory / name
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _scripts(directory: Path, stems) -> dict[str, str]:
    directory.mkdir(parents=True, exist_ok=True)
    commands = {}
    for stem in stems:
        script = directory / f"{stem}.sh"
        script.write_text("#!/bin/bash\n")
        commands[stem] = f"bash {script}"
    return commands


def _claude_settings(home: Path, commands: dict[str, str]) -> None:
    hooks: dict[str, list] = {}
    for event, stems in harnesses.REQUIRED_HOOKS.items():
        hooks[event] = [{"hooks": [
            {"type": "command", "command": commands[s]} for s in stems if s in commands
        ]}]
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(json.dumps({"hooks": hooks}))


def _codex_config(home: Path, commands: dict[str, str]) -> None:
    lines = ["[features]", "hooks = true", ""]
    for event, stems in harnesses.REQUIRED_HOOKS.items():
        present = [s for s in stems if s in commands]
        if not present:
            continue
        lines += [f"[[hooks.{event}]]", ""]
        for stem in present:
            lines += [f"[[hooks.{event}.hooks]]", 'type = "command"',
                      f'command = "{commands[stem]}"', ""]
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text("\n".join(lines))


@pytest.fixture()
def machine(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh"))
    for name in ("DSH_BIN", "DSH_HOOKS_CONFIG", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
                 "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL",
                 "OLLAMA_BASE_URL", "DSH_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    # No runtime.yaml under this name, so no provider block: the credential
    # checks see this environment and nothing the host's config.yaml carries.
    monkeypatch.setenv("MIND_NAME", "no-such-mind")
    return tmp_path


def test_a_harness_with_its_cli_hooks_and_login_is_offered(machine):
    _executable(machine / "bin", "claude")
    _claude_settings(machine / "claude", _scripts(machine / "claude-hooks", HOOK_STEMS))
    (machine / "claude" / ".credentials.json").write_text("{}")

    row = harnesses.availability("claude")

    assert row == {"name": "claude", "available": True, "reason": ""}


def test_a_harness_missing_its_cli_is_reported_with_the_reason(machine):
    _claude_settings(machine / "claude", _scripts(machine / "claude-hooks", HOOK_STEMS))
    (machine / "claude" / ".credentials.json").write_text("{}")

    row = harnesses.availability("claude")

    assert row["available"] is False
    assert "claude" in row["reason"] and "not installed" in row["reason"]


def test_a_harness_missing_a_required_hook_names_the_hook(machine, monkeypatch):
    _executable(machine / "bin", "codex")
    (machine / "codex").mkdir()
    (machine / "codex" / "auth.json").write_text("{}")
    without_fire = _scripts(machine / "codex-hooks", HOOK_STEMS[:3])
    _codex_config(machine / "codex", without_fire)

    refused = harnesses.availability("codex")
    _codex_config(machine / "codex", _scripts(machine / "codex-hooks", HOOK_STEMS))
    offered = harnesses.availability("codex")

    assert refused["available"] is False
    assert refused["reason"] == "missing hooks: rotation_fire"
    assert offered["available"] is True


def test_a_hook_registered_against_a_missing_script_does_not_count(machine):
    _executable(machine / "bin", "claude")
    (machine / "claude").mkdir()
    (machine / "claude" / ".credentials.json").write_text("{}")
    commands = _scripts(machine / "claude-hooks", HOOK_STEMS)
    (machine / "claude-hooks" / "auto_remember.sh").unlink()
    _claude_settings(machine / "claude", commands)

    row = harnesses.availability("claude")

    assert row["reason"] == "missing hooks: auto_remember"


def test_a_harness_with_no_login_is_reported_with_the_reason(machine, monkeypatch):
    dsh = machine / "dsh-bin.js"
    dsh.write_text("")
    monkeypatch.setenv("DSH_BIN", str(dsh))
    hooks_file = machine / "dsh-hooks.json"
    commands = _scripts(machine / "dsh-hooks", HOOK_STEMS)
    _claude_settings(machine / "dsh-hookdir", commands)
    hooks_file.write_text((machine / "dsh-hookdir" / "settings.json").read_text())
    monkeypatch.setenv("DSH_HOOKS_CONFIG", str(hooks_file))

    refused = harnesses.availability("dsh")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://proxy.test:8899/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "hmp-test")
    offered = harnesses.availability("dsh")

    assert refused["available"] is False
    assert "proxy" in refused["reason"]
    assert offered["available"] is True


def test_the_report_lists_every_harness_and_the_default_by_bare_name(machine):
    _executable(machine / "bin", "claude")
    _claude_settings(machine / "claude", _scripts(machine / "claude-hooks", HOOK_STEMS))
    (machine / "claude" / ".credentials.json").write_text("{}")

    report = harnesses.report("claude_cli")

    assert report["default"] == "claude"
    by_name = {row["name"]: row for row in report["harnesses"]}
    assert set(by_name) == {"claude", "codex", "dsh"}
    assert by_name["claude"]["available"] is True
    assert by_name["codex"]["available"] is False and by_name["codex"]["reason"]
    assert by_name["dsh"]["available"] is False and by_name["dsh"]["reason"]


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_harness_with_no_credential_is_not_logged_in(machine, harness):
    assert harnesses.login_works(harness) is not None


def test_dsh_needs_both_a_proxy_key_and_a_proxy_url(machine, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "hmp-test")
    key_only = harnesses.login_works("dsh")
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("DSH_PROXY_BASE_URL", "http://proxy.test:8899")
    url_only = harnesses.login_works("dsh")
    monkeypatch.setenv("DSH_API_KEY", "hmp-test")
    both = harnesses.login_works("dsh")

    assert key_only is not None and url_only is not None
    assert both is None


def test_dsh_hooks_are_found_where_the_adapter_keeps_dsh_home(machine, monkeypatch):
    import runtime_config

    monkeypatch.delenv("DSH_HOME", raising=False)
    monkeypatch.setenv("MIND_NAME", "atlas")
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", machine)
    (machine / "minds" / "atlas").mkdir(parents=True)
    (machine / "minds" / "atlas" / "runtime.yaml").write_text("name: atlas\n")
    home = machine / "minds" / "atlas" / ".dsh"
    _claude_settings(home, _scripts(machine / "dsh-hooks", HOOK_STEMS))
    (home / "settings.json").rename(home / "hooks.json")

    assert harnesses.hooks_present("dsh") is None


def test_codex_with_no_declared_home_is_not_offered(machine, monkeypatch):
    _executable(machine / "bin", "codex")
    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.setenv("OPENAI_API_KEY", "hmp-test")

    row = harnesses.availability("codex")

    assert row == {"name": "codex", "available": False,
                   "reason": "no codex home declared for this mind"}


def test_a_mind_s_own_codex_directory_counts_as_its_home(machine, monkeypatch):
    import runtime_config

    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.setenv("MIND_NAME", "atlas")
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", machine)
    absent = harnesses.home_declared("codex")
    (machine / "minds" / "atlas" / ".codex").mkdir(parents=True)

    assert absent == "no codex home declared for this mind"
    assert harnesses.home_declared("codex") is None


def test_dsh_with_no_declared_home_is_not_offered(machine, monkeypatch):
    import runtime_config

    monkeypatch.delenv("DSH_HOME")
    monkeypatch.setenv("MIND_NAME", "atlas")
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", machine)

    assert harnesses.home_declared("dsh") == "no dsh home declared for this mind"
    assert not (machine / "minds" / "atlas" / ".dsh").exists()  # never created to pass


def test_dsh_s_cli_is_found_where_runtime_yaml_names_the_launcher(machine, monkeypatch):
    """The adapter runs runtime.yaml's ``dsh_bin``; the listing looks there too.

    A mind spawned from its install directory cannot name its launcher in its
    ``.env`` — dsh refuses to start from a directory whose ``.env`` sets any
    ``DSH_`` variable — so runtime.yaml is where it says which tree it runs.
    """
    import runtime_config

    monkeypatch.setenv("MIND_NAME", "atlas")
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", machine)
    launcher = machine / "dsh-tree" / "apps" / "cli" / "lib" / "bin.js"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/usr/bin/env node\n")
    (machine / "minds" / "atlas").mkdir(parents=True)
    (machine / "minds" / "atlas" / "runtime.yaml").write_text(
        f"name: atlas\ndsh_bin: {launcher}\n")

    assert harnesses.cli_present("dsh") is None
