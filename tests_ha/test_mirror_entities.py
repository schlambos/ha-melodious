"""HA 2026.1.2 runtime tests for Phase 2's power, input and activity entities."""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from homeassistant.components.media_player import (
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.exceptions import HomeAssistantError

from custom_components.melodious import button, media_player, select, sensor, switch
from custom_components.melodious.button import HubActivityButton
from custom_components.melodious.catalogue import Catalogue
from custom_components.melodious.const import CONF_MIRROR_DEVICES
from custom_components.melodious.coordinator import MelodiousCoordinator
from custom_components.melodious.entity import device_info_value
from custom_components.melodious.hub import HubError
from custom_components.melodious.media_player import MirrorMediaPlayer
from custom_components.melodious.select import HubActivitySelect, MirrorInputSelect
from custom_components.melodious.sensor import HubActivitySensor, MirrorActivitySensor
from custom_components.melodious.switch import MirrorPowerSwitch

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "tests/fixtures/hub_activity_config.json").read_text())
GOOGLE = "66690268"
LG = "74521691"
NAKAMICHI = "81897247"
HIFI = "91684058"
TOPING = "91684059"
WATCH_TV = "1878029666"
MUSIC = "1878029883"
HOST = "hub.example"
ALL_DEVICES = [GOOGLE, LG, NAKAMICHI, HIFI, TOPING]


def entry(**overrides):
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


def coordinator(catalogue, activity_id=None, client=None):
    return SimpleNamespace(
        data=(catalogue, activity_id),
        catalogue=catalogue,
        activity_id=activity_id,
        client=client or SimpleNamespace(),
        last_update_success=True,
        async_request_refresh=AsyncMock(),
    )


def mirror_options(*device_ids):
    return {
        CONF_MIRROR_DEVICES: [
            {"device_id": device_id, "disabled_commands": []}
            for device_id in device_ids
        ]
    }


class MirrorSwitchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)

    async def test_setup_creates_a_switch_only_for_devices_with_power(self):
        data = entry(options=mirror_options(*ALL_DEVICES))
        data.runtime_data = SimpleNamespace(coordinator=coordinator(self.cat))
        added = []
        await switch.async_setup_entry(None, data, added.extend)
        self.assertEqual(
            sorted(device_info_value(entity.device_info, "name") for entity in added),
            ["Google TV", "HiFi", "LG TV", "Nakamichi Amp"],
        )
        self.assertNotIn("Toping E30", [device_info_value(e.device_info, "name") for e in added])

    async def test_state_follows_activity_membership(self):
        data = entry()
        watch = MirrorPowerSwitch(
            coordinator(self.cat, WATCH_TV), data, self.cat.device_by_id(NAKAMICHI)
        )
        hifi = MirrorPowerSwitch(
            coordinator(self.cat, WATCH_TV), data, self.cat.device_by_id(HIFI)
        )
        idle = MirrorPowerSwitch(
            coordinator(self.cat, "-1"), data, self.cat.device_by_id(NAKAMICHI)
        )
        self.assertTrue(watch.is_on)
        self.assertFalse(hifi.is_on)
        self.assertFalse(idle.is_on)
        self.assertTrue(watch.assumed_state)

    async def test_discrete_switch_sends_power_on_and_power_off(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        data = entry()
        hifi = MirrorPowerSwitch(
            coordinator(self.cat, None, client), data, self.cat.device_by_id(HIFI)
        )
        await hifi.async_turn_on()
        client.send_command.assert_awaited_once_with(HIFI, "PowerOn")
        client.send_command.reset_mock()
        await hifi.async_turn_off()
        client.send_command.assert_awaited_once_with(HIFI, "PowerOff")

    async def test_toggle_switch_sends_powertoggle_both_ways(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        data = entry()
        amp = MirrorPowerSwitch(
            coordinator(self.cat, None, client), data, self.cat.device_by_id(NAKAMICHI)
        )
        await amp.async_turn_on()
        client.send_command.assert_awaited_once_with(NAKAMICHI, "PowerToggle")
        client.send_command.reset_mock()
        await amp.async_turn_off()
        client.send_command.assert_awaited_once_with(NAKAMICHI, "PowerToggle")

    async def test_google_tv_uses_home_and_sleep(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        data = entry()
        google = MirrorPowerSwitch(
            coordinator(self.cat, None, client), data, self.cat.device_by_id(GOOGLE)
        )
        await google.async_turn_on()
        client.send_command.assert_awaited_once_with(GOOGLE, "Home")
        client.send_command.reset_mock()
        await google.async_turn_off()
        client.send_command.assert_awaited_once_with(GOOGLE, "Sleep")

    async def test_an_engine_refusal_is_an_error(self):
        client = SimpleNamespace(
            send_command=AsyncMock(
                return_value={"reply": json.dumps({"code": 565, "msg": "no"})}
            )
        )
        data = entry()
        hifi = MirrorPowerSwitch(
            coordinator(self.cat, None, client), data, self.cat.device_by_id(HIFI)
        )
        with self.assertRaises(HomeAssistantError):
            await hifi.async_turn_on()


class MirrorInputSelectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)

    async def test_setup_creates_input_selects_and_the_hub_activity_select(self):
        data = entry(options=mirror_options(*ALL_DEVICES))
        data.runtime_data = SimpleNamespace(coordinator=coordinator(self.cat))
        added = []
        await select.async_setup_entry(None, data, added.extend)
        inputs = [entity for entity in added if isinstance(entity, MirrorInputSelect)]
        hubs = [entity for entity in added if isinstance(entity, HubActivitySelect)]
        self.assertEqual(
            sorted(device_info_value(entity.device_info, "name") for entity in inputs),
            ["Google TV", "HiFi", "LG TV", "Nakamichi Amp"],
        )
        self.assertEqual(len(hubs), 1)

    async def test_options_are_the_devices_inputs(self):
        entity = MirrorInputSelect(
            coordinator(self.cat), entry(), self.cat.device_by_id(NAKAMICHI)
        )
        self.assertEqual(
            entity.options,
            ["Aux", "Bluetooth", "Coaxial", "HDMI Arc", "HDMI 2",
             "HDMI 3", "HDMI 4", "Optical", "USB"],
        )
        self.assertIsNone(entity.current_option)

    async def test_selecting_an_input_sends_the_matching_command(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        entity = MirrorInputSelect(
            coordinator(self.cat, None, client), entry(),
            self.cat.device_by_id(NAKAMICHI),
        )
        entity.async_write_ha_state = Mock()
        await entity.async_select_option("HDMI Arc")
        client.send_command.assert_awaited_once_with(NAKAMICHI, "InputHdmiArc")
        self.assertEqual(entity.current_option, "HDMI Arc")

    async def test_an_input_without_a_command_raises(self):
        client = SimpleNamespace(send_command=AsyncMock())
        entity = MirrorInputSelect(
            coordinator(self.cat, None, client), entry(),
            self.cat.device_by_id(GOOGLE),
        )
        entity.async_write_ha_state = Mock()
        with self.assertRaises(HomeAssistantError):
            await entity.async_select_option("Tuner")
        client.send_command.assert_not_awaited()

    async def test_an_unknown_option_raises(self):
        client = SimpleNamespace(send_command=AsyncMock())
        entity = MirrorInputSelect(
            coordinator(self.cat, None, client), entry(),
            self.cat.device_by_id(NAKAMICHI),
        )
        with self.assertRaises(HomeAssistantError):
            await entity.async_select_option("Not An Input")
        client.send_command.assert_not_awaited()

    async def test_an_activity_change_resets_the_optimistic_option(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        data = coordinator(self.cat, WATCH_TV, client)
        entity = MirrorInputSelect(data, entry(), self.cat.device_by_id(NAKAMICHI))
        entity.async_write_ha_state = Mock()
        await entity.async_select_option("Aux")
        self.assertEqual(entity.current_option, "Aux")
        # An unchanged poll keeps the optimistic pick.
        entity._handle_coordinator_update()
        self.assertEqual(entity.current_option, "Aux")
        # A new activity means the hub no longer knows the input.
        data.activity_id = MUSIC
        entity._handle_coordinator_update()
        self.assertIsNone(entity.current_option)


class HubActivitySelectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)

    async def test_options_and_state_track_the_running_activity(self):
        entity = HubActivitySelect(coordinator(self.cat, WATCH_TV), entry())
        self.assertEqual(
            entity.options,
            ["Watch TV", "Music", "Nintendo Switch", "PowerOff"],
        )
        self.assertEqual(entity.current_option, "Watch TV")
        idle = HubActivitySelect(coordinator(self.cat, "-1"), entry())
        self.assertEqual(idle.current_option, "PowerOff")

    async def test_selecting_an_activity_starts_it(self):
        client = SimpleNamespace(
            run_activity=AsyncMock(return_value={"ok": True})
        )
        data = coordinator(self.cat, None, client)
        entity = HubActivitySelect(data, entry())
        await entity.async_select_option("Music")
        client.run_activity.assert_awaited_once_with(MUSIC)
        data.async_request_refresh.assert_awaited_once()

    async def test_poweroff_uses_minus_one(self):
        client = SimpleNamespace(
            run_activity=AsyncMock(return_value={"ok": True})
        )
        data = coordinator(self.cat, WATCH_TV, client)
        entity = HubActivitySelect(data, entry())
        await entity.async_select_option("PowerOff")
        client.run_activity.assert_awaited_once_with("-1")


class HubActivityButtonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)

    async def test_setup_adds_one_button_per_activity_plus_poweroff(self):
        data = entry(options=mirror_options())
        data.runtime_data = SimpleNamespace(coordinator=coordinator(self.cat))
        added = []
        await button.async_setup_entry(None, data, added.extend)
        self.assertEqual(
            sorted(entity.name for entity in added),
            ["Music", "Nintendo Switch", "Power Off", "Watch TV"],
        )

    async def test_pressing_an_activity_button_starts_it(self):
        client = SimpleNamespace(
            run_activity=AsyncMock(return_value={"ok": True})
        )
        data = coordinator(self.cat, None, client)
        entity = HubActivityButton(data, entry(), self.cat.activity("Watch TV"))
        await entity.async_press()
        client.run_activity.assert_awaited_once_with(WATCH_TV)
        data.async_request_refresh.assert_awaited_once()

    async def test_the_power_off_button_stops_everything(self):
        client = SimpleNamespace(
            run_activity=AsyncMock(return_value={"ok": True})
        )
        data = coordinator(self.cat, WATCH_TV, client)
        entity = HubActivityButton(data, entry(), None)
        self.assertEqual(entity.name, "Power Off")
        await entity.async_press()
        client.run_activity.assert_awaited_once_with("-1")


class ActivitySensorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)

    async def test_setup_adds_one_sensor_per_mirrored_device_and_the_hub(self):
        data = entry(options=mirror_options(*ALL_DEVICES))
        data.runtime_data = SimpleNamespace(coordinator=coordinator(self.cat))
        added = []
        await sensor.async_setup_entry(None, data, added.extend)
        mirrors = [entity for entity in added if isinstance(entity, MirrorActivitySensor)]
        hubs = [entity for entity in added if isinstance(entity, HubActivitySensor)]
        self.assertEqual(len(mirrors), len(ALL_DEVICES))
        self.assertEqual(len(hubs), 1)

    async def test_a_mirrored_device_reports_its_running_activity_and_role(self):
        entity = MirrorActivitySensor(
            coordinator(self.cat, WATCH_TV), entry(),
            self.cat.device_by_id(NAKAMICHI),
        )
        self.assertEqual(entity.native_value, "Watch TV")
        self.assertEqual(
            entity.extra_state_attributes,
            {"activity_id": WATCH_TV, "role": "VolumeActivityRole"},
        )
        self.assertEqual(
            entity.entity_category, sensor.EntityCategory.DIAGNOSTIC
        )

    async def test_a_device_outside_the_running_activity_is_idle(self):
        entity = MirrorActivitySensor(
            coordinator(self.cat, WATCH_TV), entry(), self.cat.device_by_id(HIFI)
        )
        self.assertEqual(entity.native_value, "Idle")
        self.assertEqual(
            entity.extra_state_attributes, {"activity_id": None, "role": None}
        )

    async def test_the_hub_sensor_lists_members_and_roles(self):
        entity = HubActivitySensor(coordinator(self.cat, WATCH_TV), entry())
        self.assertEqual(entity.native_value, "Watch TV")
        self.assertEqual(
            entity.extra_state_attributes,
            {
                "activity_id": WATCH_TV,
                "members": {
                    "Google TV": "PlayMovieActivityRole",
                    "Nakamichi Amp": "VolumeActivityRole",
                    "LG TV": "DisplayActivityRole",
                },
            },
        )

    async def test_the_hub_sensor_is_poweroff_when_idle(self):
        entity = HubActivitySensor(coordinator(self.cat, "-1"), entry())
        self.assertEqual(entity.native_value, "PowerOff")
        self.assertEqual(
            entity.extra_state_attributes,
            {"activity_id": "-1", "members": {}},
        )


class MirrorMediaPlayerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)

    def player(self, device_id, activity_id=None, client=None, disabled=None):
        return MirrorMediaPlayer(
            coordinator(self.cat, activity_id, client), entry(),
            self.cat.device_by_id(device_id), disabled,
        )

    async def test_setup_creates_one_player_per_mirrored_device(self):
        data = entry(options=mirror_options(*ALL_DEVICES))
        data.runtime_data = SimpleNamespace(coordinator=coordinator(self.cat))
        added = []
        await media_player.async_setup_entry(None, data, added.extend)
        mirrors = [entity for entity in added if isinstance(entity, MirrorMediaPlayer)]
        self.assertEqual(
            sorted(device_info_value(entity.device_info, "name") for entity in mirrors),
            ["Google TV", "HiFi", "LG TV", "Nakamichi Amp", "Toping E30"],
        )

    async def test_a_tv_gets_the_features_its_commands_support(self):
        entity = self.player(LG)
        self.assertEqual(
            entity.supported_features,
            MediaPlayerEntityFeature.TURN_ON
            | MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.VOLUME_STEP
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.PAUSE
            | MediaPlayerEntityFeature.STOP
            | MediaPlayerEntityFeature.SELECT_SOURCE,
        )
        self.assertEqual(
            entity.source_list, ["TV", "HDMI 1", "HDMI 2", "HDMI 3", "HDMI 4"]
        )
        self.assertIsNone(entity.source)
        self.assertIsNone(entity.volume_level)
        self.assertIsNone(entity.is_volume_muted)

    async def test_state_is_assumed_from_activity_membership(self):
        self.assertEqual(self.player(LG, WATCH_TV).state, MediaPlayerState.ON)
        self.assertEqual(self.player(HIFI, WATCH_TV).state, MediaPlayerState.OFF)
        self.assertEqual(self.player(LG, "-1").state, MediaPlayerState.OFF)
        self.assertTrue(self.player(LG, WATCH_TV).assumed_state)

    async def test_a_device_with_only_volume_and_mute_gets_only_those(self):
        entity = self.player(TOPING)
        self.assertEqual(
            entity.supported_features,
            MediaPlayerEntityFeature.VOLUME_STEP
            | MediaPlayerEntityFeature.VOLUME_MUTE,
        )
        self.assertEqual(entity.source_list, [])

    async def test_dm_transport_never_appears(self):
        entity = self.player(HIFI)
        self.assertEqual(
            entity.supported_features,
            MediaPlayerEntityFeature.TURN_ON
            | MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.VOLUME_STEP
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.SELECT_SOURCE,
        )

    async def test_a_disabled_command_removes_its_feature(self):
        data = entry(options={CONF_MIRROR_DEVICES: [
            {"device_id": LG, "disabled_commands": ["Mute", "Play"]},
        ]})
        data.runtime_data = SimpleNamespace(coordinator=coordinator(self.cat))
        added = []
        await media_player.async_setup_entry(None, data, added.extend)
        mirrors = [entity for entity in added if isinstance(entity, MirrorMediaPlayer)]
        self.assertEqual(len(mirrors), 1)
        features = mirrors[0].supported_features
        self.assertFalse(features & MediaPlayerEntityFeature.VOLUME_MUTE)
        self.assertFalse(features & MediaPlayerEntityFeature.PLAY)
        self.assertTrue(features & MediaPlayerEntityFeature.PAUSE)

    async def test_power_volume_and_mute_send_their_commands(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        entity = self.player(LG, None, client)
        for call, command in (
            (entity.async_turn_on, "PowerOn"),
            (entity.async_turn_off, "PowerOff"),
            (entity.async_volume_up, "VolumeUp"),
            (entity.async_volume_down, "VolumeDown"),
        ):
            client.send_command.reset_mock()
            await call()
            client.send_command.assert_awaited_once_with(LG, command)
        # The hub's Mute is a toggle: both directions send the same command.
        for mute in (True, False):
            client.send_command.reset_mock()
            await entity.async_mute_volume(mute)
            client.send_command.assert_awaited_once_with(LG, "Mute")

    async def test_transport_sends_its_commands(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        entity = self.player(NAKAMICHI, None, client)
        for call, command in (
            (entity.async_media_play, "Play"),
            (entity.async_media_pause, "Pause"),
            (entity.async_media_stop, "Stop"),
            (entity.async_media_next_track, "NextTrack"),
            (entity.async_media_previous_track, "PreviousTrack"),
        ):
            client.send_command.reset_mock()
            await call()
            client.send_command.assert_awaited_once_with(NAKAMICHI, command)

    async def test_play_pause_sends_its_own_command_where_present(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        # The fixture's Living Room TV is the one device with a PlayPause.
        entity = MirrorMediaPlayer(
            coordinator(self.cat, None, client), entry(),
            self.cat.device_by_id("91684097"),
        )
        await entity.async_media_play_pause()
        client.send_command.assert_awaited_once_with("91684097", "PlayPause")
        # Without one, the default applies: not playing, so play.
        client.send_command.reset_mock()
        await self.player(LG, None, client).async_media_play_pause()
        client.send_command.assert_awaited_once_with(LG, "Play")

    async def test_selecting_a_source_sends_and_remembers_it(self):
        client = SimpleNamespace(
            send_command=AsyncMock(return_value={"reply": '{"code":200}'})
        )
        data = coordinator(self.cat, WATCH_TV, client)
        entity = MirrorMediaPlayer(data, entry(), self.cat.device_by_id(LG))
        entity.async_write_ha_state = Mock()
        await entity.async_select_source("HDMI 1")
        client.send_command.assert_awaited_once_with(LG, "InputHdmi1")
        self.assertEqual(entity.source, "HDMI 1")
        entity._handle_coordinator_update()
        self.assertEqual(entity.source, "HDMI 1")
        data.activity_id = MUSIC
        entity._handle_coordinator_update()
        self.assertIsNone(entity.source)

    async def test_an_unresolvable_input_is_not_a_source(self):
        client = SimpleNamespace(send_command=AsyncMock())
        entity = self.player(LG, None, client)
        with self.assertRaises(HomeAssistantError):
            await entity.async_select_source("AV")
        client.send_command.assert_not_awaited()

    async def test_an_engine_refusal_is_an_error(self):
        client = SimpleNamespace(
            send_command=AsyncMock(
                return_value={"reply": json.dumps({"code": 565, "msg": "no"})}
            )
        )
        entity = self.player(LG, None, client)
        with self.assertRaises(HomeAssistantError):
            await entity.async_turn_on()


# The command behind each LG input in the hub's own record. CONFIG leaves the
# Actions out, so these tests put them back on a copy of it.
LG_COMMANDS = {
    "TV": "InputTv",
    "AV": "InputAv1",
    "Component": "InputComponent1",
    "HDMI 1": "InputHdmi1",
    "HDMI 2": "InputHdmi2",
    "HDMI 3": "InputHdmi3",
    "HDMI 4": "InputHdmi4",
    "Smart TV": "Home",
    "Amazon": "Amazon",
    "Netflix": "Netflix",
}


def press(command, **fields):
    """One key press in the hub's action shape."""
    return {
        "__type": "IRPressAction", "IRCommandName": command, "Order": 0,
        "Duration": None, "ActionId": 0, **fields,
    }


class MappedInputTests(unittest.IsolatedAsyncioTestCase):
    """The hub's input commands, from its answers through to the send."""

    async def setup_lg(self, actions, disabled=(), extra_commands=()):
        """The LG's player and Input select, set up from a fake hub."""
        config = deepcopy(CONFIG)
        lg = next(
            item for item in config["deviceList"]["DevicesWithFeatures"]
            if str(item["Device"]["Id-"]) == LG
        )
        lg["Commands"].extend({"Name": name} for name in extra_commands)
        for feature in lg["DeviceFeatures"]:
            for item in feature.get("Inputs", []):
                if item["InputName"] in actions:
                    item["Actions"] = actions[item["InputName"]]
        state = {"reply": json.dumps({"code": 200, "data": {"result": WATCH_TV}})}
        self.hub = SimpleNamespace(
            state_version=AsyncMock(return_value=(True, "7")),
            activity_config=AsyncMock(return_value=config),
            activity_state=AsyncMock(return_value=state),
            sleep_timer=AsyncMock(return_value={"ok": True, "state": "off"}),
            send_command=AsyncMock(return_value={"reply": '{"code":200}'}),
        )
        data = entry(options={CONF_MIRROR_DEVICES: [
            {"device_id": LG, "disabled_commands": list(disabled)},
        ]})
        poll = MelodiousCoordinator(SimpleNamespace(), data, self.hub)
        poll.data = await poll._async_update_data()
        data.runtime_data = SimpleNamespace(coordinator=poll)
        added = []
        await media_player.async_setup_entry(None, data, added.extend)
        await select.async_setup_entry(None, data, added.extend)
        self.player = next(e for e in added if isinstance(e, MirrorMediaPlayer))
        self.select = next(e for e in added if isinstance(e, MirrorInputSelect))
        self.player.async_write_ha_state = Mock()
        self.select.async_write_ha_state = Mock()

    def picks(self):
        """Each entity's way to pick an input, and to read the pick back."""
        return (
            (self.player.async_select_source, lambda: self.player.source),
            (self.select.async_select_option, lambda: self.select.current_option),
        )

    async def assert_sends(self, name, command):
        for pick, picked in self.picks():
            self.hub.send_command.reset_mock()
            await pick(name)
            self.hub.send_command.assert_awaited_once_with(LG, command)
            self.assertEqual(picked(), name)

    async def test_every_mapped_input_sends_its_command_once(self):
        await self.setup_lg(
            {name: [press(command)] for name, command in LG_COMMANDS.items()}
        )
        self.assertEqual(self.player.source_list, list(LG_COMMANDS))
        self.assertEqual(self.select.options, list(LG_COMMANDS))
        for name, command in LG_COMMANDS.items():
            with self.subTest(name=name):
                await self.assert_sends(name, command)

    async def test_a_mapping_wins_over_a_conflicting_name(self):
        await self.setup_lg({"HDMI 1": [press("InputHdmi3")]})
        await self.assert_sends("HDMI 1", "InputHdmi3")

    async def test_without_one_plain_press_only_the_name_rule_sends(self):
        wait = {"__type": "IRDelayAction", "Delay": 1000, "Order": 1, "ActionId": 3}
        for actions in (
            None,
            [{"IRCommandName": "Netflix"}],
            [press("NotOnThisTv")],
            [press("Netflix"), press("OK", Order=2), wait],
            [press("Netflix", Duration=1500)],
        ):
            with self.subTest(actions=actions):
                await self.setup_lg({"HDMI 1": actions, "Netflix": actions})
                self.assertNotIn("Netflix", self.player.source_list)
                await self.assert_sends("HDMI 1", "InputHdmi1")
                self.hub.send_command.reset_mock()
                for pick, picked in self.picks():
                    with self.assertRaises(HomeAssistantError):
                        await pick("Netflix")
                    self.assertEqual(picked(), "HDMI 1")
                self.hub.send_command.assert_not_awaited()

    async def test_a_disabled_mapped_command_is_not_a_source(self):
        await self.setup_lg(
            {"Netflix": [press("Netflix")]}, ["Netflix"], ["InputNetflix"]
        )
        self.assertNotIn("Netflix", self.player.source_list)
        with self.assertRaises(HomeAssistantError):
            await self.player.async_select_source("Netflix")
        self.hub.send_command.assert_not_awaited()

    async def test_a_failed_send_keeps_the_last_pick(self):
        await self.setup_lg({"Netflix": [press("Netflix")]})
        await self.assert_sends("HDMI 1", "InputHdmi1")
        for failure in (
            {"return_value": {"reply": json.dumps({"code": 565, "msg": "no"})}},
            {"side_effect": HubError("could not reach the hub")},
        ):
            for pick, picked in self.picks():
                with self.subTest(failure=failure, pick=pick.__name__):
                    self.hub.send_command = AsyncMock(**failure)
                    with self.assertRaises(HomeAssistantError):
                        await pick("Netflix")
                    self.hub.send_command.assert_awaited_once_with(LG, "Netflix")
                    self.assertEqual(picked(), "HDMI 1")


class CoordinatorPollingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cat = Catalogue.from_config(CONFIG)
        self.state = {
            "reply": json.dumps({
                "cmd": "harmony.engine?getCurrentActivity",
                "code": 200,
                "data": {"result": WATCH_TV},
            })
        }

    async def test_first_poll_is_full_then_unchanged_polls_are_cheap(self):
        client = SimpleNamespace(
            state_version=AsyncMock(side_effect=[(True, "7"), (False, "7")]),
            activity_config=AsyncMock(return_value=CONFIG),
            activity_state=AsyncMock(return_value=self.state),
            sleep_timer=AsyncMock(return_value={"ok": True, "state": "off"}),
        )
        data = MelodiousCoordinator(SimpleNamespace(), entry(), client)
        first = await data._async_update_data()
        data.data = first  # what DataUpdateCoordinator does after a refresh
        self.assertEqual(first[1], WATCH_TV)
        client.state_version.assert_awaited_once_with(None)
        client.activity_config.assert_awaited_once()
        client.activity_state.assert_awaited_once()

        second = await data._async_update_data()
        self.assertIs(second, first)
        client.state_version.assert_awaited_with("7")
        client.activity_config.assert_awaited_once()
        client.activity_state.assert_awaited_once()

    async def test_a_changed_version_fetches_the_full_state(self):
        client = SimpleNamespace(
            state_version=AsyncMock(side_effect=[(True, "7"), (True, "8")]),
            activity_config=AsyncMock(return_value=CONFIG),
            activity_state=AsyncMock(return_value=self.state),
            sleep_timer=AsyncMock(return_value={"ok": True, "state": "off"}),
        )
        data = MelodiousCoordinator(SimpleNamespace(), entry(), client)
        data.data = await data._async_update_data()
        data.data = await data._async_update_data()
        self.assertEqual(client.activity_config.await_count, 2)
        self.assertEqual(client.activity_state.await_count, 2)


if __name__ == "__main__":
    unittest.main()
