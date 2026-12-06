"""Tests for custom_components/melodious/catalogue.py (the hub remote's name rules).

    python3 -m unittest discover -s tests -p 'test_*.py'
"""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("catalogue", ROOT / "custom_components/melodious/catalogue.py")
catalogue = importlib.util.module_from_spec(_spec)
sys.modules["catalogue"] = catalogue
_spec.loader.exec_module(catalogue)

CONFIG = {
    "deviceList": {"DevicesWithFeatures": [
        {"Device": {"Id-": 66690268, "Name": "Google TV"},
         "Commands": [{"Name": "DirectionUp", "TransportType": 1}, {"Name": "Home", "TransportType": 1}]},
        {"Device": {"Id-": 91684109, "Name": "LG webOS TV"},
         "Commands": [{"Name": "PowerOn", "TransportType": 64}, {"Name": "Input HDMI 1", "TransportType": 64}]},
        {"Device": {"Id-": 1, "Name": ""}, "Commands": []},
    ]},
    "activityList": {"Activities": [
        {"Id-": 1878029666, "Name": "Watch TV"},
        {"Id-": 1878030269, "Name": "TV"},
        {"Id-": -1, "Name": "PowerOff"},
    ]},
}


def state(result):
    reply = {"cmd": "harmony.engine?getCurrentActivity", "code": 200, "data": {"result": result}}
    return {"ok": True, "reply": json.dumps(reply) + "\n"}


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalogue.Catalogue.from_config(CONFIG)

    def test_devices_sit_beside_their_commands(self):
        self.assertEqual([d.name for d in self.cat.devices], ["Google TV", "LG webOS TV"])
        self.assertEqual(self.cat.devices[0].commands, ("DirectionUp", "Home"))
        self.assertFalse(self.cat.devices[0].is_ha)
        self.assertTrue(self.cat.devices[1].is_ha)

    def test_poweroff_is_not_an_activity(self):
        self.assertEqual([a.name for a in self.cat.activities], ["Watch TV", "TV"])

    def test_resolution_order(self):
        self.assertEqual(self.cat.device("Google TV").id, "66690268")
        self.assertEqual(self.cat.device(" 91684109 ").name, "LG webOS TV")
        self.assertEqual(self.cat.device("google tv").name, "Google TV")
        self.assertIsNone(self.cat.device("Roku"))
        self.assertEqual(self.cat.activity("TV").id, "1878030269")
        self.assertEqual(self.cat.activity("1878029666").name, "Watch TV")

    def test_commands_keep_the_hubs_spelling(self):
        device = self.cat.device("LG webOS TV")
        self.assertEqual(catalogue.resolve_command(device, "input hdmi 1"), "Input HDMI 1")
        self.assertIsNone(catalogue.resolve_command(device, "DPAD_UP"))

    def test_current_activity(self):
        self.assertEqual(self.cat.activity_name(catalogue.current_activity_id(state("1878030269"))), "TV")
        self.assertEqual(self.cat.activity_name(catalogue.current_activity_id(state("-1"))), "PowerOff")
        self.assertEqual(self.cat.activity_name(catalogue.current_activity_id({"reply": "garbage"})), "PowerOff")

    def test_engine_errors(self):
        refused = json.dumps({"code": 565, "msg": "Device not found for device id:999"})
        self.assertEqual(catalogue.engine_error(refused), "Device not found for device id:999")
        self.assertIsNone(catalogue.engine_error(json.dumps({"code": 200, "msg": "OK"})))
        self.assertIsNone(catalogue.engine_error(""))

    def test_state_version_is_found_through_the_engine_wrapping(self):
        digest = {"cmd": "connect.statedigest?get", "code": 200,
                  "data": {"result": {"stateVersion": 42, "activityId": 7}}}
        reply = json.dumps(digest)
        self.assertEqual(catalogue.extract_state_version(reply), "42")
        # The hub hands the digest over as a JSON string inside the reply.
        self.assertEqual(
            catalogue.extract_state_version(json.dumps({"reply": reply})), "42"
        )
        self.assertEqual(
            catalogue.extract_state_version({"reply": digest}), "42"
        )
        self.assertIsNone(catalogue.extract_state_version(None))
        self.assertIsNone(catalogue.extract_state_version("{}"))
        self.assertIsNone(catalogue.extract_state_version("garbage"))


class AmbiguityTests(unittest.TestCase):
    def test_exact_name_wins_over_a_different_id(self):
        devices = (
            catalogue.HubDevice(id="111", name="94891315", commands=(), is_ha=False),
            catalogue.HubDevice(id="94891315", name="Yamaha", commands=(), is_ha=False),
        )
        note = catalogue.ambiguity_note(devices, "94891315")
        self.assertIn("exact name", note)
        self.assertIn("Yamaha", note)

    def test_no_note_without_ambiguity(self):
        cat = catalogue.Catalogue.from_config(CONFIG)
        self.assertIsNone(catalogue.ambiguity_note(cat.devices, "Google TV"))
        self.assertIsNone(catalogue.ambiguity_note(cat.devices, "66690268"))
        self.assertIsNone(catalogue.ambiguity_note(cat.devices, "Roku"))


class PlanCommandsTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalogue.Catalogue.from_config(CONFIG)

    def test_plans_by_name_id_and_case(self):
        yamaha_like = self.cat.device("LG webOS TV")
        self.assertEqual(
            catalogue.plan_device_commands(yamaha_like, ["Input HDMI 1"]),
            ["Input HDMI 1"],
        )
        self.assertEqual(
            catalogue.plan_device_commands(yamaha_like, ["input hdmi 1"]),
            ["Input HDMI 1"],
        )

    def test_unknown_command_names_the_devices_commands(self):
        device = self.cat.device("LG webOS TV")
        with self.assertRaises(ValueError) as ctx:
            catalogue.plan_device_commands(device, ["InputHdmi5"])
        self.assertIn("Input HDMI 1", str(ctx.exception))
        self.assertIn("has no command", str(ctx.exception))

    def test_empty_commands_raise(self):
        device = self.cat.device("Google TV")
        with self.assertRaises(ValueError):
            catalogue.plan_device_commands(device, [])


class CommandAttributesTests(unittest.TestCase):
    def test_small_catalogue_fits_without_truncation(self):
        cat = catalogue.Catalogue.from_config(CONFIG)
        attrs, truncated = catalogue.device_command_attributes(cat.devices)
        self.assertFalse(truncated)
        self.assertEqual(attrs["Google TV"], ["DirectionUp", "Home"])
        self.assertIn("Input HDMI 1", attrs["LG webOS TV"])

    def test_large_catalogue_truncates_within_budget(self):
        devices = tuple(
            catalogue.HubDevice(
                id=str(i), name=f"Device {i}",
                commands=tuple(f"Command{j}" for j in range(200)),
                is_ha=False,
            )
            for i in range(20)
        )
        attrs, truncated = catalogue.device_command_attributes(
            devices, max_bytes=2000
        )
        self.assertTrue(truncated)
        self.assertLessEqual(len(json.dumps(attrs)), 2000)


if __name__ == "__main__":
    unittest.main()
