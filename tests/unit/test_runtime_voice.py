"""A mind's voice and the engine that speaks it, written into runtime.yaml.

The voice travels the path the model already travels: the file is the truth,
the broker row is the cache the voice server reads. The engine rides beside
it because which server can speak a given selection is a property of the
mind, not of whichever caller happens to be holding a URL.
"""

import pytest

import runtime_config


RUNTIME = """\
name: atlas
mind_id: 5f3c2a1e-8b7d-4c6e-9a0f-1d2e3f4a5b6c
description: "Atlas — test mind."
profile: standard
role: operator
deployment: systemd
harness: claude_cli
provider: anthropic
default_model: sonnet
mind_server_port: 8421
gateway_url: http://192.0.2.10:8421
surfaces:
  - telegram
soul_file: souls/atlas.md
"""


@pytest.fixture()
def mind(tmp_path, monkeypatch):
    mind_dir = tmp_path / "minds" / "atlas"
    mind_dir.mkdir(parents=True)
    (mind_dir / "runtime.yaml").write_text(RUNTIME)
    monkeypatch.setattr(runtime_config, "PROJECT_DIR", tmp_path)
    return mind_dir / "runtime.yaml"


class TestWritingTheVoice:
    def test_creates_both_lines_on_a_mind_that_has_neither(self, mind):
        """Test 1: a mind scaffolded before either field existed gets both."""
        configuration = runtime_config.update_runtime_fields(
            "atlas", {"voice_engine": "kokoro", "voice": "af_heart"}
        )
        assert configuration["voice_engine"] == "kokoro"
        assert configuration["voice"] == "af_heart"
        reloaded = runtime_config.load_runtime("atlas")
        assert reloaded["voice_engine"] == "kokoro"
        assert reloaded["voice"] == "af_heart"
        # Everything the file already said is still there.
        assert reloaded["default_model"] == "sonnet"

    def test_rewrites_lines_the_file_already_has(self, mind):
        mind.write_text(RUNTIME + "voice_engine: kokoro\nvoice: af_heart\n")
        runtime_config.update_runtime_fields(
            "atlas", {"voice_engine": "chatterbox", "voice": "voice_ref.wav"}
        )
        reloaded = runtime_config.load_runtime("atlas")
        assert reloaded["voice_engine"] == "chatterbox"
        assert reloaded["voice"] == "voice_ref.wav"

    def test_an_unknown_engine_is_refused_and_nothing_is_written(self, mind):
        """Test 2: only the two engines that exist may be named."""
        before = mind.read_text()
        with pytest.raises(ValueError) as exc:
            runtime_config.update_runtime_fields("atlas", {"voice_engine": "festival"})
        assert "festival" in str(exc.value)
        assert mind.read_text() == before

    def test_an_underscored_clip_filename_is_accepted(self, mind):
        """Test 3: two of this host's three clips start with an underscore."""
        runtime_config.update_runtime_fields(
            "atlas",
            {"voice_engine": "chatterbox", "voice": "_dramitac_mono_voice_ref.wav"},
        )
        assert (
            runtime_config.load_runtime("atlas")["voice"]
            == "_dramitac_mono_voice_ref.wav"
        )

    def test_a_clip_name_holding_a_separator_is_refused(self, mind):
        before = mind.read_text()
        with pytest.raises(ValueError):
            runtime_config.update_runtime_fields(
                "atlas", {"voice": "../../etc/passwd"}
            )
        assert mind.read_text() == before

    def test_a_good_engine_with_a_bad_voice_writes_neither(self, mind):
        """Test 4: one write, so no mind holds the other engine's selection."""
        before = mind.read_text()
        with pytest.raises(ValueError):
            runtime_config.update_runtime_fields(
                "atlas", {"voice_engine": "kokoro", "voice": "not a voice name"}
            )
        assert mind.read_text() == before
        assert "voice_engine" not in runtime_config.load_runtime("atlas")


class TestRegistration:
    def test_the_payload_carries_the_engine_and_the_voice(self, mind):
        """Test 5: the broker row is a cache of what the file says."""
        runtime_config.update_runtime_fields(
            "atlas",
            {"voice_engine": "chatterbox", "voice": "dramatic_sterio_voice_ref.wav"},
        )
        payload = runtime_config.registration_payload("atlas")
        assert payload["voice_engine"] == "chatterbox"
        assert payload["voice"] == "dramatic_sterio_voice_ref.wav"

    def test_a_mind_naming_neither_publishes_neither(self, mind):
        """An empty value would blank a working voice on the gateway's copy."""
        payload = runtime_config.registration_payload("atlas")
        assert "voice" not in payload
        assert "voice_engine" not in payload


class TestPublicView:
    def test_the_console_can_read_both_back(self, mind):
        runtime_config.update_runtime_fields(
            "atlas", {"voice_engine": "kokoro", "voice": "af_heart"}
        )
        public = runtime_config.public_runtime("atlas")
        assert public["voice_engine"] == "kokoro"
        assert public["voice"] == "af_heart"
