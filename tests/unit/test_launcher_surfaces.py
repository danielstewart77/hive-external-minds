"""configured_surfaces() reads the runtime.yaml surfaces list."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def launcher(monkeypatch):
    monkeypatch.setenv("MIND_ID", "test-mind-id")
    monkeypatch.setenv("MIND_NAME", "example")
    # mind_server import is heavy; the launcher only needs its app attr.
    monkeypatch.setitem(sys.modules, "mind_server", MagicMock(app=MagicMock()))
    sys.modules.pop("launch_mind_server_and_bots", None)
    sys.path.insert(0, str(REPO_ROOT))
    import launch_mind_server_and_bots as mod
    yield mod
    sys.modules.pop("launch_mind_server_and_bots", None)


def _write_runtime(tmp_path, monkeypatch, launcher, content):
    mind_dir = tmp_path / "minds" / "testmind"
    mind_dir.mkdir(parents=True)
    (mind_dir / "runtime.yaml").write_text(content)
    monkeypatch.setenv("MIND_NAME", "testmind")
    monkeypatch.setattr(launcher, "PROJECT_DIR", tmp_path)


def test_reads_surfaces_from_runtime_yaml(launcher, tmp_path, monkeypatch):
    _write_runtime(tmp_path, monkeypatch, launcher,
                   "name: testmind\nsurfaces:\n  - telegram\n  - discord\n")
    assert launcher.configured_surfaces() == ["telegram", "discord"]


def test_empty_surfaces_means_no_bots(launcher, tmp_path, monkeypatch):
    _write_runtime(tmp_path, monkeypatch, launcher,
                   "name: testmind\nsurfaces: []\n")
    assert launcher.configured_surfaces() == []


def test_unknown_surfaces_are_dropped(launcher, tmp_path, monkeypatch):
    _write_runtime(tmp_path, monkeypatch, launcher,
                   "name: testmind\nsurfaces:\n  - telegram\n  - carrier-pigeon\n")
    assert launcher.configured_surfaces() == ["telegram"]


def test_missing_runtime_yaml_falls_back_to_telegram(launcher, monkeypatch):
    monkeypatch.setenv("MIND_NAME", "no-such-mind")
    assert launcher.configured_surfaces() == ["telegram"]


def test_runtime_without_surfaces_key_falls_back_to_telegram(launcher, tmp_path, monkeypatch):
    _write_runtime(tmp_path, monkeypatch, launcher, "name: testmind\n")
    assert launcher.configured_surfaces() == ["telegram"]


class TestWhatTheHostHandsTheSurfaces:
    """The core's defaults authorize nobody, so this call is the whole bot.

    A field the launcher forgets is not a missing feature — it is a surface
    running with the core's safe default, which for the allow-lists means a
    mind that refuses every message and logs nothing unusual.
    """

    @pytest.fixture()
    def configured(self, launcher, tmp_path, monkeypatch):
        from hive_surfaces.config import SurfaceConfig, config, configure

        before = config._installed()
        monkeypatch.setattr(launcher, "PROJECT_DIR", tmp_path)
        mind_config = MagicMock()
        mind_config.default_model = "claude-opus-5"
        mind_config.telegram_allowed_users = [11]
        mind_config.telegram_owner_chat_id = 22
        mind_config.discord_allowed_users = [33]
        mind_config.discord_allowed_channels = [44]
        mind_config.discord_task_channels = [55]
        fake_config_module = MagicMock(
            config=mind_config,
            SurfaceConfig=SurfaceConfig,
            discord_task_channels_live=lambda: [55],
        )
        monkeypatch.setitem(sys.modules, "config", fake_config_module)
        launcher._configure_surfaces()
        yield config._installed()
        configure(before)

    def test_the_allow_lists_come_from_this_mind_s_config(self, configured) -> None:
        assert configured.telegram_allowed_users == [11]
        assert configured.telegram_owner_chat_id == 22
        assert configured.discord_allowed_users == [33]
        assert configured.discord_allowed_channels == [44]
        # Resident channels are the one field handed over as a resolver
        # rather than a value: the core calls it per message, so a channel
        # added to config.yaml works without restarting the service.
        assert callable(configured.discord_task_channels)
        assert configured.discord_task_channels() == [55]

    def test_the_model_named_in_status_comes_from_this_mind_s_config(
        self, configured
    ) -> None:
        assert configured.default_model == "claude-opus-5"

    def test_both_directories_land_under_this_checkout(
        self, configured, tmp_path
    ) -> None:
        """Not under the installed package, which is inside site-packages —
        unwritable in some deployments and wiped by the next reinstall, which
        would forget every single-use picker claim it held."""
        assert Path(configured.photo_dir) == tmp_path / "data" / "telegram_photos"
        assert Path(configured.state_dir) == tmp_path / "data"

    @pytest.mark.asyncio
    async def test_the_model_list_is_relayed_from_this_host_s_proxy(
        self, configured, monkeypatch
    ) -> None:
        """`/models` answers nothing at all on a mind that hands over no
        resolver, and the module that can answer belongs to the host."""
        from unittest.mock import AsyncMock

        monkeypatch.setenv("MIND_NAME", "testmind")
        rows = [{"name": "claude-opus-5", "provider": "azure"}]
        fake = MagicMock(build_catalog=AsyncMock(return_value=rows))
        monkeypatch.setitem(sys.modules, "models_api", fake)

        assert await configured.models_catalog() == rows
        fake.build_catalog.assert_awaited_once_with("testmind")


class TestWhoTheBotsAnswer:
    """The host points the surfaces at the gateway row that says who they
    answer, and carries this install's existing allow-list entry across so no
    bot goes dark on the deploy that stops reading `config.yaml`."""

    def test_a_resolver_is_installed_per_surface(self, launcher, monkeypatch):
        from hive_surfaces import surface_claim

        monkeypatch.setenv("COMMS_URL", "http://127.0.0.1:8426")
        monkeypatch.setenv("COMMS_BEARER_TOKEN", "service")
        monkeypatch.setenv("MIND_ID", "mind-uuid")
        surface_claim.forget_all()

        launcher._install_claim_resolvers()

        telegram = surface_claim.installed("telegram")
        discord = surface_claim.installed("discord")
        assert telegram is not None and discord is not None
        assert telegram is not discord
        surface_claim.forget_all()

    def test_a_mind_with_no_gateway_installs_none(self, launcher, monkeypatch):
        from hive_surfaces import surface_claim

        monkeypatch.delenv("COMMS_URL", raising=False)
        monkeypatch.setenv("MIND_ID", "mind-uuid")
        surface_claim.forget_all()

        launcher._install_claim_resolvers()

        assert surface_claim.installed("telegram") is None

    @staticmethod
    def _recording_resolver(adopted):
        from hive_surfaces import surface_claim

        class _Resolver:
            supported = True

            async def adopt(self, sender_ref):
                adopted.append(sender_ref)
                return surface_claim.ClaimAnswer(True, "adopted", str(sender_ref))

        return _Resolver()

    @staticmethod
    def _deciding_resolver(adopted, reason, claimed):
        from hive_surfaces import surface_claim

        class _Resolver:
            supported = True

            async def adopt(self, sender_ref):
                adopted.append(sender_ref)
                return surface_claim.ClaimAnswer(claimed, reason, str(sender_ref))

        return _Resolver()

    def _run_adoption(
        self, launcher, monkeypatch, telegram, discord, adopted, resolver=None
    ):
        import asyncio

        from hive_surfaces import surface_claim

        from config import config as mind_config

        surface_claim.forget_all()
        surface_claim.install(
            resolver or self._recording_resolver(adopted), "telegram"
        )
        monkeypatch.setattr(mind_config, "telegram_allowed_users", telegram)
        monkeypatch.setattr(mind_config, "discord_allowed_users", discord)
        try:
            return asyncio.run(
                launcher._adopt_existing_allow_lists(attempts=3, sleep=_instant)
            )
        finally:
            surface_claim.forget_all()

    def test_one_allowed_user_is_carried_across_as_the_claim(
        self, launcher, monkeypatch
    ):
        adopted: list = []
        self._run_adoption(launcher, monkeypatch, [8776938611], [], adopted)
        assert adopted == [8776938611]

    def test_a_list_naming_several_people_is_not_guessed_at(
        self, launcher, monkeypatch
    ):
        """A list of several is not a bot that answers one, and picking one of
        them is how somebody else's bot changes hands in silence."""
        adopted: list = []
        self._run_adoption(launcher, monkeypatch, [111, 222], [], adopted)
        assert adopted == []

    def test_an_empty_list_adopts_nothing(self, launcher, monkeypatch):
        adopted: list = []
        self._run_adoption(launcher, monkeypatch, [], [], adopted)
        assert adopted == []

    def test_a_bot_already_decided_is_not_asked_again(
        self, launcher, monkeypatch
    ):
        """`already_decided` is the gateway's answer on every boot after the
        first, and it comes back with `claimed` true when the standing claim
        is already ours. Treating it as a failure held the surfaces for the
        whole retry window on every single restart."""
        adopted: list = []
        self._run_adoption(
            launcher, monkeypatch, [8776938611], [], adopted,
            resolver=self._deciding_resolver(adopted, "already_decided", True),
        )

        assert adopted == [8776938611]

    def test_a_gateway_that_never_answered_is_asked_again(
        self, launcher, monkeypatch
    ):
        """This mind starts before the gateway on every host reboot, and one
        ask there leaves it refusing its own operator for the life of the
        process."""
        adopted: list = []
        self._run_adoption(
            launcher, monkeypatch, [8776938611], [], adopted,
            resolver=self._deciding_resolver(adopted, "unreachable", False),
        )

        assert adopted == [8776938611] * 3


async def _instant(_seconds: float) -> None:
    """The retry delay, driven rather than waited on."""
    return None
