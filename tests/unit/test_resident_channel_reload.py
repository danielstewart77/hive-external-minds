"""Resident channels are read off config.yaml per message, not at boot.

Adding one must not cost a `skippy.service` restart, because a restart kills
the conversation in flight — usually the one that asked for the channel.
"""

import importlib
import os

import pytest
import yaml


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """The real config module, pointed at a config.yaml this test owns."""
    import config as config_module

    module = importlib.reload(config_module)
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(module, "CONFIG_FILE", path)
    monkeypatch.setattr(module, "_task_channels_cache", None, raising=False)
    return module, path


def _write(path, channels):
    path.write_text(yaml.safe_dump({"discord_task_channels": channels}), encoding="utf-8")


def test_the_resolver_reports_what_the_file_says(cfg):
    module, path = cfg
    _write(path, [111, 222])
    assert module.discord_task_channels_live() == [111, 222]


def test_a_channel_added_to_the_file_is_resident_on_the_next_call(cfg):
    module, path = cfg
    _write(path, [111])
    assert module.discord_task_channels_live() == [111]
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]


def test_a_channel_removed_from_the_file_stops_being_resident(cfg):
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    _write(path, [111])
    assert module.discord_task_channels_live() == [111]


def test_a_malformed_file_keeps_the_last_list_that_parsed(cfg):
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("discord_task_channels: [111,\n  - broken: {{\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_vanished_file_keeps_the_last_list_that_parsed(cfg):
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.unlink()
    assert module.discord_task_channels_live() == [111, 333]


def test_ids_are_coerced_to_int_whatever_the_yaml_quoting(cfg):
    """A console or a human may quote an id; the surface compares ints."""
    module, path = cfg
    path.write_text('discord_task_channels: ["111", "222"]\n', encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 222]


def test_a_same_width_edit_is_noticed(cfg):
    """Swapping one id for another of equal length moves mtime, not size."""
    module, path = cfg
    _write(path, [111])
    assert module.discord_task_channels_live() == [111]
    before = path.stat()
    _write(path, [999])
    assert path.stat().st_size == before.st_size, "fixture must hold size equal"
    os.utime(path, (before.st_atime, before.st_mtime + 10))
    assert module.discord_task_channels_live() == [999]


def test_a_cold_start_on_an_unreadable_file_has_no_resident_channels(cfg):
    """Refuse rather than reach for the list this process loaded at boot.

    A channel leaves that list because someone decided the mind should stop
    speaking there unprompted, so the boot-time copy is the one answer that
    can put it back.
    """
    module, path = cfg
    module.config.discord_task_channels = [777]
    assert not path.exists()
    assert module.discord_task_channels_live() == []


def test_a_zero_byte_file_keeps_the_last_list_that_parsed(cfg):
    """An empty document parses cleanly as None — a mid-write window."""
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_file_truncated_above_the_key_keeps_the_last_list(cfg):
    """A mapping without the key is not a declaration of no channels."""
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("server_port: 8420\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_sequence_at_the_top_level_keeps_the_last_list(cfg):
    """A list has no .get, and that must not escape as an exception."""
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("- 111\n- 333\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_scalar_where_a_list_belongs_keeps_the_last_list(cfg):
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("discord_task_channels: 111\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_an_id_that_is_not_a_number_keeps_the_last_list(cfg):
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("discord_task_channels: [abc]\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_an_explicit_empty_list_means_no_resident_channels(cfg):
    """The one empty case that is a declaration rather than a broken read."""
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    _write(path, [])
    assert module.discord_task_channels_live() == []


def test_a_bare_string_is_not_read_as_a_list_of_digits(cfg):
    """Iterating "111" yields its digits, which would coerce to [1, 1, 1]."""
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text('discord_task_channels: "111"\n', encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_float_is_not_accepted_as_a_channel_id(cfg):
    """int() turns 1.556059692373901e+18 into a plausible, wrong snowflake."""
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("discord_task_channels: [1.556059692373901e+18]\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_boolean_is_not_accepted_as_a_channel_id(cfg):
    module, path = cfg
    _write(path, [111, 333])
    assert module.discord_task_channels_live() == [111, 333]
    path.write_text("discord_task_channels: [true]\n", encoding="utf-8")
    assert module.discord_task_channels_live() == [111, 333]


def test_a_refreshed_list_is_logged_with_the_channels_it_now_holds(cfg, caplog):
    """None of these failures is visible from outside; the log is the only tell."""
    module, path = cfg
    _write(path, [111, 333])
    with caplog.at_level("INFO"):
        module.discord_task_channels_live()
    refreshed = [
        r for r in caplog.records
        if getattr(r, "hive_event", "") == "surface.resident_channels.refreshed"
    ]
    assert refreshed, "a refresh must say which channels it now holds"
    assert refreshed[-1].hive_fields["channels"] == [111, 333]


def test_an_unusable_file_is_logged_with_the_reason(cfg, caplog):
    module, path = cfg
    _write(path, [111, 333])
    module.discord_task_channels_live()
    path.write_text("server_port: 8420\n", encoding="utf-8")
    with caplog.at_level("WARNING"):
        module.discord_task_channels_live()
    unusable = [
        r for r in caplog.records
        if getattr(r, "hive_event", "") == "surface.resident_channels.unusable"
    ]
    assert unusable, "a refused read must say so"
    assert "discord_task_channels" in unusable[-1].hive_fields["reason"]
    assert unusable[-1].hive_fields["holding"] == [111, 333]
