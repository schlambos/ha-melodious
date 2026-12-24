"""Tests for custom_components/melodious/devices.py (the integration's pure rules).

devices.py imports nothing from Home Assistant, so it loads straight from
its file here. Run from the repo root:

    python3 -m unittest discover -s tests -p 'test_*.py'
"""

import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("melodious_devices", ROOT / "custom_components/melodious/devices.py")
devices = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = devices
SPEC.loader.exec_module(devices)
Entity = devices.Entity
WEBOS_SPEC = importlib.util.spec_from_file_location("melodious_webos", ROOT / "custom_components/melodious/webos.py")
webos = importlib.util.module_from_spec(WEBOS_SPEC)
WEBOS_SPEC.loader.exec_module(webos)
LG_INPUTS = json.loads((ROOT / "tests/fixtures/lg_external_inputs.json").read_text())
LG_PORTS = webos.parse_inputs(LG_INPUTS)

WEBHOOK = "http://ha.example:8123/api/webhook/abc"
TV_FEATURES = (
    devices.MP_TURN_ON | devices.MP_TURN_OFF | devices.MP_VOLUME_STEP | devices.MP_VOLUME_MUTE
    | devices.MP_PLAY | devices.MP_PAUSE | devices.MP_SELECT_SOURCE
)

# The owner's real LG webOS inventory (HA 2026.1.2): 24381 has no TURN_ON.
LG_FEATURES = 24381
LG_ENTITY = "media_player.lg_webos_tv_oled65c4pua_2"
# The dump's 35 entries; the live TV may report more, so the 37-entry fixture
# below adds two more apps. Only HDMI 1, HDMI 4 and Live TV are inputs.
LG_DUMP_SOURCES = [
    "8 Ball Pool", "Always Ready", "Amazon Alexa", "Apple TV", "Apps",
    "Camera", "Copilot", "Disney+", "HBO Max", "HDMI 1", "HDMI 4",
    "Home Hub", "Hulu", "LG Channels", "LG Gaming Portal", "LG Movies & TV",
    "LG Radio+", "LG Sports Playbook", "LG Travel+", "Live TV", "Media Player",
    "Nakamichi Sound Bar", "Netflix", "Pluto TV", "Prime Video",
    "Room to Room Share", "ShopTime", "Sling TV", "Sports",
    "Switch2 Game Console", "Tubi: Free Movies & TV", "Web Browser",
    "Weekend Games - Song Quiz, Jeopardy! and CoComelon",
    "Who.Where.What?", "YouTube",
]
LG_SOURCES = LG_DUMP_SOURCES + ["Spotify", "Plex"]

# The owner's real Google TV inventory: media_player 153529, remote 4.
GOOGLE_TV_MP_FEATURES = 153529
GOOGLE_TV_REMOTE_FEATURES = 4
GOOGLE_TV_MP = "media_player.box_r_4k_plus"
GOOGLE_TV_REMOTE = "remote.box_r_4k_plus"


def tv(**attributes):
    return Entity("media_player.living_room", "Living Room TV", True, TV_FEATURES,
                  {"source_list": ["HDMI 1", "HDMI 2", "Netflix"], **attributes})


def lg_tv(**attributes):
    return Entity(
        LG_ENTITY, "LG webOS TV OLED65C4PUA", True, LG_FEATURES,
        {"source_list": LG_SOURCES, "sound_output": "external_arc",
         "volume_level": 0.12, "is_volume_muted": False, **attributes},
        platform="webostv",
        webos_inputs=LG_PORTS,
    )


def google_tv(**remote_attributes):
    return [
        Entity(GOOGLE_TV_MP, "Living Room TV", True, GOOGLE_TV_MP_FEATURES,
               {"app_name": "Emby"}, platform="androidtv_remote"),
        Entity(GOOGLE_TV_REMOTE, "Living Room TV", True, GOOGLE_TV_REMOTE_FEATURES,
               {"activity_list": [], "current_activity": "tv.emby.embyatv",
                **remote_attributes}, platform="androidtv_remote"),
    ]


def assert_hub_accepts(test, device_set):
    """The limits codexactivity's CommitHaDevices checks (haSetFrom), in Python."""
    test.assertRegex(device_set["webhook"], r"^http://[\w.\-]+(:\d+)?/[\w\-._~/]*$")
    test.assertLessEqual(len(device_set["devices"]), 64)
    entities, names = set(), set()
    for d in device_set["devices"]:
        test.assertRegex(d["entity"], r"^[a-z0-9_]+\.[a-z0-9_]+$")
        test.assertTrue(0 < len(d["name"].encode("utf-8")) <= 64 and not re.search(r'[\x00-\x1f\x7f"\\]', d["name"]), d["name"])
        test.assertNotIn(d["entity"], entities)
        test.assertNotIn(d["name"].lower(), names)
        entities.add(d["entity"])
        names.add(d["name"].lower())
        commands = {}
        test.assertTrue(0 < len(d["commands"]) <= 128)
        for c in d["commands"]:
            test.assertRegex(c["name"], r"^[A-Za-z0-9][A-Za-z0-9 _.+\-]*$")
            test.assertLessEqual(len(c["name"].encode("utf-8")), 48)
            test.assertTrue(0 < len(c["value"].encode("utf-8")) <= 96 and not re.search(r'[\x00-\x1f\x7f"\\%{}]', c["value"]), c)
            test.assertNotIn(c["name"].lower(), commands)
            commands[c["name"].lower()] = c
        if "power" in d:
            test.assertIn(d["power"]["on"].lower(), commands)
            test.assertIn(d["power"]["off"].lower(), commands)
        test.assertLessEqual(len(d.get("inputs", [])), 32)
        for i in d.get("inputs", []):
            test.assertIn(i["command"].lower(), commands)


class DeviceSetTests(unittest.TestCase):
    def test_media_player(self):
        spec = devices.build_device_set(WEBHOOK, [tv()])["devices"][0]
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "turn_on")
        self.assertEqual(values["VolumeUp"], "volume_up")
        self.assertEqual(values["Mute"], "mute")
        self.assertEqual(values["PlayPause"], "media_play_pause")
        self.assertNotIn("Stop", values, "no STOP feature")
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})
        self.assertEqual(spec["inputs"][0], {"name": "HDMI 1", "command": "Input HDMI 1"})
        self.assertEqual(values["Input Netflix"], "select_source:Netflix")

    def test_sources_the_hub_cant_carry_are_skipped(self):
        sources = ['Say "hi"', "100%", "{x}", "hdmi 1", "HDMI 1", "Pi: Kodi", "X" * 120]
        spec = devices.build_device_set(WEBHOOK, [tv(source_list=sources)])["devices"][0]
        self.assertEqual([i["name"] for i in spec["inputs"]], ["hdmi 1", "Pi: Kodi"])
        self.assertIn("Input Pi Kodi", {c["name"] for c in spec["commands"]})

    def test_input_names_come_from_the_label_and_stay_unique(self):
        spec = devices.build_device_set(WEBHOOK, [tv(source_list=["A/V", "A V", "AV"])])["devices"][0]
        self.assertEqual([i["command"] for i in spec["inputs"]], ["Input AV", "Input A V", "Input AV 2"])

    def test_other_domains(self):
        entities = [
            Entity("light.desk", "Desk", True, 0, {"supported_color_modes": ["brightness"]}),
            Entity("light.strip", "Strip", True, 0, {"supported_color_modes": ["onoff"]}),
            Entity("cover.blind", "Blind", True, devices.COVER_OPEN | devices.COVER_CLOSE, {}),
            Entity("script.movie", "Movie time", True, 0, {}),
            Entity("button.doorbell", "Doorbell", True, 0, {}),
            Entity("climate.hall", "Hall", True, 0, {}),
        ]
        by_entity = {d["entity"]: d for d in devices.build_device_set(WEBHOOK, entities)["devices"]}
        names = lambda e: [c["name"] for c in by_entity[e]["commands"]]  # noqa: E731
        self.assertEqual(names("light.desk"), ["PowerOn", "PowerOff", "PowerToggle", "BrightnessUp", "BrightnessDown"])
        self.assertEqual(names("light.strip"), ["PowerOn", "PowerOff", "PowerToggle"])
        self.assertEqual(names("cover.blind"), ["Open", "Close"])
        self.assertNotIn("power", by_entity["cover.blind"])
        self.assertEqual(names("script.movie"), ["Movie time"])
        self.assertEqual(names("button.doorbell"), ["Doorbell"])
        self.assertNotIn("climate.hall", by_entity, "unsupported domain")

    def test_names_stay_unique_and_clear_of_other_hub_devices(self):
        entities = [
            Entity("switch.a", "Lamp", True), Entity("switch.b", "lamp", True),
            Entity("switch.c", "LG TV", True), Entity("switch.d", 'Bad "name"\\', True),
        ]
        names = [d["name"] for d in devices.build_device_set(WEBHOOK, entities, taken_names={"LG TV"})["devices"]]
        self.assertEqual(names, ["Lamp", "lamp 2", "LG TV (HA)", "Bad name"])

    def test_an_unavailable_entity_keeps_its_device(self):
        first = devices.build_device_set(WEBHOOK, [tv()])
        previous = {d["entity"]: d for d in first["devices"]}
        down = Entity("media_player.living_room", "Living Room TV", False)
        self.assertEqual(devices.build_device_set(WEBHOOK, [down], previous), first)
        self.assertEqual(devices.build_device_set(WEBHOOK, [down])["devices"], [], "nothing to keep yet")

    def test_an_entity_with_no_state_keeps_its_friendly_name(self):
        # Disabled, removed or not yet loaded: entities() can only offer the
        # raw entity id, and the push must not rename the hub device to it.
        first = devices.build_device_set(WEBHOOK, [tv()])
        previous = {d["entity"]: d for d in first["devices"]}
        no_state = Entity("media_player.living_room", "media_player.living_room", False)
        self.assertEqual(devices.build_device_set(WEBHOOK, [no_state], previous), first)

    def test_a_restored_unavailable_entity_keeps_its_friendly_name(self):
        # A restored "unavailable" state carries no friendly name, so its
        # name reads as the entity id; the hub device keeps the old name.
        first = devices.build_device_set(WEBHOOK, [tv()])
        previous = {d["entity"]: d for d in first["devices"]}
        restored = Entity("media_player.living_room", "media_player.living_room",
                          False, 0, {}, state="unavailable")
        self.assertEqual(devices.build_device_set(WEBHOOK, [restored], previous), first)

    def test_a_player_switched_off_keeps_its_inputs(self):
        first = devices.build_device_set(WEBHOOK, [tv()])
        previous = {d["entity"]: d for d in first["devices"]}
        off = tv(source_list=None)
        self.assertEqual(devices.build_device_set(WEBHOOK, [off], previous), first)
        more = devices.build_device_set(WEBHOOK, [tv(source_list=["HDMI 3"])], previous)["devices"][0]
        # A new input goes after the ones already sent (HA#27).
        self.assertEqual([i["name"] for i in more["inputs"]], ["HDMI 1", "HDMI 2", "Netflix", "HDMI 3"])

    def test_every_set_passes_the_hub_rules(self):
        entities = [tv(source_list=[f"Source {n}" for n in range(40)])] + [
            Entity(f"switch.s{n}", f"Switch {n % 3}", True) for n in range(70)
        ]
        device_set = devices.build_device_set(WEBHOOK, entities, taken_names={"Switch 1"})
        self.assertEqual(len(device_set["devices"]), 64)
        self.assertEqual(len(device_set["devices"][0]["inputs"]), 32)
        assert_hub_accepts(self, device_set)

    def test_allowed_values(self):
        allowed = devices.allowed_values(devices.build_device_set(WEBHOOK, [tv()]))
        self.assertIn("select_source:HDMI 2", allowed["media_player.living_room"])

    def test_v1_webostv_keeps_the_legacy_profile(self):
        """An existing entity device must not change when the integration upgrades."""
        spec = devices.build_device_set(WEBHOOK, [lg_tv()])["devices"][0]
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Input Netflix"], "select_source:Netflix")
        self.assertNotIn("App Netflix", values)
        self.assertNotIn("PowerToggle", values)
        self.assertNotIn("DirectionUp", values)
        self.assertNotIn("power", spec, "no TURN_ON, so the legacy pair is absent")


class ServiceCallTests(unittest.TestCase):
    def test_calls(self):
        call = devices.service_call
        self.assertEqual(call("media_player.tv", "volume_up"), ("media_player", "volume_up", {"entity_id": "media_player.tv"}))
        self.assertEqual(call("media_player.tv", "select_source:Pi: Kodi"),
                         ("media_player", "select_source", {"entity_id": "media_player.tv", "source": "Pi: Kodi"}))
        self.assertEqual(call("media_player.tv", "mute", {"is_volume_muted": True})[2]["is_volume_muted"], False)
        self.assertEqual(call("media_player.tv", "mute", {})[2]["is_volume_muted"], True)
        self.assertEqual(call("light.desk", "brightness_down"),
                         ("light", "turn_on", {"entity_id": "light.desk", "brightness_step_pct": -10}))
        self.assertEqual(call("script.movie", "turn_on")[1], "turn_on")

    def test_dimming_a_light_that_is_on_stops_at_one_percent(self):
        # #63: a step that reaches 0 turns the light off, so a light that is
        # on gets the level itself. HA reports an unknown level as None.
        for attributes, pct in (
            ({"brightness": 255}, 90), ({"brightness": 128}, 40), ({"brightness": 28}, 1),
            ({"brightness": 26}, 1), ({"brightness": 3}, 1), ({"brightness": 0}, 1),
            ({"brightness": None}, 1), ({}, 1),
        ):
            with self.subTest(attributes=attributes):
                self.assertEqual(
                    devices.service_call("light.desk", "brightness_down", attributes, state_str="on"),
                    ("light", "turn_on", {"entity_id": "light.desk", "brightness_pct": pct}))

    def test_dimming_a_light_that_is_not_on_keeps_the_step(self):
        for state in ("off", "unknown", "unavailable", None):
            with self.subTest(state=state):
                self.assertEqual(
                    devices.service_call("light.desk", "brightness_down", {"brightness": 128}, state_str=state),
                    ("light", "turn_on", {"entity_id": "light.desk", "brightness_step_pct": -10}))

    def test_other_light_commands_are_unchanged_while_on(self):
        for action, service, data in (
            ("turn_on", "turn_on", {}), ("turn_off", "turn_off", {}), ("toggle", "toggle", {}),
            ("brightness_up", "turn_on", {"brightness_step_pct": 10}),
        ):
            with self.subTest(action=action):
                self.assertEqual(
                    devices.service_call("light.desk", action, {"brightness": 26}, state_str="on"),
                    ("light", service, {"entity_id": "light.desk", **data}))

    def test_anything_else_is_refused(self):
        call = devices.service_call
        self.assertIsNone(call("media_player.tv", "volume_up:5"))
        self.assertIsNone(call("light.desk", "select_source:HDMI 1"))
        self.assertIsNone(call("lock.front", "unlock"))
        self.assertIsNone(call("switch.a", "turn_off_everything"))

    def test_new_action_shapes_route(self):
        call = devices.service_call
        self.assertEqual(
            call("media_player.lg", "button:ENTER", {}, "webostv"),
            ("webostv", "button", {"entity_id": "media_player.lg", "button": "ENTER"}))
        self.assertEqual(
            call("remote.tv", "send_command:DPAD_UP"),
            ("remote", "send_command", {"entity_id": "remote.tv", "command": ["DPAD_UP"]}))
        self.assertEqual(
            call("remote.tv", "turn_on:Netflix"),
            ("remote", "turn_on", {"entity_id": "remote.tv", "activity": "Netflix"}))
        self.assertEqual(
            call("select.avr", "select_option:HDMI 2"),
            ("select", "select_option", {"entity_id": "select.avr", "option": "HDMI 2"}))
        self.assertIsNone(call("remote.tv", "send_command:"))
        self.assertIsNone(call("select.avr", "select_option:"))
        self.assertIsNone(call("media_player.tv", "button:ENTER", {}, None),
                          "button: is a webostv-only action")

    def test_every_command_built_has_a_service(self):
        entities = [
            tv(), Entity("light.desk", "Desk", True, 0, {"supported_color_modes": ["brightness"]}),
            Entity("fan.f", "Fan", True, devices.FAN_SET_SPEED), Entity("scene.s", "S", True),
            Entity("cover.c", "C", True, devices.COVER_OPEN | devices.COVER_CLOSE | devices.COVER_STOP),
            Entity("input_button.b", "B", True), Entity("input_boolean.i", "I", True),
        ]
        for entity, values in devices.allowed_values(devices.build_device_set(WEBHOOK, entities)).items():
            for value in values:
                self.assertIsNotNone(devices.service_call(entity, value), f"{entity} {value}")


def group(device_id="dev1", name="Living Room TV", members=None, **device_kw):
    return devices.DeviceGroup(device_id, name, entities=members or [], **device_kw)


def mp(entity_id="media_player.living_room_tv", features=None, **attrs):
    return Entity(entity_id, "TV", True,
                  features if features is not None else TV_FEATURES,
                  {"source_list": ["HDMI 1"], **attrs})


def merged_spec(members, name="Living Room TV", device_id="dev1", previous=None,
                disabled=None, warnings=None):
    """One merged device from one group; (spec or None, suppressed names)."""
    device_set, suppressed = devices.build_merged_set(
        WEBHOOK, [group(device_id, name, members)], {},
        {device_id: disabled} if disabled else {}, previous or {}, warnings=warnings)
    return (device_set["devices"][0] if device_set["devices"] else None), suppressed


def assert_hub_accepts_v2(test, device_set):
    """The v2 limits codexactivity's haSetFrom checks, in Python."""
    test.assertLessEqual(len(device_set["devices"]), 64)
    keys, names, entities = set(), set(), set()
    for d in device_set["devices"]:
        test.assertRegex(d["key"], r"^[a-z0-9_]+\.[a-z0-9_]+$")
        test.assertLessEqual(len(d["key"]), 128)
        test.assertNotIn(d["key"], keys)
        test.assertNotIn(d["name"].lower(), names)
        test.assertTrue(0 < len(d["name"].encode("utf-8")) <= 64)
        test.assertFalse(re.search(r'[\x00-\x1f\x7f"\\]', d["name"]))
        if "model" in d and d["model"] is not None:
            test.assertTrue(0 < len(d["model"].encode("utf-8")) <= 64, d["model"])
            test.assertFalse(re.search(r'[\x00-\x1f\x7f"\\]', d["model"]), d["model"])
        keys.add(d["key"])
        names.add(d["name"].lower())
        aliases = set()
        for item in d["entities"]:
            test.assertRegex(item["alias"], r"^[a-z0-9_.]+$")
            test.assertNotIn(":", item["alias"])
            test.assertRegex(item["entity"], r"^[a-z0-9_]+\.[a-z0-9_]+$")
            aliases.add(item["alias"])
            test.assertNotIn(item["entity"], entities, "entity in two devices")
            entities.add(item["entity"])
        test.assertTrue(1 <= len(d["entities"]) <= 32)
        test.assertTrue(0 < len(d["commands"]) <= 128)
        seen = set()
        for c in d["commands"]:
            test.assertRegex(c["name"], r"^[A-Za-z0-9][A-Za-z0-9 _.+\-]*$")
            test.assertLessEqual(len(c["name"].encode("utf-8")), 48)
            test.assertNotIn(c["name"].lower(), seen)
            seen.add(c["name"].lower())
            test.assertTrue(0 < len(c["value"].encode("utf-8")) <= 96)
            test.assertFalse(re.search(r'[\x00-\x1f\x7f"\\%{}]', c["value"]))
            alias, sep, action = c["value"].partition(":")
            test.assertTrue(sep and action, c["value"])
            test.assertIn(alias, aliases, c["value"])
        if "power" in d:
            if "toggle" in d["power"]:
                test.assertIn(d["power"]["toggle"].lower(), seen)
            else:
                test.assertIn(d["power"]["on"].lower(), seen)
                test.assertIn(d["power"]["off"].lower(), seen)
                test.assertNotEqual(d["power"]["on"].lower(), d["power"]["off"].lower())
        test.assertLessEqual(len(d.get("inputs", [])), 32)
        input_names = set()
        for i in d.get("inputs", []):
            test.assertTrue(0 < len(i["name"].encode("utf-8")) <= 64, i["name"])
            test.assertIn(i["command"].lower(), seen)
            test.assertNotIn(i["name"].lower(), input_names)
            input_names.add(i["name"].lower())


class MergedSetTests(unittest.TestCase):
    def test_merged_device_prefixes_commands_with_aliases(self):
        g = group(members=[mp(), Entity("remote.living_room_tv", "Remote", True, 0, {})])
        merged, suppressed = devices.build_merged_set(WEBHOOK, [g], {}, {}, {})
        spec = merged["devices"][0]
        self.assertEqual(spec["key"], "media_player.living_room_tv")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "media_player.living_room_tv:turn_on")
        self.assertEqual(values["Mute"], "media_player.living_room_tv:mute")
        # The remote has no Phase-1 profile yet, but it is still in the table.
        self.assertEqual(
            spec["entities"],
            [{"alias": "media_player.living_room_tv", "entity": "media_player.living_room_tv"},
             {"alias": "remote.living_room_tv", "entity": "remote.living_room_tv"}],
        )
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})
        self.assertEqual(suppressed, [])
        assert_hub_accepts_v2(self, merged)

    def test_first_command_wins_each_canonical_name(self):
        g = group(members=[mp("media_player.a"), mp("media_player.z")])
        spec = devices.build_merged_set(WEBHOOK, [g], {}, {}, {})[0]["devices"][0]
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertTrue(values["PowerOn"].startswith("media_player.a:"))
        self.assertEqual(len([c for c in spec["commands"] if c["name"] == "PowerOn"]), 1)

    def test_disabled_commands_stay_off(self):
        g = group(members=[mp()])
        spec = devices.build_merged_set(
            WEBHOOK, [g], {}, {"dev1": {"VolumeUp", "volumeup"}}, {})[0]["devices"][0]
        self.assertNotIn("VolumeUp", [c["name"] for c in spec["commands"]])

    def test_long_entity_ids_get_short_aliases(self):
        long_id = "media_player." + "x" * 90
        g = group(members=[Entity(long_id, "Long", True, TV_FEATURES, {"source_list": []})])
        spec = devices.build_merged_set(WEBHOOK, [g], {}, {}, {})[0]["devices"][0]
        self.assertRegex(spec["entities"][0]["alias"], r"^e[0-9a-f]{8}$")
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_previous_set_by_key_survives(self):
        first, _ = devices.build_merged_set(WEBHOOK, [group(members=[mp()])], {}, {}, {})
        previous = {first["devices"][0]["key"]: first["devices"][0]}
        # Player switched off: same set comes back from the merge.
        off = mp()
        off.available = False
        second, _ = devices.build_merged_set(
            WEBHOOK, [group(members=[off])], {}, {}, previous)
        self.assertEqual(second, {"webhook": WEBHOOK, "devices": [first["devices"][0]]})

    def test_a_group_whose_device_left_the_registry_keeps_its_name(self):
        # With the HA device gone the group carries only its registry id as
        # its name; the merged device keeps the name the hub already has.
        first, _ = devices.build_merged_set(WEBHOOK, [group(members=[mp()])], {}, {}, {})
        spec = first["devices"][0]
        previous = {spec["key"]: spec, "media_player.living_room_tv": spec}
        gone = Entity("media_player.living_room_tv", "media_player.living_room_tv",
                      False, 0, {}, state="unavailable")
        second, _ = devices.build_merged_set(
            WEBHOOK, [group(name="dev1", members=[gone])], {}, {}, previous)
        self.assertEqual(second["devices"][0]["name"], "Living Room TV")
        self.assertEqual(second["devices"][0]["commands"], spec["commands"])

    def test_key_prefers_an_entity_the_hub_already_has(self):
        old_v1 = devices.build_device_set(WEBHOOK, [mp("media_player.living_room_tv")])
        previous = {d["entity"]: d for d in old_v1["devices"]}
        g = group(members=[mp(), Entity("remote.living_room_tv", "Remote", True, 0, {})])
        merged, _ = devices.build_merged_set(WEBHOOK, [g], {}, {}, previous)
        self.assertEqual(merged["devices"][0]["key"], "media_player.living_room_tv")

    def test_cast_twin_is_suppressed(self):
        real = devices.DeviceGroup("d1", "Living Room TV", "SEI", "Box R",
                                   [mp("media_player.box", TV_FEATURES)])
        twin = devices.DeviceGroup("d2", "Living Room TV", "Google Inc.", "Chromecast",
                                   [Entity("media_player.living_room_tv_4", "LR Cast", True,
                                           TV_FEATURES, {})])
        for e in twin.entities:
            e.platform = "cast"
        for e in real.entities:
            e.platform = "androidtv_remote"
        kept, suppressed = devices.suppress_cast_twins([twin, real])
        self.assertEqual(suppressed, ["Living Room TV"])
        self.assertEqual(kept, [real])

    def test_lg_cast_twin_with_a_bracketed_name_is_suppressed(self):
        real = devices.DeviceGroup(
            "lg", "LG webOS TV OLED65C4PUA", "LG", "OLED65C4PUA.DUSQLJR",
            [Entity(LG_ENTITY, "LG", True, LG_FEATURES, {}, platform="webostv")])
        twin = devices.DeviceGroup(
            "lgtwin", "[LG] webOS TV OLED65C4PUA", "LGE", "OLED65C4PUA.DUSQLJR",
            [Entity("media_player.lg_webos_tv_oled65c4pua", "Cast", True, 152449, {},
                    platform="cast")])
        kept, suppressed = devices.suppress_cast_twins([twin, real])
        self.assertEqual(suppressed, ["[LG] webOS TV OLED65C4PUA"])
        self.assertEqual(kept, [real])

    def test_cast_twin_in_another_room_is_kept(self):
        real = devices.DeviceGroup(
            "lr", "Living Room TV", "SEI", "Box R 4K Plus",
            [Entity("media_player.lr", "LR", True, TV_FEATURES, {}, platform="androidtv_remote")])
        other = devices.DeviceGroup(
            "br", "Bedroom TV", "Google Inc.", "Chromecast",
            [Entity("media_player.br", "BR", True, TV_FEATURES, {}, platform="cast")])
        kept, suppressed = devices.suppress_cast_twins([real, other])
        self.assertEqual(suppressed, [])
        self.assertEqual(kept, [real, other])

    def test_cast_without_a_real_device_is_kept(self):
        twin = devices.DeviceGroup("d2", "Lone Cast", "Google Inc.", "Chromecast",
                                   [Entity("media_player.lone", "Lone", True, TV_FEATURES, {})])
        twin.entities[0].platform = "cast"
        kept, suppressed = devices.suppress_cast_twins([twin])
        self.assertEqual((kept, suppressed), ([twin], []))

    def test_resolve_v2_command(self):
        spec = {"entities": [{"alias": "mp", "entity": "media_player.tv"}]}
        self.assertEqual(devices.resolve_v2_command(spec, "mp:turn_on"),
                         ("media_player.tv", "turn_on"))
        self.assertEqual(devices.resolve_v2_command(spec, "mp:select_source:HDMI 1"),
                         ("media_player.tv", "select_source:HDMI 1"))
        self.assertEqual(devices.resolve_v2_command(spec, "mp:send_command:DPAD_UP"),
                         ("media_player.tv", "send_command:DPAD_UP"))
        self.assertIsNone(devices.resolve_v2_command(spec, "nope:turn_on"))
        self.assertIsNone(devices.resolve_v2_command(spec, "turn_on"))

    def test_webostv_button_service_call(self):
        self.assertEqual(
            devices.service_call("media_player.tv", "button:POWER", {}, "webostv"),
            ("webostv", "button", {"entity_id": "media_player.tv", "button": "POWER"}))

    def test_v1_sets_are_byte_identical(self):
        entities = [tv(), Entity("light.desk", "Desk", True, 0,
                                 {"supported_color_modes": ["brightness"]})]
        self.assertEqual(devices.build_device_set(WEBHOOK, entities),
                         {"webhook": WEBHOOK, "devices": [
                             {k: v for k, v in d.items()}
                             for d in devices.build_device_set(WEBHOOK, entities)["devices"]]})
        for d in devices.build_device_set(WEBHOOK, entities)["devices"]:
            self.assertIn("entity", d)
            self.assertNotIn("key", d)
            self.assertNotIn(":", [c["value"] for c in d["commands"]][0])


class LGWebOSTests(unittest.TestCase):
    def test_cec_rename_keeps_port_keys_commands_and_stable_actions(self):
        first, _ = merged_spec([lg_tv(source_list=["Living Room TV", "Netflix"])])
        renamed = lg_tv(source_list=["Renamed box", "Netflix"])
        renamed.webos_inputs = [dict(p, label="Renamed box", cec_name="Renamed box")
                                if p["id"] == "HDMI_1" else p for p in LG_PORTS]
        second, _ = merged_spec([renamed], previous={first["key"]: first})
        self.assertEqual(first["inputs"], second["inputs"])
        self.assertEqual(first["key"], second["key"])
        self.assertEqual(first["commands"], second["commands"])
        values = {c["name"]: c["value"] for c in second["commands"]}
        self.assertNotIn("App Renamed box", values)
        self.assertTrue(values["Input HDMI 1"].endswith(":webos_input:HDMI_1"))

    def test_old_hdmi_and_misclassified_app_values_migrate_without_renaming(self):
        alias = "eabd21a1b"
        old = {"key": LG_ENTITY, "entities": [{"alias": alias, "entity": LG_ENTITY}],
               "commands": [{"name": "Input HDMI 1", "value": f"{alias}:select_source:HDMI 1"},
                            {"name": "App Living Room TV", "value": f"{alias}:select_source:Living Room TV"}],
               "inputs": [{"name": "HDMI 1", "command": "Input HDMI 1"}]}
        spec, _ = merged_spec([lg_tv()], previous={LG_ENTITY: old})
        for name in ("Input HDMI 1", "App Living Room TV"):
            command = next(c for c in spec["commands"] if c["name"] == name)
            self.assertEqual(command["value"], f"{alias}:webos_input:HDMI_1")

    def test_off_at_start_keeps_previous_ports_without_guessing_new_ones(self):
        first, _ = merged_spec([lg_tv()])
        off = lg_tv(source_list=["A CEC name that is not an app"])
        off.webos_inputs = None
        off.state = "off"
        second, _ = merged_spec([off], previous={first["key"]: first})
        self.assertEqual(first, second)
        empty, _ = merged_spec([off])
        self.assertNotIn("inputs", empty)
        self.assertFalse(any(c["name"].startswith("App ") for c in empty["commands"]))

    def test_port_service_action_is_platform_scoped_and_validated(self):
        expected = ("webostv", "command", {"entity_id": LG_ENTITY, "command": "tv/switchInput",
                                           "payload": {"inputId": "HDMI_1"}})
        self.assertEqual(devices.service_call(LG_ENTITY, "webos_input:HDMI_1", platform="webostv"), expected)
        for action in ("webos_input:", "webos_input:HDMI_1:evil", "webos_input:netflix"):
            self.assertIsNone(devices.service_call(LG_ENTITY, action, platform="webostv"))
        self.assertIsNone(devices.service_call(LG_ENTITY, "webos_input:HDMI_1", platform="cast"))

    def test_command_table_from_the_owners_features(self):
        spec, suppressed = merged_spec([lg_tv()], name="LG webOS TV OLED65C4PUA",
                                       device_id="lg")
        self.assertEqual(suppressed, [])
        alias = spec["entities"][0]["alias"]
        # A long app value forces the stable short alias, so every value fits 96.
        self.assertRegex(alias, r"^e[0-9a-f]{8}$")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertNotIn("PowerOn", values, "24381 has no TURN_ON")
        self.assertEqual(values["PowerOff"], f"{alias}:turn_off")
        self.assertEqual(values["PowerToggle"], f"{alias}:button:POWER")
        self.assertEqual(spec["power"], {"toggle": "PowerToggle"})
        self.assertEqual(values["VolumeUp"], f"{alias}:volume_up")
        self.assertEqual(values["VolumeDown"], f"{alias}:volume_down")
        self.assertEqual(values["Mute"], f"{alias}:mute")
        for name in ("Play", "Pause", "PlayPause", "Stop", "SkipForward", "SkipBack"):
            self.assertIn(name, values)
        expected_buttons = {
            "DirectionUp": "UP", "DirectionDown": "DOWN",
            "DirectionLeft": "LEFT", "DirectionRight": "RIGHT",
            "Select": "ENTER", "Back": "BACK", "Home": "HOME", "Menu": "MENU",
            "Guide": "GUIDE", "Info": "INFO", "Exit": "EXIT",
            "Dash": "DASH", "Record": "RECORD",
            "Red": "RED", "Green": "GREEN", "Yellow": "YELLOW", "Blue": "BLUE",
            "ChannelUp": "CHANNELUP", "ChannelDown": "CHANNELDOWN",
        }
        for name, button in expected_buttons.items():
            self.assertEqual(values[name], f"{alias}:button:{button}", name)
        for digit in "0123456789":
            self.assertEqual(values[digit], f"{alias}:button:{digit}")
        self.assertEqual(len(spec["commands"]), 77)
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_input_app_split_for_the_37_entry_source_list(self):
        spec, _ = merged_spec([lg_tv()], name="LG webOS TV OLED65C4PUA", device_id="lg")
        alias = spec["entities"][0]["alias"]
        self.assertEqual([i["name"] for i in spec["inputs"]], ["HDMI 1", "HDMI 2", "HDMI 3", "HDMI 4"])
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Input HDMI 1"], f"{alias}:webos_input:HDMI_1")
        self.assertEqual(values["Input HDMI 4"], f"{alias}:webos_input:HDMI_4")
        self.assertEqual(values["App Live TV"], f"{alias}:select_source:Live TV")
        self.assertNotIn("Input Netflix", values)
        self.assertEqual(values["App Netflix"], f"{alias}:select_source:Netflix")
        apps = [c["name"] for c in spec["commands"] if c["name"].startswith("App ")]
        self.assertEqual(len(apps), 33)
        self.assertEqual(len(spec["inputs"]) + len(apps), 37)

    def test_input_app_split_for_the_dumps_35_entries(self):
        spec, _ = merged_spec([lg_tv(source_list=LG_DUMP_SOURCES)],
                              name="LG webOS TV OLED65C4PUA", device_id="lg")
        self.assertEqual([i["name"] for i in spec["inputs"]], ["HDMI 1", "HDMI 2", "HDMI 3", "HDMI 4"])
        self.assertEqual(
            len([c for c in spec["commands"] if c["name"].startswith("App ")]), 31)

    def test_command_order_for_the_touch_hard_keys(self):
        spec, _ = merged_spec([lg_tv()], name="LG webOS TV OLED65C4PUA", device_id="lg")
        names = [c["name"] for c in spec["commands"]]
        self.assertLess(names.index("Menu"), names.index("Home"))
        self.assertLess(names.index("Back"), names.index("SkipBack"))
        self.assertIn("Select", names)
        self.assertNotIn("Enter", names)
        self.assertLess(names.index("Input HDMI 1"), names.index("App Netflix"))

    def test_both_power_bits_use_discrete_power(self):
        entity = lg_tv()
        entity.supported_features = LG_FEATURES | devices.MP_TURN_ON
        spec, _ = merged_spec([entity], name="LG webOS TV OLED65C4PUA", device_id="lg")
        alias = spec["entities"][0]["alias"]
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], f"{alias}:turn_on")
        self.assertNotIn("PowerToggle", values)
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})

    def test_disabling_power_toggle_drops_the_power_pair(self):
        spec, _ = merged_spec([lg_tv()], name="LG webOS TV OLED65C4PUA",
                              device_id="lg", disabled={"PowerToggle"})
        self.assertNotIn("power", spec)
        self.assertNotIn("PowerToggle", [c["name"] for c in spec["commands"]])

    def test_volume_set_without_step_uses_the_tv_buttons(self):
        entity = lg_tv()
        entity.supported_features = (LG_FEATURES & ~devices.MP_VOLUME_STEP) | devices.MP_VOLUME_SET
        spec, _ = merged_spec([entity], name="LG webOS TV OLED65C4PUA", device_id="lg")
        alias = spec["entities"][0]["alias"]
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["VolumeUp"], f"{alias}:button:VOLUMEUP")
        self.assertEqual(values["VolumeDown"], f"{alias}:button:VOLUMEDOWN")

    def test_v1_previous_commands_migrate_to_v2_aliases(self):
        entity = lg_tv(source_list=["HDMI 1", "Netflix"])
        old = devices.build_device_set(WEBHOOK, [entity])
        previous = {d["entity"]: d for d in old["devices"]}
        spec, _ = merged_spec([entity], name="LG webOS TV OLED65C4PUA",
                              device_id="lg", previous=previous)
        aliases = {i["alias"] for i in spec["entities"]}
        for c in spec["commands"]:
            alias, sep, action = c["value"].partition(":")
            self.assertTrue(sep and action, c)
            self.assertIn(alias, aliases, c)
        values = {c["name"]: c["value"] for c in spec["commands"]}
        alias = spec["entities"][0]["alias"]
        self.assertEqual(values["Input Netflix"], f"{alias}:select_source:Netflix")
        self.assertEqual(values["PowerOff"], f"{alias}:turn_off")
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_v1_previous_long_source_migrates_to_the_short_alias(self):
        entity = lg_tv(source_list=[
            "Weekend Games - Song Quiz, Jeopardy! and CoComelon", "HDMI 1"])
        old = devices.build_device_set(WEBHOOK, [entity])
        previous = {d["entity"]: d for d in old["devices"]}
        spec, _ = merged_spec([entity], name="LG webOS TV OLED65C4PUA",
                              device_id="lg", previous=previous)
        alias = spec["entities"][0]["alias"]
        self.assertRegex(alias, r"^e[0-9a-f]{8}$")
        old_input = next(c for c in spec["commands"]
                         if c["name"].startswith("Input Weekend Games"))
        self.assertTrue(old_input["value"].startswith(f"{alias}:select_source:"))
        self.assertLessEqual(len(old_input["value"]), 96)
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_128_command_trim_keeps_controls_and_reports_apps(self):
        sources = ["HDMI 1", "HDMI 4", "Live TV"] + [f"Streaming {n}" for n in range(200)]
        warnings = []
        spec, _ = merged_spec([lg_tv(source_list=sources)],
                              name="LG webOS TV OLED65C4PUA", device_id="lg",
                              warnings=warnings)
        self.assertEqual(len(spec["commands"]), 128)
        self.assertEqual(len(spec["inputs"]), 4)
        self.assertEqual(
            sum(1 for c in spec["commands"] if c["name"].startswith("App ")), 84)
        self.assertEqual(len(warnings), 1)
        self.assertIn("245 commands", warnings[0])
        self.assertIn("kept 128", warnings[0])
        self.assertIn("117 app commands", warnings[0])
        names = [c["name"] for c in spec["commands"]]
        for name in ("PowerOff", "PowerToggle", "VolumeUp", "DirectionUp",
                     "Select", "Menu", "Home", "Input HDMI 1"):
            self.assertIn(name, names)
        self.assertTrue(spec["commands"][-1]["name"].startswith("App "))
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})


class GoogleTVTests(unittest.TestCase):
    def test_command_table_from_the_owners_features(self):
        spec, suppressed = merged_spec(google_tv(), name="Living Room TV", device_id="gt")
        self.assertEqual(suppressed, [])
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], f"{GOOGLE_TV_MP}:turn_on")
        self.assertEqual(values["PowerOff"], f"{GOOGLE_TV_MP}:turn_off")
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})
        for name in ("VolumeUp", "VolumeDown", "Mute", "Play", "Pause",
                     "PlayPause", "Stop", "SkipForward", "SkipBack"):
            self.assertTrue(values[name].startswith(GOOGLE_TV_MP + ":"), name)
        expected = {
            "DirectionUp": "DPAD_UP", "DirectionDown": "DPAD_DOWN",
            "DirectionLeft": "DPAD_LEFT", "DirectionRight": "DPAD_RIGHT",
            "Select": "DPAD_CENTER", "Back": "BACK", "Menu": "MENU", "Home": "HOME",
            "Dash": "MINUS", "Red": "PROG_RED", "Green": "PROG_GREEN",
            "Yellow": "PROG_YELLOW", "Blue": "PROG_BLUE",
        }
        for name, key in expected.items():
            self.assertEqual(values[name], f"{GOOGLE_TV_REMOTE}:send_command:{key}", name)
        for digit in "0123456789":
            self.assertEqual(values[digit], f"{GOOGLE_TV_REMOTE}:send_command:{digit}")
        self.assertNotIn("Record", values, "no RECORD key in androidtvremote2 0.2.3")
        self.assertNotIn("inputs", spec)
        self.assertFalse([c for c in spec["commands"] if c["name"].startswith("App ")])
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_empty_activity_list_means_no_app_commands(self):
        spec, _ = merged_spec(google_tv(), name="Living Room TV", device_id="gt")
        self.assertFalse([c for c in spec["commands"] if c["name"].startswith("App ")])

    def test_activity_list_becomes_app_commands(self):
        spec, _ = merged_spec(google_tv(activity_list=["Netflix", "YouTube"]),
                              name="Living Room TV", device_id="gt")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["App Netflix"], f"{GOOGLE_TV_REMOTE}:turn_on:Netflix")
        self.assertEqual(values["App YouTube"], f"{GOOGLE_TV_REMOTE}:turn_on:YouTube")
        self.assertEqual([c["name"] for c in spec["commands"]][-1], "App YouTube")

    def test_command_order_for_the_touch_hard_keys(self):
        spec, _ = merged_spec(google_tv(), name="Living Room TV", device_id="gt")
        names = [c["name"] for c in spec["commands"]]
        self.assertLess(names.index("Menu"), names.index("Home"))
        self.assertIn("Select", names)
        self.assertNotIn("Enter", names)

    def test_disabling_power_off_drops_the_power_pair(self):
        spec, _ = merged_spec(google_tv(), name="Living Room TV", device_id="gt",
                              disabled={"PowerOff"})
        self.assertNotIn("power", spec)
        self.assertNotIn("PowerOff", [c["name"] for c in spec["commands"]])


class AndroidTVADBTests(unittest.TestCase):
    def test_adb_key_table_and_deliberate_gaps(self):
        members = [
            Entity("media_player.shield", "Shield", True, TV_FEATURES, {},
                   platform="androidtv"),
            Entity("remote.shield", "Shield", True, 0, {}, platform="androidtv"),
        ]
        spec, _ = merged_spec(members, name="Shield", device_id="adb")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        expected = {
            "DirectionUp": "UP", "DirectionDown": "DOWN",
            "DirectionLeft": "LEFT", "DirectionRight": "RIGHT",
            "Select": "ENTER", "Back": "BACK", "Menu": "MENU", "Home": "HOME",
            "Red": "RED", "Green": "GREEN", "Yellow": "YELLOW", "Blue": "BLUE",
        }
        for name, key in expected.items():
            self.assertEqual(values[name], f"remote.shield:send_command:{key}", name)
        for name in ("0", "Dash", "Record", "Guide", "Info", "Exit",
                     "ChannelUp", "ChannelDown"):
            self.assertNotIn(name, values, f"{name} is not in androidtv.constants.KEYS")
        self.assertEqual(values["PowerOn"], "media_player.shield:turn_on")
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_unknown_remote_platform_gets_power_only_no_guessed_keys(self):
        # An unknown remote's key names are not known; do not guess them.
        # Its turn_on/turn_off services are domain-generic, so power only.
        spec, _ = merged_spec(
            [Entity("remote.harmony", "Harmony", True, 0, {}, platform="harmony")],
            name="Harmony", device_id="h")
        self.assertIsNotNone(spec)
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "remote.harmony:turn_on")
        self.assertEqual(values["PowerOff"], "remote.harmony:turn_off")
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})
        self.assertNotIn("DirectionUp", values)


class SelectTests(unittest.TestCase):
    def test_options_become_inputs(self):
        entity = Entity("select.avr_input", "AVR input", True, 0,
                        {"options": ["HDMI 1", "HDMI 2", "TV", "Phono"]},
                        platform="template")
        spec, _ = merged_spec([entity], name="AVR", device_id="avr")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual([i["name"] for i in spec["inputs"]],
                         ["HDMI 1", "HDMI 2", "TV", "Phono"])
        for option in ("HDMI 1", "HDMI 2", "TV", "Phono"):
            self.assertEqual(values[f"Input {option}"],
                             f"select.avr_input:select_option:{option}")
        self.assertNotIn("power", spec)
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_options_past_the_input_cap_stay_commands(self):
        # Issue #24: the hub allows 32 inputs but 128 commands, so options
        # past the 32nd stay usable as plain commands instead of vanishing.
        options = [f"Scene {n}" for n in range(1, 91)]
        entity = Entity("select.scenes", "Scenes", True, 0,
                        {"options": options}, platform="template")
        spec, _ = merged_spec([entity], name="Scenes", device_id="scenes")
        self.assertEqual([i["name"] for i in spec["inputs"]], options[:32])
        self.assertEqual(
            [c["value"] for c in spec["commands"]],
            [f"select.scenes:select_option:{option}" for option in options],
        )
        for item in spec["inputs"]:
            self.assertIn(item["command"], {c["name"] for c in spec["commands"]})
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_options_stop_at_the_command_cap(self):
        options = [f"Scene {n}" for n in range(1, 201)]
        entity = Entity("select.scenes", "Scenes", True, 0,
                        {"options": options}, platform="template")
        spec, _ = merged_spec([entity], name="Scenes", device_id="scenes")
        self.assertEqual(len(spec["commands"]), devices.MAX_COMMANDS)
        self.assertEqual(len(spec["inputs"]), devices.MAX_INPUTS)
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_sources_past_the_input_cap_stay_commands(self):
        # The legacy media_player source list had the same #24 cap mix-up.
        sources = [f"Source {n}" for n in range(1, 41)]
        entity = mp(source_list=sources)
        device_set = devices.build_device_set(WEBHOOK, [entity], {}, set())
        spec = device_set["devices"][0]
        self.assertEqual([i["name"] for i in spec["inputs"]], sources[:32])
        values = {c["value"] for c in spec["commands"]}
        for source in sources:
            self.assertIn(f"select_source:{source}", values)
        assert_hub_accepts(self, device_set)

    def test_unsafe_options_are_skipped(self):
        entity = Entity("select.avr", "AVR", True, 0,
                        {"options": ['HDMI "1"', "100%", "HDMI 2"]})
        spec, _ = merged_spec([entity], name="AVR", device_id="avr")
        self.assertEqual([i["name"] for i in spec["inputs"]], ["HDMI 2"])

    def test_an_option_with_a_colon_keeps_its_value(self):
        entity = Entity("select.avr", "AVR", True, 0, {"options": ["Input: TV"]})
        spec, _ = merged_spec([entity], name="AVR", device_id="avr")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Input Input TV"], "select.avr:select_option:Input: TV")
        self.assertEqual(devices.service_call("select.avr", "select_option:Input: TV"),
                         ("select", "select_option",
                          {"entity_id": "select.avr", "option": "Input: TV"}))

    def test_accented_options_transliterate_in_commands_and_keep_utf8_labels_and_values(self):
        # Issue #162: "Détente" must become "Input Detente", not "Input Dtente",
        # while keeping the exact UTF-8 input label and select_option value.
        options = ["Détente", "Éclairage", "Ça va", "Cœur", "Œuvre", "Über", "Noël", "Straße", "Łódź"]
        entity = Entity("select.salon_scene", "Salon", True, 0, {"options": options})
        spec, _ = merged_spec([entity], name="Salon", device_id="salon")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        expected = {
            "Détente": "Input Detente",
            "Éclairage": "Input Eclairage",
            "Ça va": "Input Ca va",
            "Cœur": "Input Coeur",
            "Œuvre": "Input Oeuvre",
            "Über": "Input Uber",
            "Noël": "Input Noel",
            "Straße": "Input Strasse",
            "Łódź": "Input Lodz",
        }
        for option, cmd in expected.items():
            self.assertEqual(values.get(cmd), f"select.salon_scene:select_option:{option}", option)
        self.assertEqual([i["name"] for i in spec["inputs"]], options)
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_accented_command_upgrade_keeps_old_stripped_command_name(self):
        # Upgrade path: an existing hub device whose "Détente" option was
        # previously emitted as "Input Dtente" keeps "Input Dtente" alongside
        # the new "Input Detente" so buttons/activities bound to "Input Dtente"
        # do not trigger a hub refusal, and the device key never changes.
        old = {
            "key": "select.salon_scene",
            "name": "Salon",
            "entities": [{"alias": "select.salon_scene", "entity": "select.salon_scene"}],
            "commands": [{"name": "Input Dtente", "value": "select.salon_scene:select_option:Détente"}],
            "inputs": [{"name": "Détente", "command": "Input Dtente"}],
        }
        entity = Entity("select.salon_scene", "Salon", True, 0, {"options": ["Détente"]})
        spec, _ = merged_spec([entity], name="Salon", device_id="salon",
                              previous={"select.salon_scene": old})
        self.assertEqual(spec["key"], "select.salon_scene")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Input Detente"], "select.salon_scene:select_option:Détente")
        self.assertEqual(values["Input Dtente"], "select.salon_scene:select_option:Détente")
        self.assertEqual(spec["inputs"], [{"name": "Détente", "command": "Input Detente"}])
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_ambiguous_accent_upgrade_preserves_existing_name_to_action_mapping(self):
        # Reviewer finding: when both "Détente" and "Detente" existed before
        # transliteration, main mapped "Input Dtente" -> "Détente" and
        # "Input Detente" -> "Detente". Upgrading must NOT reassign
        # "Input Detente" to "Détente".
        old = {
            "key": "select.salon_scene",
            "name": "Salon",
            "entities": [{"alias": "select.salon_scene", "entity": "select.salon_scene"}],
            "commands": [
                {"name": "Input Dtente", "value": "select.salon_scene:select_option:Détente"},
                {"name": "Input Detente", "value": "select.salon_scene:select_option:Detente"},
            ],
            "inputs": [
                {"name": "Détente", "command": "Input Dtente"},
                {"name": "Detente", "command": "Input Detente"},
            ],
        }
        entity = Entity("select.salon_scene", "Salon", True, 0, {"options": ["Détente", "Detente"]})
        spec, _ = merged_spec([entity], name="Salon", device_id="salon",
                              previous={"select.salon_scene": old})
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Input Detente"], "select.salon_scene:select_option:Detente")
        self.assertEqual(values["Input Dtente"], "select.salon_scene:select_option:Détente")
        inputs_by_name = {i["name"]: i["command"] for i in spec["inputs"]}
        self.assertEqual(values[inputs_by_name["Detente"]], "select.salon_scene:select_option:Detente")
        self.assertEqual(values[inputs_by_name["Détente"]], "select.salon_scene:select_option:Détente")
        self.assertEqual(inputs_by_name["Detente"], "Input Detente")
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})
        # Repeat push must be idempotent (no extra suffixed commands created).
        again, _ = merged_spec([entity], name="Salon", device_id="salon",
                               previous={"select.salon_scene": spec})
        self.assertEqual(again["commands"], spec["commands"])
        self.assertEqual(again["inputs"], spec["inputs"])

    def test_ambiguous_accent_upgrade_under_command_cap_preserves_existing_mappings(self):
        # Under the 128-command cap, existing name->value pairs from previous
        # must stay reserved and not be evicted or reassigned by newly
        # transliterated command names.
        alias = "select.salon_scene"
        filler = [{"name": f"Input Slot {i:03d}", "value": f"{alias}:select_option:Slot {i:03d}"}
                  for i in range(devices.MAX_COMMANDS - 2)]
        old = {
            "key": alias,
            "name": "Salon",
            "entities": [{"alias": alias, "entity": alias}],
            "commands": filler + [
                {"name": "Input Dtente", "value": f"{alias}:select_option:Détente"},
                {"name": "Input Detente", "value": f"{alias}:select_option:Detente"},
            ],
            "inputs": [
                {"name": "Détente", "command": "Input Dtente"},
                {"name": "Detente", "command": "Input Detente"},
            ],
        }
        entity = Entity(alias, "Salon", True, 0, {"options": ["Détente", "Detente"]})
        spec, _ = merged_spec([entity], name="Salon", device_id="salon",
                              previous={alias: old})
        self.assertEqual(len(spec["commands"]), devices.MAX_COMMANDS)
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Input Detente"], f"{alias}:select_option:Detente")
        self.assertEqual(values["Input Dtente"], f"{alias}:select_option:Détente")
        inputs_by_name = {i["name"]: i["command"] for i in spec["inputs"]}
        self.assertEqual(values[inputs_by_name["Detente"]], f"{alias}:select_option:Detente")
        self.assertEqual(values[inputs_by_name["Détente"]], f"{alias}:select_option:Détente")
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})


class Utf8LimitsTests(unittest.TestCase):
    def test_clean_label_truncates_by_utf8_bytes_without_splitting_characters(self):
        # 63 ASCII chars + 2-byte "é" is 64 chars but 65 UTF-8 bytes; Lua's
        # haLabel checks #text <= 64 bytes.
        name = "a" * 63 + "é"
        cleaned = devices.clean_label(name)
        self.assertEqual(cleaned, "a" * 63)
        self.assertLessEqual(len(cleaned.encode("utf-8")), 64)
        all_accents = devices.clean_label("é" * 40)
        self.assertEqual(all_accents, "é" * 32)
        self.assertEqual(len(all_accents.encode("utf-8")), 64)

    def test_duplicate_multibyte_names_stay_within_64_utf8_bytes(self):
        base = "Éclairage " + "é" * 30
        entities = [Entity("light.a", base, True), Entity("light.b", base, True)]
        device_set = devices.build_device_set(WEBHOOK, entities)
        assert_hub_accepts(self, device_set)
        self.assertEqual(len({d["name"].lower() for d in device_set["devices"]}), 2)

    def test_multibyte_values_check_utf8_byte_length_and_short_alias(self):
        # An option whose char length with full alias is <= 96 (78 chars) but
        # whose UTF-8 byte length exceeds 96 (107 bytes) must switch to a short
        # alias; an option exceeding 64 UTF-8 bytes (36 chars, 67 bytes) must
        # be skipped instead of triggering a hub 422 on input.name.
        borderline = "Scène " + "é" * 28  # 34 chars, 63 UTF-8 bytes
        too_long = "Scène " + "é" * 30    # 36 chars, 67 UTF-8 bytes (> 64 bytes)
        entity = Entity("select.salon_scene_controller", "Salon", True, 0,
                        {"options": [borderline, too_long]})
        spec, _ = merged_spec([entity], name="Salon", device_id="salon")
        self.assertRegex(spec["entities"][0]["alias"], r"^e[0-9a-f]{8}$")
        values = [c["value"] for c in spec["commands"]]
        self.assertTrue(any(v.endswith(borderline) for v in values))
        self.assertFalse(any(too_long in v for v in values))
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_accented_cast_twin_names_transliterate_cleanly(self):
        # "Télé" alone must fold to one word "tele", not two fragments "t l",
        # so it doesn't falsely match a different room ending in "Télé".
        self.assertEqual(devices._device_name_key("Télé"), "tele")
        self.assertEqual(devices._device_name_key("[LG] Télé Salon"), "tele salon")
        self.assertTrue(devices._same_device_name(
            devices._device_name_key("LG Télé Salon"),
            devices._device_name_key("[LG] Télé Salon"),
        ))


class CastProfileTests(unittest.TestCase):
    def test_cast_sources_are_apps_not_inputs(self):
        entity = Entity("media_player.cast", "Cast", True, TV_FEATURES,
                        {"source_list": ["Netflix", "Spotify"]}, platform="cast")
        spec, _ = merged_spec([entity], name="Cast", device_id="cast")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertNotIn("inputs", spec)
        self.assertEqual(values["App Netflix"], "media_player.cast:select_source:Netflix")
        self.assertEqual(values["App Spotify"], "media_player.cast:select_source:Spotify")


class NewShapeCoverageTests(unittest.TestCase):
    def test_allowed_values_cover_every_new_shape(self):
        groups = [
            group("lg", "LG webOS TV OLED65C4PUA", [lg_tv()]),
            group("gt", "Living Room TV", google_tv()),
            group("avr", "AVR", [Entity("select.avr_input", "AVR input", True, 0,
                                        {"options": ["HDMI 1"]}, platform="template")]),
        ]
        device_set, _ = devices.build_merged_set(WEBHOOK, groups, {}, {}, {})
        allowed = devices.allowed_values(device_set)
        by_key = {d["key"]: d for d in device_set["devices"]}
        lg_alias = by_key[LG_ENTITY]["entities"][0]["alias"]
        gt_remote_alias = next(
            i["alias"] for i in by_key[GOOGLE_TV_MP]["entities"]
            if i["entity"] == GOOGLE_TV_REMOTE)
        avr_alias = by_key["select.avr_input"]["entities"][0]["alias"]
        self.assertIn(f"{lg_alias}:button:POWER", allowed[LG_ENTITY])
        self.assertIn(f"{gt_remote_alias}:send_command:DPAD_UP", allowed[GOOGLE_TV_MP])
        self.assertIn(f"{avr_alias}:select_option:HDMI 1", allowed["select.avr_input"])

    def test_every_v2_command_has_a_service(self):
        members = [lg_tv(), *google_tv(),
                   Entity("select.avr_input", "AVR input", True, 0,
                          {"options": ["HDMI 1"]}, platform="template"),
                   Entity("light.desk", "Desk", True, 0,
                          {"supported_color_modes": ["brightness"]})]
        device_set, _ = devices.build_merged_set(
            WEBHOOK, [group("all", "All", members)], {}, {}, {})
        platforms = {e.entity_id: e.platform for e in members}
        for d in device_set["devices"]:
            table = {i["alias"]: i["entity"] for i in d["entities"]}
            for c in d["commands"]:
                alias, _, action = c["value"].partition(":")
                entity_id = table[alias]
                self.assertIsNotNone(
                    devices.service_call(entity_id, action, {}, platforms.get(entity_id)),
                    f"{entity_id} {action}",
                )

    def test_command_names_are_canonical_not_integration_vocabulary(self):
        members = [lg_tv(), *google_tv()]
        device_set, _ = devices.build_merged_set(
            WEBHOOK, [group("all", "All", members)], {}, {}, {})
        for d in device_set["devices"]:
            for c in d["commands"]:
                self.assertNotRegex(
                    c["name"], r"^(DPAD_|KEYCODE_|send_command|button|select_option|turn_on)")
                self.assertNotIn(c["name"], ("ENTER", "DPAD_CENTER", "KEYCODE_DPAD_CENTER"))


# HA#27: a denonavr receiver reports transport features only on a NET input.
DENON_BASE = (
    devices.MP_TURN_ON | devices.MP_TURN_OFF | devices.MP_VOLUME_STEP | devices.MP_VOLUME_SET
    | devices.MP_VOLUME_MUTE | devices.MP_SELECT_SOURCE
)
DENON_NET = (
    DENON_BASE | devices.MP_PLAY | devices.MP_PAUSE | devices.MP_STOP
    | devices.MP_NEXT_TRACK | devices.MP_PREVIOUS_TRACK | 512  # PLAY_MEDIA
)
DENON_SOURCES = ["Blu-ray", "Bluetooth", "NET", "TV Audio"]


def denon(features, sources=DENON_SOURCES):
    return Entity("media_player.home_theater", "Home Theater", True, features,
                  {"source_list": list(sources)}, platform="denonavr")


def previous_index(sent):
    """The last sent set indexed the way MelodiousRuntime._previous does."""
    previous = {}
    for device in (sent or {}).get("devices", []):
        if device.get("key"):
            previous.setdefault(device["key"], device)
            for item in device.get("entities", []):
                previous.setdefault(item["entity"], device)
        elif device.get("entity"):
            previous.setdefault(device["entity"], device)
    return previous


class StableOrderTests(unittest.TestCase):
    """HA#27: an unchanged device is never re-pushed (each push makes the remote sync)."""

    def pushes(self, states, merged=True, disabled=None):
        sent, count = None, 0
        for entity in states:
            if merged:
                device_set, _ = devices.build_merged_set(
                    WEBHOOK, [group("denon", "Home Theater", [entity])], {},
                    {"denon": disabled} if disabled else {}, previous_index(sent))
            else:
                device_set = devices.build_device_set(WEBHOOK, [entity], previous_index(sent))
            if device_set != sent:
                count += 1
                sent = device_set
        return count, sent

    def test_receiver_input_changes_never_repush(self):
        # The reporter's sequence: TV Audio and NET (HEOS) back and forth.
        for merged in (True, False):
            for first in (DENON_NET, DENON_BASE):
                with self.subTest(merged=merged, first=first):
                    states = [denon(f) for f in (first, DENON_BASE, DENON_NET, DENON_BASE,
                                                 DENON_NET, DENON_BASE)]
                    count, _ = self.pushes(states, merged)
                    # Starting on TV Audio, the first NET adds the transport commands once.
                    self.assertEqual(count, 1 if first == DENON_NET else 2)

    def test_transport_commands_keep_their_first_sent_position(self):
        _, sent = self.pushes([denon(DENON_NET), denon(DENON_BASE)])
        names = [c["name"] for c in sent["devices"][0]["commands"]]
        self.assertEqual(names.index("Play") + 1, names.index("Pause"))
        self.assertLess(names.index("SkipBack"), names.index("Input Blu-ray"))

    def test_source_list_reorder_or_subset_never_repushes(self):
        # A receiver mid-transition can report a shorter or reshuffled source list.
        for merged in (True, False):
            with self.subTest(merged=merged):
                states = [denon(DENON_BASE), denon(DENON_BASE, ["TV Audio", "NET"]),
                          denon(DENON_BASE, list(reversed(DENON_SOURCES))), denon(DENON_BASE)]
                count, sent = self.pushes(states, merged)
                self.assertEqual(count, 1)
                self.assertEqual([i["name"] for i in sent["devices"][0]["inputs"]], DENON_SOURCES)

    def test_merge_keeps_previous_input_order_and_takes_current_values(self):
        previous = {
            "entity": "media_player.amp", "name": "Amp",
            "commands": [{"name": "Input A", "value": "select_source:A"},
                         {"name": "Input B", "value": "select_source:B"},
                         {"name": "Mute", "value": "mute"}],
            "inputs": [{"name": "A", "command": "Input A"}, {"name": "B", "command": "Input B"}],
        }
        current = {
            "entity": "media_player.amp", "name": "Amp",
            "commands": [{"name": "Input C", "value": "select_source:C"},
                         {"name": "Mute", "value": "volume_mute"},
                         {"name": "Input B", "value": "select_source:B"}],
            "inputs": [{"name": "C", "command": "Input C"}, {"name": "B", "command": "Input B"}],
        }
        merged = devices._merge(current, previous)
        self.assertEqual(merged["commands"], [
            {"name": "Input A", "value": "select_source:A"},
            {"name": "Input B", "value": "select_source:B"},
            {"name": "Mute", "value": "volume_mute"},
            {"name": "Input C", "value": "select_source:C"},
        ])
        self.assertEqual([i["name"] for i in merged["inputs"]], ["A", "B", "C"])

    def test_a_new_source_still_pushes_and_is_appended(self):
        for merged in (True, False):
            with self.subTest(merged=merged):
                states = [denon(DENON_NET), denon(DENON_BASE),
                          denon(DENON_BASE, DENON_SOURCES + ["Game"])]
                count, sent = self.pushes(states, merged)
                self.assertEqual(count, 2)
                device = sent["devices"][0]
                self.assertEqual(device["commands"][-1]["name"], "Input Game")
                self.assertEqual(device["inputs"][-1]["name"], "Game")

    def test_a_disabled_command_still_pushes(self):
        _, sent = self.pushes([denon(DENON_NET), denon(DENON_BASE)])
        previous = previous_index(sent)
        device_set, _ = devices.build_merged_set(
            WEBHOOK, [group("denon", "Home Theater", [denon(DENON_BASE)])], {},
            {"denon": {"Play"}}, previous)
        self.assertNotEqual(device_set, sent)
        self.assertNotIn("Play", [c["name"] for c in device_set["devices"][0]["commands"]])


class HubSeedTests(unittest.TestCase):
    def test_commands_are_read_beside_the_device(self):
        config = {"deviceList": {"DevicesWithFeatures": [
            {"Device": {"Name": "Amp", "AutoDetectedDevice": {"Id": "melodious-ha-1"},
                        "Tokens": {"Parameters": [{"Key": "{d}", "Value": "media_player.amp"}]}},
             "Commands": [{"Name": "SkipForward", "Parameters": [{"Key": "{c}", "Value": "media_next_track"}]}]},
            {"Device": {"Name": "IR TV", "AutoDetectedDevice": None}, "Commands": [{"Name": "PowerOn"}]},
        ]}}
        self.assertEqual(devices.hub_ha_devices(config), [{
            "entity": "media_player.amp", "name": "Amp",
            "commands": [{"name": "SkipForward", "value": "media_next_track"}],
        }])


class StateSnapshotTests(unittest.TestCase):
    def test_lg_off_and_unavailable_never_reuse_theater_state(self):
        ent = lg_tv(source="Living Room TV")
        ent.webos_theater = {"active_input": {"id": "HDMI_1", "label": "Living Room TV"},
                             "ports": LG_PORTS, "sound": {"volume": 14, "muted": False}}
        for state in ("off", "standby", "unknown", "unavailable"):
            ent.state = state
            snap = devices.device_state_snapshot(LG_ENTITY, [ent], 1, 2)
            for key in ("theater", "source", "activity", "volume", "muted"):
                self.assertIsNone(snap[key], (state, key))

    def test_links_are_explicit_metadata_not_new_devices_or_power(self):
        ent = lg_tv()
        ent.state = "off"
        groups = [group("lg", "LG", [ent])]
        sent, _ = devices.build_merged_set(WEBHOOK, groups, {}, {}, {})
        links = [{"entity_id": LG_ENTITY, "port_id": "HDMI_2", "hub_device_id": "123"},
                 {"entity_id": "media_player.other", "port_id": "HDMI_2", "hub_device_id": "456"},
                 {"entity_id": LG_ENTITY, "port_id": "unsafe", "hub_device_id": "123"}]
        payload = devices.build_state_payload(groups, [], sent, 1, 2, links)
        self.assertEqual(len(payload["states"]), 1)
        snapshot = payload["states"][0]
        self.assertEqual(snapshot["theater_links"], [{"port": "HDMI_2", "device_id": "123"}])
        self.assertEqual(snapshot["power"], "off")
        self.assertIsNone(snapshot["theater"])

    def test_lg_webos_input_vs_app_and_volume(self):
        ent = lg_tv(source="HDMI 1", volume_level=0.35, is_volume_muted=False)
        ent.state = "on"
        ent.webos_theater = {"active_input": {"id": "HDMI_1", "label": "Living Room TV"},
                             "ports": LG_PORTS, "sound": {"volume": 35, "muted": False}}
        snap = devices.device_state_snapshot(LG_ENTITY, [ent], seq=7, updated=1762500000)
        self.assertEqual(snap, {
            "key": LG_ENTITY,
            "available": True,
            "power": "on",
            "source": "Living Room TV",
            "volume": 0.35,
            "muted": False,
            "playing": "idle",
            "activity": None,
            "seq": 7,
            "updated": 1762500000,
            "entities": {LG_ENTITY: "on"},
            "theater": ent.webos_theater,
        })

        app_ent = lg_tv(source="Netflix", volume_level=0.2, is_volume_muted=True)
        app_ent.state = "playing"
        app_ent.webos_theater = {"active_input": None, "ports": LG_PORTS,
                                 "foreground_app": "netflix", "sound": {"volume": 20, "muted": True}}
        app_snap = devices.device_state_snapshot(
            LG_ENTITY, [app_ent], seq=8, updated=1762500005, aliases={LG_ENTITY: "e12345678"}
        )
        self.assertEqual(app_snap["power"], "on")
        self.assertIsNone(app_snap["source"])
        self.assertEqual(app_snap["activity"], "Netflix")
        self.assertEqual(app_snap["playing"], "playing")
        self.assertEqual(app_snap["muted"], True)
        self.assertEqual(app_snap["entities"], {"e12345678": "playing"})

    def test_google_tv_merged_entities_snapshot(self):
        mp_ent, rem_ent = google_tv()
        mp_ent.state = "playing"
        mp_ent.attributes.update({"volume_level": 0.5, "is_volume_muted": False})
        rem_ent.state = "on"
        snap = devices.device_state_snapshot(
            GOOGLE_TV_MP, [mp_ent, rem_ent], seq=12, updated=1762500010
        )
        self.assertEqual(snap["available"], True)
        self.assertEqual(snap["power"], "on")
        self.assertIsNone(snap["source"])
        self.assertEqual(snap["activity"], "tv.emby.embyatv")
        self.assertEqual(snap["playing"], "playing")
        self.assertEqual(snap["volume"], 0.5)
        self.assertEqual(snap["muted"], False)
        self.assertEqual(
            snap["entities"],
            {GOOGLE_TV_MP: "playing", GOOGLE_TV_REMOTE: "on"},
        )

    def test_standby_maps_to_off_and_idle_paused_map_to_on(self):
        ent = mp()
        ent.state = "standby"
        snap = devices.device_state_snapshot(ent.entity_id, [ent], seq=1, updated=100)
        self.assertEqual(snap["power"], "off")
        self.assertEqual(snap["playing"], "off")

        for active in ("idle", "playing", "paused", "on"):
            ent.state = active
            snap = devices.device_state_snapshot(ent.entity_id, [ent], seq=2, updated=101)
            self.assertEqual(snap["power"], "on")

    def test_unavailable_or_missing_never_invents_off(self):
        down = Entity("media_player.tv", "TV", available=False, state="unavailable",
                      attributes={"source": "HDMI 1", "volume_level": 0.4, "is_volume_muted": False})
        snap = devices.device_state_snapshot("media_player.tv", [down], seq=3, updated=200)
        self.assertEqual(snap["available"], False)
        self.assertEqual(snap["power"], "unknown")
        self.assertEqual(snap["playing"], "unknown")
        self.assertIsNone(snap["source"])
        self.assertIsNone(snap["volume"])
        self.assertIsNone(snap["muted"])
        self.assertIsNone(snap["activity"])
        self.assertEqual(snap["entities"], {"media_player.tv": "unavailable"})

    def test_select_entity_populates_source(self):
        sel = Entity("select.avr_input", "AVR input", available=True, state="HDMI 2",
                     attributes={"options": ["HDMI 1", "HDMI 2"], "current_option": "HDMI 2"})
        snap = devices.device_state_snapshot("select.avr_input", [sel], seq=4, updated=300)
        self.assertEqual(snap["available"], True)
        self.assertEqual(snap["power"], "unknown")
        self.assertEqual(snap["source"], "HDMI 2")

    def test_build_state_payload_batches_merged_and_v1_sets(self):
        lg = lg_tv(source="HDMI 4")
        lg.state = "on"
        lg.webos_theater = {"active_input": {"id": "HDMI_4", "label": "HDMI 4"},
                           "ports": LG_PORTS, "sound": None}
        gt_mp, gt_rem = google_tv()
        gt_mp.state = "off"
        gt_rem.state = "off"
        groups = [
            group("lg", "LG webOS TV OLED65C4PUA", [lg]),
            group("gt", "Living Room TV", [gt_mp, gt_rem]),
        ]
        device_set, _ = devices.build_merged_set(WEBHOOK, groups, {}, {}, {})
        payload = devices.build_state_payload(groups, [], device_set, seq=9, updated=400)
        by_key = {s["key"]: s for s in payload["states"]}
        self.assertEqual(by_key[LG_ENTITY]["power"], "on")
        self.assertEqual(by_key[LG_ENTITY]["source"], "HDMI 4")
        self.assertEqual(by_key[GOOGLE_TV_MP]["power"], "off")
        self.assertEqual(by_key[GOOGLE_TV_MP]["playing"], "off")
        self.assertEqual(by_key[GOOGLE_TV_MP]["seq"], 9)


class StableAliasTests(unittest.TestCase):
    def test_a_tv_that_is_off_keeps_its_short_alias(self):
        long_app = "Weekend Games - Song Quiz, Jeopardy! and CoComelon"
        def lg(sources):
            entity = Entity("media_player.lg_webos_tv_oled65c4pua_2", "LG", True, 24509,
                            {"source_list": sources}, platform="webostv", webos_inputs=LG_PORTS)
            return devices.DeviceGroup("lg", "LG TV", "LG", "OLED", [entity])
        on = devices.merge_device(lg(["HDMI 1", long_app]), key="media_player.lg_webos_tv_oled65c4pua_2")
        alias = on["entities"][0]["alias"]
        self.assertTrue(alias.startswith("e"), alias)
        off = devices.merge_device(lg([]), key="media_player.lg_webos_tv_oled65c4pua_2", previous=on)
        self.assertEqual(off["entities"][0]["alias"], alias)
        values = {c["name"]: c["value"] for c in off["commands"]}
        self.assertIn(long_app, values["App Weekend Games - Song Quiz Jeopardy and C"])
        self.assertTrue(all(len(v) <= devices.MAX_VALUE for v in values.values()))


class SkipReasonTests(unittest.TestCase):
    """Phase 4b (§5.5): skip a service call only when fresh state already matches."""

    def skip(self, action, state="on", available=True, attributes=None, theater=None):
        return devices.skip_reason(action, state, available, attributes, theater)

    def test_turn_on_skips_when_already_on(self):
        for state in ("on", "playing", "idle", "paused"):
            self.assertIsNotNone(self.skip("turn_on", state), state)

    def test_turn_on_runs_when_off_or_unknown(self):
        for state, available in (("off", True), ("standby", True), ("unavailable", False),
                                 ("unknown", True), (None, False)):
            self.assertIsNone(self.skip("turn_on", state, available), (state, available))

    def test_toggles_and_power_off_never_skip(self):
        for action in ("toggle", "button:POWER", "turn_off"):
            self.assertIsNone(self.skip(action, "on"), action)
            self.assertIsNone(self.skip(action, "off"), action)

    def test_app_launch_turn_on_never_skips(self):
        self.assertIsNone(self.skip("turn_on:Netflix", "on"))

    def test_webos_input_skips_only_on_the_same_fresh_port(self):
        theater = {"active_input": {"id": "HDMI_1", "label": "HDMI 1"}}
        self.assertIsNotNone(self.skip("webos_input:HDMI_1", "on", theater=theater))
        self.assertIsNone(self.skip("webos_input:HDMI_2", "on", theater=theater))
        self.assertIsNone(self.skip("webos_input:HDMI_1", "on", theater=None))
        self.assertIsNone(self.skip("webos_input:HDMI_1", "off", theater=theater))
        self.assertIsNone(self.skip("webos_input:HDMI_1", "unavailable", False, theater=theater))

    def test_select_source_skips_only_when_on_that_source(self):
        attrs = {"source": "HDMI 1"}
        self.assertIsNotNone(self.skip("select_source:HDMI 1", "on", attributes=attrs))
        self.assertIsNone(self.skip("select_source:HDMI 2", "on", attributes=attrs))
        self.assertIsNone(self.skip("select_source:HDMI 1", "off", attributes=attrs))
        self.assertIsNone(self.skip("select_source:HDMI 1", "on", attributes={}))

    def test_select_option_skips_only_when_already_selected(self):
        self.assertIsNotNone(self.skip("select_option:TV", "TV"))
        self.assertIsNone(self.skip("select_option:TV", "ARC"))
        self.assertIsNone(self.skip("select_option:TV", "TV", available=False))


class FriendlyCommandNameTests(unittest.TestCase):
    """HA#32: one-action buttons are named by their friendly name."""

    def test_two_template_buttons_on_one_device_are_distinctly_named(self):
        vs = Entity("media_player.sonos", "Sonos", True, TV_FEATURES,
                    {"source_list": []}, platform="sonos")
        members = [
            vs,
            Entity("button.sonos_bass", "Sonos Bass Boost", True, 0, {},
                   command_name="Bass Boost"),
            Entity("button.sonos_volume", "Sonos Volume Up", True, 0, {},
                   command_name="Volume Up"),
        ]
        spec, _ = merged_spec(members, name="Sonos", device_id="sonos")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Bass Boost"], "button.sonos_bass:press")
        self.assertEqual(values["Volume Up"], "button.sonos_volume:press")
        self.assertNotIn("Press", values)
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_device_name_prefix_is_stripped_from_friendly_name(self):
        vs = Entity("media_player.sonos", "Sonos", True, TV_FEATURES,
                    {"source_list": []}, platform="sonos")
        member = Entity("button.sonos_bass", "Sonos Bass Boost", True)
        spec, _ = merged_spec([vs, member], name="Sonos", device_id="sonos")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertIn("Bass Boost", values)
        self.assertNotIn("Sonos Bass Boost", values)

    def test_colliding_friendly_names_are_suffixed_deterministically(self):
        members = [
            Entity("button.a_boost", "Boost", True, 0, {}, command_name="Boost"),
            Entity("button.b_boost", "Boost", True, 0, {}, command_name="Boost"),
        ]
        spec, _ = merged_spec(members, name="Sonos", device_id="sonos")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Boost"], "button.a_boost:press")
        self.assertEqual(values["Boost 2"], "button.b_boost:press")
        previous = {spec["key"]: spec}
        again, _ = merged_spec(members, name="Sonos", device_id="sonos", previous=previous)
        self.assertEqual(again, spec)

    def test_script_and_scene_use_friendly_names(self):
        members = [
            Entity("script.good_night", "Good Night", True),
            Entity("scene.movie_time", "Movie Time", True),
        ]
        spec, _ = merged_spec(members, name="Sonos", device_id="sonos")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Good Night"], "script.good_night:turn_on")
        self.assertEqual(values["Movie Time"], "scene.movie_time:turn_on")

    def test_empty_name_falls_back_to_the_entity_object_name(self):
        member = Entity("button.night_mode", "button.night_mode", True)
        spec, _ = merged_spec([member], name="Sonos", device_id="sonos")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertIn("night mode", {k.lower() for k in values})

    def test_existing_press_name_is_kept_not_renamed(self):
        member = Entity("button.doorbell", "Doorbell", True)
        prev_spec = {
            "key": "button.doorbell", "name": "Sonos",
            "entities": [{"alias": "button.doorbell", "entity": "button.doorbell"}],
            "commands": [{"name": "Press", "value": "button.doorbell:press"}],
        }
        spec, _ = merged_spec([member], name="Sonos", device_id="sonos",
                              previous={"button.doorbell": prev_spec})
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["Press"], "button.doorbell:press")
        self.assertEqual(values["Doorbell"], "button.doorbell:press")


class PowerPriorityTests(unittest.TestCase):
    """HA#31: media_player, then remote, then a sole switch/light."""

    def philips(self):
        return [
            Entity("light.tv_ambilight", "Philips TV Ambilight", True, 0,
                   {"supported_color_modes": ["xy"]}, platform="philips_js"),
            Entity("media_player.philips_tv", "Philips TV", True, TV_FEATURES,
                   {"source_list": []}, platform="philips_js"),
            Entity("remote.philips_tv", "Philips TV", True, 0, {},
                   platform="philips_js"),
            Entity("switch.tv_ambilight_hue", "Philips TV Ambilight Hue", True, 0, {},
                   platform="philips_js"),
        ]

    def test_philips_like_device_chooses_the_media_player(self):
        spec, _ = merged_spec(self.philips(), name="Philips TV", device_id="philips")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "media_player.philips_tv:turn_on")
        self.assertEqual(values["PowerOff"], "media_player.philips_tv:turn_off")
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})

    def test_remote_wins_over_ambilight_when_there_is_no_media_player(self):
        members = [
            Entity("light.tv_ambilight", "Philips TV Ambilight", True, 0,
                   {"supported_color_modes": ["xy"]}, platform="philips_js"),
            Entity("remote.philips_tv", "Philips TV", True, 0, {},
                   platform="philips_js"),
        ]
        spec, _ = merged_spec(members, name="Philips TV", device_id="philips")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "remote.philips_tv:turn_on")

    def test_a_lone_switch_still_provides_power(self):
        spec, _ = merged_spec([Entity("switch.lamp", "Lamp", True)],
                              name="Lamp", device_id="lamp")
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "switch.lamp:turn_on")
        self.assertEqual(spec["power"], {"on": "PowerOn", "off": "PowerOff"})

    def test_user_override_picks_the_ambilight(self):
        device_set, _ = devices.build_merged_set(
            WEBHOOK, [group("philips", "Philips TV", self.philips())], {}, {}, {},
            power_entities={"philips": "light.tv_ambilight"})
        spec = device_set["devices"][0]
        values = {c["name"]: c["value"] for c in spec["commands"]}
        self.assertEqual(values["PowerOn"], "light.tv_ambilight:turn_on")
        self.assertEqual(values["PowerOff"], "light.tv_ambilight:turn_off")
        assert_hub_accepts_v2(self, {"webhook": WEBHOOK, "devices": [spec]})


class WebOSRestartTests(unittest.TestCase):
    """HA#29: an off/unavailable LG webOS TV must keep its last inputs."""

    def test_off_or_unavailable_lg_never_repushes_without_its_inputs(self):
        first, _ = merged_spec([lg_tv(source_list=["Living Room TV", "Netflix"])],
                               name="LG webOS TV OLED65C4PUA", device_id="lg")
        previous = {first["key"]: first}
        variants = []
        for state, available, sources in (("off", True, []), ("off", True, None),
                                          ("unavailable", False, [])):
            entity = lg_tv(source_list=sources)
            entity.state = state
            entity.available = available
            entity.webos_inputs = None
            variants.append(entity)
        for entity in variants:
            with self.subTest(state=entity.state, available=entity.available):
                second, _ = merged_spec([entity], name="LG webOS TV OLED65C4PUA",
                                        device_id="lg", previous=previous)
                self.assertEqual(second, first)

    def test_v1_off_player_keeps_its_inputs(self):
        first = devices.build_device_set(WEBHOOK, [tv()])
        previous = {d["entity"]: d for d in first["devices"]}
        off = tv(source_list=None)
        self.assertEqual(devices.build_device_set(WEBHOOK, [off], previous), first)


if __name__ == "__main__":
    unittest.main()
