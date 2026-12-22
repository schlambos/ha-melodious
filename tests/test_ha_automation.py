"""Unit tests for screen-remote automation mapping in custom_components.melodious.devices."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

DEVICES_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "melodious" / "devices.py"
SPEC = importlib.util.spec_from_file_location("melodious_devices_auto", DEVICES_PATH)
assert SPEC and SPEC.loader
devices = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = devices
SPEC.loader.exec_module(devices)


def _entity(
    entity_id: str,
    name: str = "Lamp",
    state: str = "on",
    available: bool = True,
    **attrs,
):
    return devices.Entity(
        entity_id=entity_id,
        name=name,
        available=available,
        state=state,
        attributes=attrs,
    )


class HaAutomationMappingTests(unittest.TestCase):
    def test_brightness_round_trip_and_bounds(self) -> None:
        self.assertIsNone(devices.brightness_to_254(None))
        self.assertIsNone(devices.brightness_to_254(True))
        self.assertEqual(devices.brightness_to_254(0), 0)
        self.assertEqual(devices.brightness_to_254(1), 1)
        self.assertEqual(devices.brightness_to_254(255), 254)
        mid = devices.brightness_to_254(127)
        self.assertEqual(mid, 127)
        self.assertEqual(devices.brightness_from_254(mid), 128)
        self.assertEqual(devices.brightness_from_254(0), 0)
        self.assertEqual(devices.brightness_from_254(254), 255)
        self.assertEqual(devices.brightness_from_254(999), 255)

    def test_build_automation_list_maps_lights_and_plugs_and_keeps_prev_dim(self) -> None:
        items = [
            _entity("light.kitchen", "Kitchen", supported_color_modes=["brightness"], brightness=127),
            _entity("light.closet", "Closet", supported_color_modes=["onoff"]),
            _entity("switch.desk", "Desk"),
            _entity("input_boolean.guest", "Guest"),
            _entity("climate.living", "HVAC"),
            _entity("light.offline", "Offline", state="unavailable", available=False),
        ]
        prev = [{"entity": "light.offline", "dimLevel": True}]
        built = devices.build_automation_list(items, previous=prev)
        by_id = {d["entity"]: d for d in built}
        self.assertEqual(set(by_id), {"input_boolean.guest", "light.closet", "light.kitchen", "light.offline", "switch.desk"})
        self.assertTrue(by_id["light.kitchen"]["dimLevel"])
        self.assertEqual(by_id["light.kitchen"]["class"], "bulb")
        self.assertFalse(by_id["light.closet"]["dimLevel"])
        self.assertFalse(by_id["switch.desk"]["dimLevel"])
        self.assertEqual(by_id["switch.desk"]["class"], "plug")
        self.assertFalse(by_id["input_boolean.guest"]["dimLevel"])
        self.assertTrue(by_id["light.offline"]["dimLevel"])

    def test_build_automation_state_map_compact_and_honest(self) -> None:
        items = [
            _entity("light.kitchen", "Kitchen", state="on", supported_color_modes=["color_temp", "brightness"], brightness=127),
            _entity("light.dim_off", "Dim Off", state="off", supported_color_modes=["brightness"], brightness=127),
            _entity("light.closet", "Closet", state="on", supported_color_modes=["onoff"]),
            _entity("switch.desk", "Desk", state="off"),
            _entity("input_boolean.guest", "Guest", state="on"),
            _entity("light.down", "Down", state="unavailable", available=False),
            _entity("switch.unk", "Unknown", state="unknown", available=True),
        ]
        snap = devices.build_automation_state_map(items)
        self.assertEqual(snap["light.kitchen"], {"on": True, "brightness254": 127})
        self.assertEqual(snap["light.dim_off"], {"on": False})
        self.assertEqual(snap["light.closet"], {"on": True})
        self.assertEqual(snap["switch.desk"], {"on": False})
        self.assertEqual(snap["input_boolean.guest"], {"on": True})
        self.assertEqual(snap["light.down"], {"available": False})
        self.assertEqual(snap["switch.unk"], {"available": False})

    def test_scale_cap_128_entities(self) -> None:
        items = [
            _entity(f"light.l_{i:03d}", f"L{i}", supported_color_modes=["brightness"], brightness=100)
            for i in range(140)
        ]
        self.assertEqual(len(devices.build_automation_list(items)), 128)
        self.assertEqual(len(devices.build_automation_state_map(items)), 128)

    def test_automation_service_call(self) -> None:
        self.assertEqual(
            devices.automation_service_call("light.kitchen", {"on": True, "brightness": 127}),
            ("light", "turn_on", {"entity_id": "light.kitchen", "brightness": 128}),
        )
        self.assertEqual(
            devices.automation_service_call("light.kitchen", {"brightness": 0}),
            ("light", "turn_off", {"entity_id": "light.kitchen"}),
        )
        self.assertEqual(
            devices.automation_service_call("light.kitchen", {"on": False, "brightness": 200}),
            ("light", "turn_off", {"entity_id": "light.kitchen"}),
        )
        self.assertEqual(
            devices.automation_service_call("switch.desk", {"on": True}),
            ("switch", "turn_on", {"entity_id": "switch.desk"}),
        )
        self.assertEqual(
            devices.automation_service_call("input_boolean.guest", {"on": False}),
            ("input_boolean", "turn_off", {"entity_id": "input_boolean.guest"}),
        )
        self.assertIsNone(devices.automation_service_call("switch.desk", {"brightness": 128}))
        self.assertIsNone(devices.automation_service_call("climate.living", {"on": True}))


if __name__ == "__main__":
    unittest.main()
