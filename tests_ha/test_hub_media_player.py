"""HA runtime tests for the per-hub TV media player entity.

Run inside the HA container (see .github/workflows/tests.yml):

    docker run --rm -v "$PWD:/repo:ro" -w /repo \\
        --entrypoint python ghcr.io/home-assistant/home-assistant:2026.1.2 \\
        -m unittest discover -s tests_ha -p 'test_hub_media_player.py'
"""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError

from custom_components.melodious import media_player
from custom_components.melodious.catalogue import POWER_OFF, Catalogue
from custom_components.melodious.const import CONF_MIRROR_DEVICES
from custom_components.melodious.entity import device_info_value
from custom_components.melodious.hub import HubError
from custom_components.melodious.media_player import HubMediaPlayer

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "tests/fixtures/hub_activity_config.json").read_text())
CATALOGUE = Catalogue.from_config(CONFIG)
WATCH_TV = CATALOGUE.activity("Watch TV")
MUSIC = CATALOGUE.activity("Music")
LG = "74521691"
HOST = "hub.example"


def make_entry(**overrides):
    values = {
        "entry_id": "entry1",
        "unique_id": HOST,
        "title": "Melodious hub",
        "data": {"host": HOST, "port": 8080},
        "options": {},
        "async_on_unload": lambda callback: None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_coordinator(activity_id=None, catalogue=CATALOGUE, client=None, has_data=True):
    return SimpleNamespace(
        data=(catalogue, activity_id) if has_data else None,
        catalogue=catalogue,
        activity_id=activity_id,
        client=client or SimpleNamespace(run_activity=AsyncMock(return_value={})),
        last_update_success=True,
        async_request_refresh=AsyncMock(),
        async_add_listener=lambda callback, context=None: (lambda: None),
    )


def make_player(activity_id=None, catalogue=CATALOGUE, client=None, has_data=True):
    coordinator = make_coordinator(activity_id, catalogue, client, has_data)
    entity = HubMediaPlayer(coordinator, make_entry())
    entity.async_write_ha_state = Mock()
    entity.async_on_remove = lambda callback: None
    entity.hass = SimpleNamespace()
    return entity, coordinator


class HubMediaPlayerSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_adds_one_hub_tv_player_with_expected_metadata(self):
        entry = make_entry(options={CONF_MIRROR_DEVICES: [
            {"device_id": LG, "disabled_commands": []},
        ]})
        entry.runtime_data = SimpleNamespace(coordinator=make_coordinator(WATCH_TV.id))
        added = []
        await media_player.async_setup_entry(None, entry, added.extend)
        hubs = [entity for entity in added if isinstance(entity, HubMediaPlayer)]
        self.assertEqual(len(hubs), 1)
        hub = hubs[0]
        self.assertEqual(hub.device_class, MediaPlayerDeviceClass.TV)
        self.assertTrue(hub.assumed_state)
        self.assertTrue(hub.has_entity_name)
        self.assertIsNone(hub.name)
        self.assertEqual(hub.unique_id, f"{HOST}_media_player")
        self.assertEqual(device_info_value(hub.device_info, "name"), "Melodious hub")
        self.assertEqual(
            hub.supported_features,
            MediaPlayerEntityFeature.TURN_ON
            | MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.SELECT_SOURCE,
        )
        self.assertIsNone(hub.volume_level)
        self.assertIsNone(hub.is_volume_muted)

    async def test_setup_adds_hub_player_even_when_hub_is_unreachable(self):
        entry = make_entry()
        entry.runtime_data = SimpleNamespace(
            coordinator=make_coordinator(None, has_data=False)
        )
        added = []
        await media_player.async_setup_entry(None, entry, added.extend)
        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], HubMediaPlayer)
        self.assertFalse(added[0].available)


class HubMediaPlayerStateTests(unittest.IsolatedAsyncioTestCase):
    def test_source_list_excludes_poweroff(self):
        player, _ = make_player(WATCH_TV.id)
        self.assertEqual(player.source_list, ["Watch TV", "Music", "Nintendo Switch"])
        self.assertNotIn(POWER_OFF, player.source_list)

    def test_off_states_report_off_and_no_source(self):
        for activity_id in (None, "", "-1", "999999"):
            with self.subTest(activity_id=activity_id):
                player, _ = make_player(activity_id)
                self.assertEqual(player.state, MediaPlayerState.OFF)
                self.assertIsNone(player.source)

    def test_state_and_source_follow_poll_changes_made_outside_ha(self):
        player, coordinator = make_player("-1")
        self.assertEqual(player.state, MediaPlayerState.OFF)
        self.assertIsNone(player.source)

        coordinator.data = (CATALOGUE, WATCH_TV.id)
        coordinator.activity_id = WATCH_TV.id
        player._handle_coordinator_update()
        self.assertEqual(player.state, MediaPlayerState.ON)
        self.assertEqual(player.source, "Watch TV")
        self.assertEqual(player.extra_state_attributes["last_activity"], "Watch TV")
        player.async_write_ha_state.assert_called()

        coordinator.data = (CATALOGUE, MUSIC.id)
        coordinator.activity_id = MUSIC.id
        player._handle_coordinator_update()
        self.assertEqual(player.state, MediaPlayerState.ON)
        self.assertEqual(player.source, "Music")
        self.assertEqual(player.extra_state_attributes["last_activity"], "Music")

        coordinator.data = (CATALOGUE, "-1")
        coordinator.activity_id = "-1"
        player._handle_coordinator_update()
        self.assertEqual(player.state, MediaPlayerState.OFF)
        self.assertIsNone(player.source)
        self.assertEqual(player.extra_state_attributes["last_activity"], "Music")


class HubMediaPlayerCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_on_starts_last_activity_seen_in_session(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, coordinator = make_player(MUSIC.id, client=client)
        player._handle_coordinator_update()
        coordinator.data = (CATALOGUE, "-1")
        coordinator.activity_id = "-1"
        player._handle_coordinator_update()

        await player.async_turn_on()
        client.run_activity.assert_awaited_once_with(MUSIC.id)
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_turn_on_restores_last_activity_after_restart(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, coordinator = make_player("-1", client=client)
        restored = State(
            "media_player.melodious_hub",
            MediaPlayerState.OFF,
            {"last_activity": MUSIC.name},
        )
        player.async_get_last_state = AsyncMock(return_value=restored)
        await player.async_added_to_hass()
        self.assertEqual(player.extra_state_attributes["last_activity"], MUSIC.name)

        await player.async_turn_on()
        client.run_activity.assert_awaited_once_with(MUSIC.id)
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_restored_last_activity_survives_unreachable_startup(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, coordinator = make_player(None, client=client, has_data=False)
        restored = State(
            "media_player.melodious_hub",
            MediaPlayerState.OFF,
            {"last_activity": MUSIC.name},
        )
        player.async_get_last_state = AsyncMock(return_value=restored)
        await player.async_added_to_hass()
        self.assertEqual(player.extra_state_attributes["last_activity"], MUSIC.name)

        coordinator.data = (CATALOGUE, "-1")
        coordinator.activity_id = "-1"
        player._handle_coordinator_update()
        await player.async_turn_on()
        client.run_activity.assert_awaited_once_with(MUSIC.id)

    async def test_added_to_hass_updates_last_activity_when_hub_is_running(self):
        player, _ = make_player(WATCH_TV.id)
        restored = State(
            "media_player.melodious_hub",
            MediaPlayerState.OFF,
            {"last_activity": MUSIC.name},
        )
        player.async_get_last_state = AsyncMock(return_value=restored)
        await player.async_added_to_hass()
        self.assertEqual(player.extra_state_attributes["last_activity"], WATCH_TV.name)

    async def test_turn_on_without_history_or_with_stale_history_picks_first(self):
        for restored_name in (None, "Removed Activity"):
            with self.subTest(restored_name=restored_name):
                client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
                player, coordinator = make_player("-1", client=client)
                player._last_activity = restored_name
                await player.async_turn_on()
                client.run_activity.assert_awaited_once_with(WATCH_TV.id)
                coordinator.async_request_refresh.assert_awaited_once()

    async def test_turn_on_is_noop_when_an_activity_is_already_running(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, coordinator = make_player(WATCH_TV.id, client=client)
        player._last_activity = MUSIC.name
        await player.async_turn_on()
        client.run_activity.assert_not_awaited()
        coordinator.async_request_refresh.assert_not_awaited()

    async def test_turn_on_without_any_activities_raises(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, _ = make_player("-1", catalogue=Catalogue((), ()), client=client)
        with self.assertRaises(HomeAssistantError):
            await player.async_turn_on()
        client.run_activity.assert_not_awaited()

    async def test_turn_off_stops_the_running_activity(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, coordinator = make_player(WATCH_TV.id, client=client)
        await player.async_turn_off()
        client.run_activity.assert_awaited_once_with("-1")
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_select_source_starts_the_named_activity(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, coordinator = make_player("-1", client=client)
        await player.async_select_source(MUSIC.name)
        client.run_activity.assert_awaited_once_with(MUSIC.id)
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_select_source_refuses_unknown_and_poweroff(self):
        client = SimpleNamespace(run_activity=AsyncMock(return_value={}))
        player, _ = make_player(WATCH_TV.id, client=client)
        for bad in (POWER_OFF, "Nope"):
            with self.subTest(source=bad):
                with self.assertRaises(HomeAssistantError):
                    await player.async_select_source(bad)
        client.run_activity.assert_not_awaited()

    async def test_hub_error_raises_home_assistant_error(self):
        client = SimpleNamespace(run_activity=AsyncMock(side_effect=HubError("down")))
        player, coordinator = make_player("-1", client=client)
        for call in (
            player.async_turn_on,
            player.async_turn_off,
            lambda: player.async_select_source(MUSIC.name),
        ):
            with self.assertRaises(HomeAssistantError):
                await call()
        coordinator.async_request_refresh.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
