"""Version-pinned runtime tests; run with HA 2026.1.2, Python 3.13.

uv run --python 3.13 --with homeassistant==2026.1.2 python -m unittest discover -s tests_ha
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.melodious import MelodiousRuntime
from custom_components.melodious.config_flow import MelodiousOptionsFlow
from custom_components.melodious.const import REFUSED_RETRY_SECONDS
from custom_components.melodious.hub import HubRefused
from custom_components.melodious.devices import (
    MP_TURN_OFF,
    MP_TURN_ON,
    DeviceGroup,
    Entity,
    build_device_set,
)
from custom_components.melodious.webos import INPUTS, VOLUME, FOREGROUND

ENTITY = "media_player.tv"
CAPTURE = json.loads((Path(__file__).resolve().parents[1] / "tests/fixtures/lg_external_inputs.json").read_text())


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tasks = []
        def task(hass, coro, name):
            result = asyncio.create_task(coro)
            self.tasks.append(result)
            return result
        self.entry = SimpleNamespace(data={}, options={}, entry_id="test", async_create_background_task=task)
        self.hass = SimpleNamespace(states=Mock(), services=SimpleNamespace(async_call=AsyncMock()), bus=Mock())
        self.hass.states.get.return_value = SimpleNamespace(state="on", attributes={})
        with patch("custom_components.melodious.hub_client"), patch("custom_components.melodious.Store"):
            self.runtime = MelodiousRuntime(self.hass, self.entry)
        self.runtime.entities = lambda: [Entity(ENTITY, "LG", platform="webostv", state="on")]
        self.runtime.groups = lambda: []

    async def asyncTearDown(self):
        self.runtime._cancel_timer()
        self.runtime._cancel_state_timer()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def test_reads_use_response_capable_ha_service_without_controls(self):
        responses = {INPUTS: CAPTURE, VOLUME: {"volumeStatus": {"volume": 14}},
                     FOREGROUND: {"appId": "com.webos.app.hdmi1"}}
        async def service(domain, service, data, **kwargs):
            self.assertEqual((domain, service), ("webostv", "command"))
            self.assertEqual(kwargs, {"blocking": True, "return_response": True})
            self.assertNotIn("payload", data)
            return {ENTITY: {"returnValue": True, **responses[data["command"]]}}
        self.hass.services.async_call.side_effect = service
        await self.runtime.async_refresh_webos()
        self.assertEqual(self.hass.services.async_call.await_count, 3)
        enriched = self.runtime._with_webos(self.runtime.entities()[0])
        self.assertEqual(len(enriched.webos_inputs), 4)
        self.assertEqual(enriched.webos_theater["active_input"]["id"], "HDMI_1")

    async def test_off_never_calls_webostv(self):
        self.hass.states.get.return_value.state = "off"
        await self.runtime.async_refresh_webos()
        self.hass.services.async_call.assert_not_awaited()

    async def test_webhook_is_immediate_and_refreshes_after_input_service_completes(self):
        value = f"{ENTITY}:webos_input:HDMI_1"
        self.runtime.sent = {"devices": [{"key": ENTITY, "name": "LG", "entities": [
            {"alias": ENTITY, "entity": ENTITY}], "commands": [{"name": "Input HDMI 1", "value": value}]}]}
        self.runtime.allowed = {ENTITY: {value}}
        refreshed = []
        async def refresh():
            self.assertEqual(self.hass.services.async_call.await_count, 1)
            refreshed.append(True)
        self.runtime.async_refresh_webos = refresh
        self.runtime.run(ENTITY, value)
        self.hass.services.async_call.assert_not_awaited()
        await asyncio.gather(*self.tasks)
        self.hass.services.async_call.assert_awaited_once_with("webostv", "command", {
            "entity_id": ENTITY, "command": "tv/switchInput", "payload": {"inputId": "HDMI_1"}}, blocking=True)
        self.assertEqual(refreshed, [True])
        self.assertEqual(self.hass.bus.async_fire.call_args.args[1]["command"], "Input HDMI 1")

    def _allow(self, value, name="PowerOn"):
        self.runtime.sent = {"devices": [{"key": ENTITY, "name": "LG", "entities": [
            {"alias": ENTITY, "entity": ENTITY}], "commands": [{"name": name, "value": value}]}]}
        self.runtime.allowed = {ENTITY: {value}}

    async def test_turn_on_skipped_when_already_on_but_event_still_fires(self):
        self._allow(f"{ENTITY}:turn_on")
        self.runtime.run(ENTITY, f"{ENTITY}:turn_on")
        await asyncio.gather(*self.tasks)
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(self.hass.bus.async_fire.call_args.args[0], "melodious.command_received")
        self.assertEqual(self.hass.bus.async_fire.call_args.args[1]["command"], "PowerOn")

    async def test_turn_on_runs_when_off_or_unavailable(self):
        self._allow(f"{ENTITY}:turn_on")
        for state in ("off", "unavailable", "unknown"):
            self.hass.states.get.return_value.state = state
            self.hass.services.async_call.reset_mock()
            self.runtime.run(ENTITY, f"{ENTITY}:turn_on")
            await asyncio.gather(*self.tasks)
            self.tasks.clear()
            self.hass.services.async_call.assert_awaited_once_with(
                "media_player", "turn_on", {"entity_id": ENTITY}, blocking=False)

    async def test_power_toggle_never_skips(self):
        self._allow(f"{ENTITY}:button:POWER", "PowerToggle")
        self.runtime.run(ENTITY, f"{ENTITY}:button:POWER")
        await asyncio.gather(*self.tasks)
        self.hass.services.async_call.assert_awaited_once_with(
            "webostv", "button", {"entity_id": ENTITY, "button": "POWER"}, blocking=False)

    async def test_brightness_down_sends_a_lit_light_a_level_not_a_step(self):
        # #63: a step that reaches 0 turns the light off. At 128 a step would
        # be safe on its own, but a held button can queue several of them.
        light = "light.desk"
        single = {"entity": light, "commands": [
            {"name": "BrightnessDown", "value": "brightness_down"}]}
        merged = {"key": ENTITY, "entities": [{"alias": light, "entity": light}], "commands": [
            {"name": "BrightnessDown", "value": f"{light}:brightness_down"}]}
        for key, device in ((light, single), (ENTITY, merged)):
            value = device["commands"][0]["value"]
            self.runtime.sent = {"devices": [device]}
            self.runtime.allowed = {key: {value}}
            for state, brightness, data in (
                ("on", 26, {"brightness_pct": 1}),
                ("on", 128, {"brightness_pct": 40}),
                ("off", None, {"brightness_step_pct": -10}),
            ):
                with self.subTest(device=key, state=state, brightness=brightness):
                    self.hass.states.get.return_value = SimpleNamespace(
                        state=state, attributes={"brightness": brightness})
                    self.hass.services.async_call.reset_mock()
                    self.runtime.run(key, value)
                    await asyncio.gather(*self.tasks)
                    self.tasks.clear()
                    self.hass.services.async_call.assert_awaited_once_with(
                        "light", "turn_on", {"entity_id": light, **data}, blocking=False)

    async def test_webos_input_skipped_when_fresh_theater_is_on_that_port(self):
        value = f"{ENTITY}:webos_input:HDMI_1"
        self._allow(value, "Input HDMI 1")
        self.runtime.webos.theater = lambda eid: {"active_input": {"id": "HDMI_1"}}
        self.runtime.run(ENTITY, value)
        await asyncio.gather(*self.tasks)
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(self.hass.bus.async_fire.call_args.args[1]["command"], "Input HDMI 1")
        # A different port, or no fresh observation, still switches.
        for theater in ({"active_input": {"id": "HDMI_2"}}, None):
            self.hass.services.async_call.reset_mock()
            self.runtime.webos.theater = lambda eid, t=theater: t
            self.runtime.async_refresh_webos = AsyncMock()
            self.runtime.run(ENTITY, value)
            await asyncio.gather(*self.tasks)
            self.tasks.clear()
            self.hass.services.async_call.assert_awaited_once()

    async def test_refused_set_is_not_sent_again_until_it_changes(self):
        # A refusal is the hub's answer to that exact set; every re-send cost
        # the hub a flash backup and stalled its engine (remote presses timed out).
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(side_effect=HubRefused("activities still use inputs"))
        self.runtime.sent = {"webhook": "http://ha/api/webhook/hook", "devices": []}
        self.runtime.groups = lambda: []
        self.runtime.entities = lambda: [Entity("light.lamp", "Lamp", state="on")]
        with patch("custom_components.melodious.persistent_notification"), \
                patch("custom_components.melodious.async_call_later") as later:
            self.runtime._schedule_push_if_changed()
            self.assertEqual(later.call_count, 1)
            self.runtime._timer = None
            await self.runtime.async_push()
            self.assertEqual(client.commit.await_count, 1)
            for _ in range(5):
                self.runtime._schedule_push_if_changed()
                await self.runtime.async_push()
            self.assertEqual(later.call_count, 1)
            self.assertEqual(client.commit.await_count, 1)
            # A different set goes out at once.
            self.runtime.entities = lambda: [Entity("light.lamp", "Lamp", state="on"),
                                             Entity("light.desk", "Desk", state="on")]
            self.runtime._schedule_push_if_changed()
            self.assertEqual(later.call_count, 2)
            # So does the refused one, once the retry window is up.
            self.runtime._timer = None
            self.runtime.entities = lambda: [Entity("light.lamp", "Lamp", state="on")]
            self.runtime._refused_at -= REFUSED_RETRY_SECONDS
            self.runtime._schedule_push_if_changed()
            self.assertEqual(later.call_count, 3)
            await self.runtime.async_push(force=True)
            self.assertEqual(client.commit.await_count, 2)

    async def test_receiver_input_changes_do_not_recommit(self):
        # HA#27: denonavr reports transport features only on a NET input. Each
        # commit bumps the hub's configVersion and the remote syncs.
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.ha_devices = AsyncMock(return_value=[])
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(return_value={
            "changed": True, "added": [], "updated": ["Home Theater"], "removed": []})
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.entities = lambda: []
        base = 128 | 256 | 1024 | 4 | 8 | 2048
        net = base | 16384 | 1 | 4096 | 32 | 16 | 512
        sources = ["Blu-ray", "NET", "TV Audio"]
        def receiver(features, source_list=sources):
            self.runtime.groups = lambda: [DeviceGroup("denon", "Home Theater", entities=[
                Entity("media_player.home_theater", "Home Theater", True, features,
                       {"source_list": source_list}, platform="denonavr")])]
        with patch("custom_components.melodious.persistent_notification"), \
                patch("custom_components.melodious.async_call_later") as later:
            receiver(net)
            await self.runtime.async_push()
            self.assertEqual(client.commit.await_count, 1)
            for features in (base, net, base, net, base):
                receiver(features)
                self.runtime._schedule_push_if_changed()
                await self.runtime.async_push()
            later.assert_not_called()
            self.assertEqual(client.commit.await_count, 1)
            # A source the receiver didn't have before is a real change.
            receiver(base, sources + ["Game"])
            self.runtime._schedule_push_if_changed()
            self.assertEqual(later.call_count, 1)
            self.runtime._timer = None
            await self.runtime.async_push()
            self.assertEqual(client.commit.await_count, 2)
            names = [c["name"] for c in client.commit.await_args.args[0]["devices"][0]["commands"]]
            self.assertEqual(names[-1], "Input Game")

    def test_build_includes_singles_beside_merged_devices(self):
        # Issue #162: _build used to return only the merged set whenever a
        # whole device was configured, dropping every single entity.
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        features = 128 | 256  # TURN_ON | TURN_OFF
        self.runtime.groups = lambda: [DeviceGroup(
            "dev_tv", "TV",
            entities=[Entity("media_player.tv", "TV", True, features, {})])]
        self.runtime.entities = lambda: [
            Entity("media_player.tv", "TV", True, features, {}),  # picked both ways
            Entity("input_button.movie", "Movie", state="unknown"),
            Entity("script.goodnight", "Good Night", state="off"),
        ]
        device_set = self.runtime._build()
        kinds = {d.get("key") or d.get("entity") for d in device_set["devices"]}
        self.assertEqual(
            kinds, {"media_player.tv", "input_button.movie", "script.goodnight"})
        listed = [
            i["entity"] for d in device_set["devices"] for i in d.get("entities") or []
        ] + [d["entity"] for d in device_set["devices"] if d.get("entity")]
        self.assertEqual(
            sorted(listed),
            ["input_button.movie", "media_player.tv", "script.goodnight"])
        singles = {d["entity"]: d for d in device_set["devices"] if d.get("entity")}
        self.assertEqual(
            singles["input_button.movie"]["commands"],
            [{"name": "Movie", "value": "press"}])
        self.assertEqual(
            singles["script.goodnight"]["commands"],
            [{"name": "Good Night", "value": "turn_on"}])


    def test_build_passes_the_saved_power_entity_override(self):
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        self.entry.options = {"devices": [{
            "device_id": "philips", "entities": [
                "light.tv_ambilight", "media_player.philips_tv",
                "remote.philips_tv", "switch.tv_ambilight_hue"],
            "disabled_commands": [], "power_entity": "light.tv_ambilight"}]}
        features = 128 | 256 | 1024 | 4 | 8 | 2048
        members = [
            Entity("light.tv_ambilight", "Philips TV Ambilight", True, 0,
                   {"supported_color_modes": ["xy"]}, platform="philips_js"),
            Entity("media_player.philips_tv", "Philips TV", True, features, {"source_list": []}, platform="philips_js"),
            Entity("remote.philips_tv", "Philips TV", True, 0, {}, platform="philips_js"),
            Entity("switch.tv_ambilight_hue", "Philips TV Ambilight Hue", True, 0, {}, platform="philips_js"),
        ]
        self.runtime.groups = lambda: [DeviceGroup("philips", "Philips TV", entities=list(members))]
        self.runtime.entities = lambda: []
        device_set = self.runtime._build()
        spec = next(d for d in device_set["devices"] if d.get("key") == "media_player.philips_tv")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "light.tv_ambilight:turn_on")

    def test_entities_and_groups_carry_the_unprefixed_command_name(self):
        reg = SimpleNamespace(
            entity_id="button.sonos_bass", device_id="sonos", platform="template",
            name=None, original_name="Bass Boost")
        device = SimpleNamespace(name_by_user=None, name="Sonos",
                                 manufacturer=None, model=None)
        state = SimpleNamespace(state="unknown", attributes={}, name="Sonos Bass Boost")
        hass = SimpleNamespace(states=Mock(get=lambda eid: state))
        with patch("homeassistant.helpers.entity_registry.async_get", return_value=SimpleNamespace(async_get=lambda eid: reg)), \
                patch("homeassistant.helpers.device_registry.async_get", return_value=SimpleNamespace(async_get=lambda did: device)), \
                patch("homeassistant.helpers.entity_registry.async_entries_for_device", return_value=[reg]):
            entry = SimpleNamespace(data={"ha_url": "http://ha", "webhook_id": "hook"},
                                    options={"entities": ["button.sonos_bass"],
                                             "devices": [{"device_id": "sonos", "entities": ["button.sonos_bass"]}]},
                                    entry_id="test", async_create_background_task=lambda *a, **k: None)
            with patch("custom_components.melodious.hub_client"), patch("custom_components.melodious.Store"):
                runtime = MelodiousRuntime(hass, entry)
            single = runtime.entities()[0]
            self.assertEqual(single.command_name, "Bass Boost")
            grouped = runtime.groups()[0].entities[0]
            self.assertEqual(grouped.command_name, "Bass Boost")

    def _runtime_for_entity_state(self, state_value, sent=None, hub_seed=None):
        # A runtime whose one picked entity reads back as state_value (None
        # for no state at all), with the given stored set / hub seed behind it.
        reg = SimpleNamespace(entity_id=ENTITY, device_id="sonos", platform="template",
                              name=None, original_name=None)
        device = SimpleNamespace(name_by_user=None, name="Sonos",
                                 manufacturer=None, model=None)
        hass = SimpleNamespace(states=Mock(get=lambda eid: state_value))
        entry = SimpleNamespace(
            data={"ha_url": "http://ha", "webhook_id": "hook"},
            options={"entities": [ENTITY],
                     "devices": [{"device_id": "sonos", "entities": [ENTITY]}]},
            entry_id="test", async_create_background_task=lambda *a, **k: None)
        patches = [
            patch("homeassistant.helpers.entity_registry.async_get",
                  return_value=SimpleNamespace(async_get=lambda eid: reg)),
            patch("homeassistant.helpers.device_registry.async_get",
                  return_value=SimpleNamespace(async_get=lambda did: device)),
            patch("homeassistant.helpers.entity_registry.async_entries_for_device",
                  return_value=[reg]),
            patch("custom_components.melodious.hub_client"),
            patch("custom_components.melodious.Store"),
        ]
        for started in patches:
            started.start()
            self.addCleanup(started.stop)
        runtime = MelodiousRuntime(hass, entry)
        self.assertEqual(runtime.entities()[0].entity_id, ENTITY)
        runtime.sent = sent
        runtime._hub_seed = hub_seed
        return runtime

    def test_an_entity_with_no_state_keeps_its_last_known_name(self):
        # Disabled, removed or not yet loaded: no state at push time. The
        # name comes from the stored set, or from the hub's own devices.
        stored = {"devices": [{"entity": ENTITY, "name": "Living Room TV", "commands": []}]}
        on_hub = {"devices": [{"entity": ENTITY, "name": "Living Room TV", "commands": []}]}
        for label, sent, seed in (("stored set", stored, None), ("hub seed", None, on_hub)):
            with self.subTest(source=label):
                runtime = self._runtime_for_entity_state(None, sent=sent, hub_seed=seed)
                single = runtime.entities()[0]
                self.assertFalse(single.available)
                self.assertEqual(single.name, "Living Room TV")
                self.assertEqual(runtime.groups()[0].entities[0].name, "Living Room TV")

    def test_a_brand_new_entity_with_no_state_gets_the_entity_id(self):
        runtime = self._runtime_for_entity_state(None)
        self.assertEqual(runtime.entities()[0].name, ENTITY)

    def test_a_restored_unavailable_entity_keeps_its_name(self):
        # A restored "unavailable" state carries no friendly name, so its
        # name reads as the entity id; the last known name wins instead.
        restored = SimpleNamespace(state="unavailable", attributes={}, name=ENTITY)
        stored = {"devices": [{"entity": ENTITY, "name": "Living Room TV", "commands": []}]}
        runtime = self._runtime_for_entity_state(restored, sent=stored)
        single = runtime.entities()[0]
        self.assertFalse(single.available)
        self.assertEqual(single.name, "Living Room TV")

    async def test_push_succeeds_with_hue_merged_device_and_single_script_after_recreate(self):
        # Issue #162 follow-up: after deleting/recreating the hub with an
        # existing merged Hue device (inch quotes in model, >32 entities,
        # unsupported sensors, v2 hub seed), pushing a single script alongside
        # the Hue device must emit a valid hub payload and not double-prefix.
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.ha_devices = AsyncMock(return_value=[{
            "key": "light.hue_strip",
            "name": "TV Backlight",
            "entities": [{"alias": "light.hue_strip", "entity": "light.hue_strip"}],
            "commands": [
                {"name": "PowerOn", "value": "light.hue_strip:turn_on"},
                {"name": "BrightnessUp", "value": "light.hue_strip:brightness_up"},
            ],
        }])
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(return_value={
            "changed": True, "added": ["script.goodnight"], "updated": [], "removed": []})
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.sent = None  # freshly recreated hub entry
        hue_members = [
            Entity("sensor." + "hue_connectivity_" + "x" * 60, "Connectivity", True),
            Entity("light.hue_strip", "TV Backlight", True, 0,
                   {"supported_color_modes": ["onoff"]}),
            *[Entity(f"scene.hue_scene_{i:02d}", f"Scene {i}", True) for i in range(36)],
        ]
        self.runtime.groups = lambda: [DeviceGroup(
            "dev_hue", "TV Backlight",
            manufacturer="Signify",
            model='Hue Play gradient lightstrip 65"',
            entities=hue_members,
        )]
        self.runtime.entities = lambda: [Entity("script.goodnight", "Good Night", state="off")]
        with patch("custom_components.melodious.persistent_notification"):
            await self.runtime.async_push(force=True)
        payload = client.commit.await_args.args[0]
        by_key = {d.get("key") or d.get("entity"): d for d in payload["devices"]}
        self.assertIn("script.goodnight", by_key)
        hue = by_key["light.hue_strip"]
        self.assertNotIn('"', hue["model"])
        self.assertLessEqual(len(hue["entities"]), 32)
        self.assertTrue(all(len(i["alias"]) <= 64 for i in hue["entities"]))
        values = {c["name"]: c["value"] for c in hue["commands"]}
        self.assertEqual(values["BrightnessUp"], "light.hue_strip:brightness_up")

    async def test_push_notifies_on_retained_devices_and_keeps_hub_seed(self):
        # Issue #162: when an unpushed device ("Salon") is still used by MapList,
        # the hub retains it and commits other devices (like a single script).
        # HA must surface a clear notification naming Salon and MapList, keep
        # Salon's seed in case it is re-selected, and dismiss once cleared.
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.ha_devices = AsyncMock(return_value=[{
            "key": "scene.salon_legacy",
            "name": "Salon",
            "entities": [{"alias": "light.salon", "entity": "light.salon"}],
            "commands": [
                {"name": "PowerOn", "value": "light.salon:turn_on"},
                {"name": "PowerOff", "value": "light.salon:turn_off"},
            ],
        }])
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(return_value={
            "ok": True,
            "changed": True,
            "added": ["Good Night"],
            "updated": [],
            "removed": [],
            "retained": [{"name": "Salon", "deviceId": "39000001", "usedBy": ["MapList"]}],
        })
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.sent = None  # freshly recreated hub entry
        self.runtime.groups = lambda: []
        self.runtime.entities = lambda: [Entity("script.goodnight", "Good Night", state="off")]
        with patch("custom_components.melodious.persistent_notification") as notif:
            await self.runtime.async_push(force=True)
            self.assertIn("script.goodnight", self.runtime.allowed)
            # Refusal notification dismissed; retained notification created naming Salon + MapList.
            notif.async_dismiss.assert_any_call(self.hass, "melodious_test")
            notif.async_create.assert_called_once()
            msg = notif.async_create.call_args.args[1]
            self.assertIn("Salon", msg)
            self.assertIn("MapList", msg)
            self.assertEqual(notif.async_create.call_args.kwargs["notification_id"], "melodious_test_retained")

            # Later, the user re-selects Salon alongside the script: Salon must
            # keep its hub key from _hub_seed, and once retained is empty the
            # retained notification is dismissed.
            notif.reset_mock()
            client.commit = AsyncMock(return_value={
                "ok": True, "changed": True, "added": [], "updated": ["Salon"],
                "removed": [], "retained": [],
            })
            self.runtime.groups = lambda: [DeviceGroup(
                "dev_salon", "Salon",
                entities=[Entity("light.salon", "Salon", True, 0, {"supported_color_modes": ["xy"]})],
            )]
            await self.runtime.async_push(force=True)
            payload = client.commit.await_args.args[0]
            salon_spec = next(d for d in payload["devices"] if d.get("name") == "Salon")
            self.assertEqual(salon_spec["key"], "scene.salon_legacy")
            notif.async_dismiss.assert_any_call(self.hass, "melodious_test_retained")

    def _hub_with_lamp(self):
        """A hub that already has one Home Assistant device, as after a remove."""
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        lamp = Entity("light.lamp", "Lamp", state="on")
        on_hub = build_device_set(self.runtime.webhook_url, [lamp])["devices"]
        self.assertEqual([d["entity"] for d in on_hub], ["light.lamp"])
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.ha_devices = AsyncMock(return_value=on_hub)
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(return_value={"ok": True, "changed": False})
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.groups = lambda: []
        return lamp, on_hub

    async def test_a_re_added_entry_with_nothing_selected_leaves_the_hubs_devices_alone(self):
        # Removing the integration keeps the hub's devices (async_remove_entry),
        # but the re-added entry has no selection and no stored set, and its
        # first push at start is forced. Sent as it stood, that set is "no Home
        # Assistant devices": the hub deletes every one no activity or button
        # uses, and the protocol with them.
        lamp, on_hub = self._hub_with_lamp()
        self.runtime.sent = None  # new entry: nothing in its Store
        self.runtime.entities = lambda: []
        with patch("custom_components.melodious.persistent_notification"):
            await self.runtime.async_push(force=True)
        self.runtime.client.commit.assert_not_awaited()
        self.runtime.store.async_save.assert_not_awaited()
        self.assertIsNone(self.runtime.sent)

    async def test_the_re_added_entry_reuses_the_hubs_device_when_it_is_picked_again(self):
        lamp, on_hub = self._hub_with_lamp()
        self.runtime.sent = None
        self.runtime.entities = lambda: []
        with patch("custom_components.melodious.persistent_notification"):
            await self.runtime.async_push(force=True)
            # Configure: the same entity is ticked again, the options reload.
            self.runtime.entities = lambda: [lamp]
            await self.runtime.async_push(force=True)
        self.runtime.client.commit.assert_awaited_once()
        pushed = self.runtime.client.commit.await_args.args[0]["devices"]
        self.assertEqual(pushed, on_hub)  # one device, same name and commands

    async def test_clearing_the_selection_of_a_pushed_entry_still_removes_its_devices(self):
        # Unticking everything in Configure is how devices come off the hub.
        lamp, on_hub = self._hub_with_lamp()
        self.runtime.sent = {"webhook": self.runtime.webhook_url, "devices": on_hub}
        self.runtime.entities = lambda: []
        with patch("custom_components.melodious.persistent_notification"):
            await self.runtime.async_push(force=True)
        self.runtime.client.commit.assert_awaited_once()
        self.assertEqual(self.runtime.client.commit.await_args.args[0]["devices"], [])

    async def test_restart_with_the_tv_unavailable_commits_the_device_unchanged(self):
        # HA#29: HA's own webOS entity is unavailable while it reconnects. The
        # stored set is loaded, the forced push at start rebuilds the device
        # from it, and nothing is dropped, renamed or logged as a problem.
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        up = Entity(ENTITY, "LG", supported_features=MP_TURN_ON | MP_TURN_OFF,
                    state="on", platform="webostv")
        first = build_device_set(self.runtime.webhook_url, [up])
        self.assertEqual(len(first["devices"]), 1)
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(return_value={"ok": True, "changed": False})
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.groups = lambda: []
        self.runtime.sent = first  # what the Store held
        self.runtime.entities = lambda: [Entity(
            ENTITY, "LG", available=False, state="unavailable", platform="webostv")]
        with patch("custom_components.melodious.persistent_notification") as notif, \
                self.assertNoLogs("custom_components.melodious", level="WARNING"):
            await self.runtime.async_push(force=True)
        self.assertEqual(client.commit.await_args.args[0], first)
        notif.async_create.assert_not_called()

    async def test_an_unavailable_or_missing_tv_is_never_read_and_never_logged(self):
        # The webOS observations only call HA's service while the TV is on.
        for state in (SimpleNamespace(state="unavailable", attributes={}), None):
            with self.subTest(state=state):
                self.hass.states.get.return_value = state
                with self.assertNoLogs("custom_components.melodious", level="DEBUG"):
                    await self.runtime.async_refresh_webos()
                self.hass.services.async_call.assert_not_awaited()

    async def test_push_warns_when_the_hub_stored_a_different_webhook(self):
        # #36: the hub answers a commit with the webhook target it stored.
        # If that is not where this integration listens (stale address),
        # hub commands go nowhere and both sides looked healthy: say so.
        # The warning and the notification name the masked targets only:
        # the webhook ID is a secret and HA logs get pasted into issues.
        sent_id = "test-webhook-secret-aaaa1111"
        self.entry.data = {"ha_url": "http://ha", "webhook_id": sent_id}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.ha_devices = AsyncMock(return_value=[])
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(return_value={
            "ok": True, "changed": True, "added": ["Good Night"], "updated": [],
            "removed": [], "retained": [],
            "webhook": f"http://198.51.100.9:8123/api/webhook/{sent_id}",
        })
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.sent = None
        self.runtime.groups = lambda: []
        self.runtime.entities = lambda: [Entity("script.goodnight", "Good Night", state="off")]
        with patch("custom_components.melodious.persistent_notification") as notif, \
                self.assertLogs("custom_components.melodious", level="WARNING") as logs:
            await self.runtime.async_push(force=True)
        joined_logs = "\n".join(logs.output)
        self.assertIn("different webhook target", joined_logs)
        self.assertIn("only the host differs", joined_logs)
        self.assertNotIn(sent_id, joined_logs)
        self.assertIn("…1111", joined_logs)
        webhook_notes = [
            c for c in notif.async_create.call_args_list
            if c.kwargs.get("notification_id") == "melodious_test_webhook"
        ]
        self.assertEqual(len(webhook_notes), 1)
        message = webhook_notes[0].args[1]
        self.assertNotIn(sent_id, message)
        self.assertIn("only the host differs", message)
        self.assertIn("…1111", message)

    async def test_push_webhook_mismatch_says_what_differs_without_the_ids(self):
        # Same host with a new ID, and a new host with a new ID: the log
        # and the notification say which part differs and never print
        # either full webhook ID.
        sent_id = "test-webhook-secret-aaaa1111"
        stored_id = "test-webhook-secret-bbbb2222"
        cases = [
            ("http://198.51.100.9:8123", f"http://198.51.100.9:8123/api/webhook/{stored_id}",
             "only the webhook ID differs"),
            ("http://ha", f"http://198.51.100.9:8123/api/webhook/{stored_id}",
             "both the host and the webhook ID differ"),
        ]
        for ha_url, stored, detail in cases:
            with self.subTest(stored=stored):
                self.entry.data = {"ha_url": ha_url, "webhook_id": sent_id}
                client = self.runtime.client
                client.device_names = AsyncMock(return_value=set())
                client.ha_devices = AsyncMock(return_value=[])
                client.features = AsyncMock(return_value={"ha-devices-v2"})
                client.commit = AsyncMock(return_value={
                    "ok": True, "changed": True, "added": [], "updated": [],
                    "removed": [], "retained": [], "webhook": stored,
                })
                self.runtime.store.async_save = AsyncMock()
                self.runtime.schedule_state_push = lambda immediate=False: None
                self.runtime.sent = None
                self.runtime.groups = lambda: []
                self.runtime.entities = lambda: [Entity("script.goodnight", "Good Night", state="off")]
                with patch("custom_components.melodious.persistent_notification") as notif, \
                        self.assertLogs("custom_components.melodious", level="WARNING") as logs:
                    await self.runtime.async_push(force=True)
                joined_logs = "\n".join(logs.output)
                self.assertIn(detail, joined_logs)
                self.assertNotIn(sent_id, joined_logs)
                self.assertNotIn(stored_id, joined_logs)
                notes = [
                    c for c in notif.async_create.call_args_list
                    if c.kwargs.get("notification_id") == "melodious_test_webhook"
                ]
                self.assertEqual(len(notes), 1)
                self.assertIn(detail, notes[0].args[1])
                self.assertNotIn(sent_id, notes[0].args[1])
                self.assertNotIn(stored_id, notes[0].args[1])

    def test_webhook_url_masking_keeps_the_address_and_last_four(self):
        from custom_components.melodious import redact_webhook_url, webhook_mismatch_detail
        from custom_components.melodious.hub import redact_webhook_urls
        self.assertEqual(
            redact_webhook_url("http://192.168.1.20:8123/api/webhook/abcdef123456"),
            "http://192.168.1.20:8123/api/webhook/…3456")
        self.assertEqual(
            webhook_mismatch_detail(
                "http://ha:8123/api/webhook/abcdef123456",
                "http://ha:8123/api/webhook/abcdef999999"),
            "only the webhook ID differs")
        masked = redact_webhook_urls("bad target http://ha:8123/api/webhook/hubsecret4444 failed")
        self.assertNotIn("hubsecret4444", masked)
        self.assertIn("http://ha:8123/api/webhook/…4444", masked)

    def test_a_bare_webhook_id_is_masked_too(self):
        # A hub can echo the ID on its own, without the /api/webhook/ prefix.
        from custom_components.melodious.hub import redact_secrets
        webhook_id = "bare-secret-dddd5555"
        masked = redact_secrets(f"the hub rejected webhook {webhook_id}", webhook_id)
        self.assertNotIn(webhook_id, masked)
        self.assertIn("…5555", masked)
        # A short ID leaves nothing behind at all.
        self.assertEqual(redact_secrets("id ab12", "ab12"), "id ab12")

    async def test_hub_errors_carry_no_webhook_id(self):
        # The exception text reaches remote/button/switch/select as a
        # HomeAssistantError and lands in the log, so it must be clean.
        from custom_components.melodious.hub import HubClient, HubError
        webhook_id = "client-secret-eeee6666"
        client = HubClient(Mock(), "hub", 8080, webhook_id=webhook_id)
        for status, body in ((422, {"error": f"no such webhook {webhook_id}"}),
                             (500, {"error": f"target http://ha:8123/api/webhook/{webhook_id}"})):
            with self.subTest(status=status):
                response = Mock(status=status)
                response.json = AsyncMock(return_value=body)
                response.__aenter__ = AsyncMock(return_value=response)
                response.__aexit__ = AsyncMock(return_value=False)
                client._session.request = Mock(return_value=response)
                with self.assertRaises(HubError) as caught:
                    await client._request("GET", "/api/ha-devices")
                self.assertNotIn(webhook_id, str(caught.exception))

    async def test_diagnostics_redact_the_webhook_id(self):
        from custom_components.melodious.diagnostics import async_get_config_entry_diagnostics
        entry = SimpleNamespace(
            data={"ha_url": "http://ha", "webhook_id": "diag-secret-cccc3333",
                  "password": "hub-password"},
            options={})
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        dumped = json.dumps(result)
        self.assertNotIn("diag-secret-cccc3333", dumped)
        self.assertNotIn("hub-password", dumped)
        self.assertIn("**REDACTED**", dumped)
        self.assertIn("http://ha", dumped)

    async def test_skipped_and_dispatched_hub_calls_are_in_the_log(self):
        # #36: a hub call that reaches Home Assistant but runs nothing used
        # to leave no trace above debug. Both the dispatch and the skip are
        # now info, so the log shows the call arrived and what happened.
        self.runtime.sent = {"devices": [{
            "entity": ENTITY,
            "commands": [{"name": "PowerOn", "value": "turn_on"},
                         {"name": "VolumeUp", "value": "volume_up"}],
        }]}
        self.runtime.allowed = {ENTITY: {"turn_on", "volume_up"}}
        with self.assertLogs("custom_components.melodious", level="INFO") as logs:
            self.runtime.run(ENTITY, "turn_on")
        self.assertTrue(any("Skipping" in line and "already on" in line for line in logs.output))
        with self.assertLogs("custom_components.melodious", level="INFO") as logs:
            self.runtime.run(ENTITY, "volume_up")
            await asyncio.gather(*self.tasks)
        self.assertTrue(any("Hub sent" in line for line in logs.output))

    async def test_push_refusal_keeps_hub_error_in_notification(self):
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.features = AsyncMock(return_value={"ha-devices-v2"})
        client.commit = AsyncMock(side_effect=HubRefused(
            "Salon: an activity, button or sequence still uses command poweron"))
        self.runtime.sent = {"webhook": "http://ha/api/webhook/hook", "devices": []}
        self.runtime.groups = lambda: []
        self.runtime.entities = lambda: [Entity("script.goodnight", "Good Night", state="off")]
        with patch("custom_components.melodious.persistent_notification") as notif:
            await self.runtime.async_push(force=True)
            notif.async_create.assert_called_once()
            self.assertIn(
                "Salon: an activity, button or sequence still uses command poweron",
                notif.async_create.call_args.args[1],
            )
            self.assertEqual(notif.async_create.call_args.kwargs["notification_id"], "melodious_test")

    async def test_legacy_push_flattens_groups_and_singles_once(self):
        # A hub without ha-devices-v2 gets one v1 device per entity, from the
        # merged devices and the single entities together, each exactly once.
        self.entry.data = {"ha_url": "http://ha", "webhook_id": "hook"}
        client = self.runtime.client
        client.device_names = AsyncMock(return_value=set())
        client.features = AsyncMock(return_value=set())
        client.commit = AsyncMock(return_value={
            "changed": True, "added": [], "updated": [], "removed": []})
        self.runtime.store.async_save = AsyncMock()
        self.runtime.schedule_state_push = lambda immediate=False: None
        self.runtime.sent = {"webhook": "http://ha/api/webhook/hook", "devices": []}
        features = 128 | 256  # TURN_ON | TURN_OFF
        self.runtime.groups = lambda: [DeviceGroup(
            "dev_tv", "TV",
            entities=[Entity("media_player.tv", "TV", True, features, {})])]
        self.runtime.entities = lambda: [
            Entity("media_player.tv", "TV", True, features, {}),  # picked both ways
            Entity("input_button.movie", "Movie", state="unknown"),
            Entity("script.goodnight", "Good Night", state="off"),
        ]
        with patch("custom_components.melodious.persistent_notification"):
            await self.runtime.async_push()
        device_set = client.commit.await_args.args[0]
        self.assertEqual(
            sorted(d["entity"] for d in device_set["devices"]),
            ["input_button.movie", "media_player.tv", "script.goodnight"])
        self.assertIn("press", self.runtime.allowed["input_button.movie"])
        self.assertIn("turn_on", self.runtime.allowed["script.goodnight"])


class OptionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_unrelated_configuration_preserves_links(self):
        flow = MelodiousOptionsFlow()
        links = [{"entity_id": ENTITY, "port_id": "HDMI_2", "hub_device_id": "123"}]
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(options={"theater_links": links}))), \
                patch.object(flow, "async_create_entry", side_effect=lambda **kw: kw):
            result = await flow._finish({"entities": []})
        self.assertEqual(result["data"]["theater_links"], links)

    async def test_explicit_links_can_be_saved_and_cleared_without_controls(self):
        flow = MelodiousOptionsFlow()
        flow._pending_options = {"entities": [ENTITY]}
        flow._link_fields = {"HDMI 2": (ENTITY, "HDMI_2")}
        flow._link_device_ids = {"123", "456"}
        runtime = SimpleNamespace(client=Mock())
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(runtime_data=runtime))), \
                patch.object(flow, "async_create_entry", side_effect=lambda **kw: kw):
            saved = await flow.async_step_theater({"HDMI 2": ["123", "456"]})
            cleared = await flow.async_step_theater({"HDMI 2": []})
        self.assertEqual(len(saved["data"]["theater_links"]), 2)
        self.assertEqual(cleared["data"]["theater_links"], [])
        runtime.client.assert_not_called()

    async def test_review_step_can_open_theater_links_and_keeps_picks(self):
        flow = MelodiousOptionsFlow()
        flow._picked_devices = ["dev1"]
        flow._picked_entities = ["light.lamp"]
        flow.hass = SimpleNamespace(states=Mock(get=lambda _: SimpleNamespace(
            name="TV", state="on", attributes={"supported_features": 128})))
        device = SimpleNamespace(name_by_user="TV", name="TV", manufacturer=None, model=None)
        entry = SimpleNamespace(entity_id=ENTITY, platform="webostv")
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(options={"theater_links": []}, runtime_data=None))), \
                patch("homeassistant.helpers.device_registry.async_get", return_value=SimpleNamespace(
                    async_get=lambda _: device)), \
                patch("homeassistant.helpers.entity_registry.async_get", return_value=Mock()), \
                patch("homeassistant.helpers.entity_registry.async_entries_for_device", return_value=[entry]), \
                patch.object(flow, "async_step_theater", AsyncMock(return_value={"step_id": "theater"})) as theater:
            result = await flow.async_step_review({"entities_dev1": [ENTITY], "disabled_dev1": [],
                                                   "edit_theater_links": True})
        theater.assert_awaited_once()
        self.assertEqual(result, {"step_id": "theater"})
        self.assertEqual(flow._pending_options["entities"], ["light.lamp"])
        self.assertEqual(flow._pending_options["devices"][0]["device_id"], "dev1")

    async def test_review_step_saves_the_power_entity(self):
        flow = MelodiousOptionsFlow()
        flow._picked_devices = ["dev1"]
        flow._picked_entities = ["light.lamp"]
        flow.hass = SimpleNamespace(states=Mock(get=lambda _: SimpleNamespace(
            name="TV", state="on", attributes={"supported_features": 128})))
        device = SimpleNamespace(name_by_user="TV", name="TV", manufacturer=None, model=None)
        entry = SimpleNamespace(entity_id=ENTITY, platform="webostv")
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(options={}, runtime_data=None))), \
                patch("homeassistant.helpers.device_registry.async_get", return_value=SimpleNamespace(
                    async_get=lambda _: device)), \
                patch("homeassistant.helpers.entity_registry.async_get", return_value=Mock()), \
                patch("homeassistant.helpers.entity_registry.async_entries_for_device", return_value=[entry]), \
                patch.object(flow, "async_create_entry", side_effect=lambda **kw: kw):
            result = await flow.async_step_review({"entities_dev1": [ENTITY], "disabled_dev1": [],
                                                   "power_dev1": ENTITY})
        self.assertEqual(result["data"]["devices"][0]["power_entity"], ENTITY)

    async def test_review_step_saves_no_power_entity_when_left_empty(self):
        # Home Assistant validates the submission against the shown form's
        # schema before the step runs; an empty power choice must survive
        # that validation and land as "no explicit power entity".
        flow = MelodiousOptionsFlow()
        flow._picked_devices = ["dev1"]
        flow._picked_entities = ["light.lamp"]
        flow.hass = SimpleNamespace(states=Mock(get=lambda _: SimpleNamespace(
            name="TV", state="on", attributes={"supported_features": 128})))
        device = SimpleNamespace(name_by_user="TV", name="TV", manufacturer=None, model=None)
        entry = SimpleNamespace(entity_id=ENTITY, platform="webostv")
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(options={}, runtime_data=None))), \
                patch("homeassistant.helpers.device_registry.async_get", return_value=SimpleNamespace(
                    async_get=lambda _: device)), \
                patch("homeassistant.helpers.entity_registry.async_get", return_value=Mock()), \
                patch("homeassistant.helpers.entity_registry.async_entries_for_device", return_value=[entry]), \
                patch.object(flow, "async_create_entry", side_effect=lambda **kw: kw):
            form = await flow.async_step_review()
            schema = form["data_schema"]
            for submitted in ("", None):
                validated = schema({"entities_dev1": [ENTITY], "disabled_dev1": [],
                                    "power_dev1": submitted})
                self.assertIsNone(validated["power_dev1"])
            validated = schema({"entities_dev1": [ENTITY], "disabled_dev1": []})
            self.assertIsNone(validated["power_dev1"])
            result = await flow.async_step_review(validated)
        self.assertIsNone(result["data"]["devices"][0]["power_entity"])

    async def test_review_form_drops_a_stale_stored_power_entity(self):
        # A stored power entity that is no longer on the device must not be
        # offered back as the default, or the form cannot open at all.
        flow = MelodiousOptionsFlow()
        flow._picked_devices = ["dev1"]
        flow._picked_entities = []
        flow.hass = SimpleNamespace(states=Mock(get=lambda _: SimpleNamespace(
            name="TV", state="on", attributes={"supported_features": 128})))
        device = SimpleNamespace(name_by_user="TV", name="TV", manufacturer=None, model=None)
        entry = SimpleNamespace(entity_id=ENTITY, platform="webostv")
        saved_options = {"devices": [{
            "device_id": "dev1", "entities": [ENTITY],
            "disabled_commands": [], "power_entity": "light.gone"}]}
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(options=saved_options, runtime_data=None))), \
                patch("homeassistant.helpers.device_registry.async_get", return_value=SimpleNamespace(
                    async_get=lambda _: device)), \
                patch("homeassistant.helpers.entity_registry.async_get", return_value=Mock()), \
                patch("homeassistant.helpers.entity_registry.async_entries_for_device", return_value=[entry]):
            form = await flow.async_step_review()
        markers = {marker.schema: marker for marker in form["data_schema"].schema}
        self.assertIsNone(markers["power_dev1"].default())
        validated = form["data_schema"]({"power_dev1": ""})
        self.assertIsNone(validated["power_dev1"])

    async def test_review_selectors_use_dropdown_mode(self):
        from homeassistant.helpers import selector as ha_selector

        flow = MelodiousOptionsFlow()
        flow._picked_devices = ["dev1"]
        flow._picked_entities = []
        flow.hass = SimpleNamespace(states=Mock(get=lambda _: SimpleNamespace(
            name="TV", state="on", attributes={"supported_features": 128})))
        device = SimpleNamespace(name_by_user="TV", name="TV", manufacturer=None, model=None)
        entry = SimpleNamespace(entity_id=ENTITY, platform="webostv")
        with patch.object(MelodiousOptionsFlow, "config_entry", new_callable=lambda: property(
            lambda _: SimpleNamespace(options={}, runtime_data=None))), \
                patch("homeassistant.helpers.device_registry.async_get", return_value=SimpleNamespace(
                    async_get=lambda _: device)), \
                patch("homeassistant.helpers.entity_registry.async_get", return_value=Mock()), \
                patch("homeassistant.helpers.entity_registry.async_entries_for_device", return_value=[entry]):
            form = await flow.async_step_review()
        fields = {marker.schema: field
                  for marker, field in form["data_schema"].schema.items()}
        for name in ("entities_dev1", "power_dev1", "disabled_dev1"):
            self.assertEqual(fields[name].config["mode"],
                             ha_selector.SelectSelectorMode.DROPDOWN)
        # An in-options power choice still validates as itself.
        validated = form["data_schema"]({"power_dev1": ENTITY})
        self.assertEqual(validated["power_dev1"], ENTITY)
