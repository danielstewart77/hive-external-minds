"""An edge mind reads its one key from its key file at each request (requirement 21).

The real `mind_key.refresh` against a real folder; the replacement is a temp
file renamed over the old one, as a person (or the move-over doc) places it.
"""
import logging
import os

import pytest

import mind_key

FIRST = "first-key-0123456789abcdef"  # secret-guard: allow - invented fixture
SECOND = "second-key-0123456789abcdef"  # secret-guard: allow - invented fixture
ENV_KEY = "env-key-0123456789abcdef"  # secret-guard: allow - invented fixture


def _place(path, text):
    temporary = path.with_name(".key.tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


@pytest.fixture
def env(tmp_path):
    return {"MIND_KEY_FILE": str(tmp_path / "key")}, tmp_path / "key"


def test_a_replaced_key_file_is_the_key_on_the_next_read_and_every_old_name_follows(env):
    environ, path = env
    _place(path, FIRST + "\n")
    assert mind_key.refresh(environ) == FIRST

    _place(path, SECOND + "\n")

    assert mind_key.refresh(environ) == SECOND
    assert mind_key.resolve("COMMS_BEARER_TOKEN", environ=environ) == SECOND
    for name in mind_key.GATEWAY + mind_key.MEMORY + mind_key.TOOLS:
        assert environ[name] == SECOND, name


def test_a_file_missing_at_start_falls_back_to_the_environment_key_then_takes_the_file(env):
    environ, path = env
    environ["MIND_KEY"] = ENV_KEY

    assert mind_key.refresh(environ) == ENV_KEY
    _place(path, FIRST)
    assert mind_key.refresh(environ) == FIRST


@pytest.mark.parametrize("bad", ["", "  \n", "not a key at all", "short-k", "two\nlines-0123456789"])
def test_after_a_good_key_an_empty_or_garbled_file_keeps_the_last_good_key_and_logs_once(
        env, caplog, bad):
    environ, path = env
    _place(path, FIRST)
    assert mind_key.refresh(environ) == FIRST

    with caplog.at_level(logging.WARNING, logger="mind-server.mind_key"):
        _place(path, bad)
        environ.pop("MIND_KEY", None)
        for _ in range(4):
            assert mind_key.refresh(environ) == FIRST

    assert len(caplog.records) == 1
    assert FIRST not in caplog.text
    assert not bad.strip() or bad.strip() not in caplog.text


def test_a_file_that_goes_missing_after_a_good_key_keeps_it(env):
    environ, path = env
    _place(path, FIRST)
    mind_key.refresh(environ)
    path.unlink()
    environ.pop("MIND_KEY", None)

    assert mind_key.refresh(environ) == FIRST
