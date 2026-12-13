"""HA runtime tests for the remote entity's activity list and PowerOff (ha#39).

Cards and dropdowns that read the remote entity (more-info, HomeKit, custom
cards) build their choices from `activity_list` and their selected value
from `current_activity`. PowerOff has to be in the first when it is the
second, and picking it has to turn the hub's activity off.

Run inside the HA container (see .github/workflows/tests.yml):

    docker run --rm -v "$PWD:/repo:ro" -w /repo \
        --entrypoint python ghcr.io/home-assistant/home-assistant:2026.1.2 \
        -m unittest discover -s tests_ha -p 'test_remote_activity.py'
"""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError

from custom_components.melodious.catalogue import POWER_OFF, Catalogue
from custom_components.melodious.mirror import activity_options
from custom_components.melodious.remote import MelodiousRemote

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "tests/fixtures/hub_activity_config.json").read_text())
CATALOGUE = Catalogue.from_config(CONFIG)
FIRST = CATALOGUE.activities[0]


def make_remote(activity_id=None, last_activity=None):
    coordinator = SimpleNamespace(
        data=(CATALOGUE, activity_id),
        catalogue=CATALOGUE,
        activity_id=activity_id,
        client=SimpleNamespace(run_activity=AsyncMock(return_value={})),
        last_update_success=True,
        async_request_refresh=AsyncMock(),
    )
    remote = MelodiousRemote.__new__(MelodiousRemote)
    remote.coordinator = coordinator
    remote._attr_unique_id = "hub1_remote"
    remote._last_activity = last_activity
    return remote


class ActivityListTests(unittest.TestCase):
    def test_list_has_every_activity_and_then_poweroff(self):
        remote = make_remote()
        names = [a.name for a in CATALOGUE.activities]
        self.assertGreaterEqual(len(names), 2)
        self.assertEqual(remote.activity_list, names + [POWER_OFF])

    def test_list_matches_the_activity_select(self):
        # One list for every Melodious entity that picks an activity.
        self.assertEqual(make_remote().activity_list, activity_options(CATALOGUE))

    def test_poweroff_is_listed_once(self):
        self.assertEqual(make_remote().activity_list.count(POWER_OFF), 1)

    def test_the_selected_value_is_always_one_of_the_choices(self):
        # A dropdown whose value isn't among its options shows nothing selected.
        for activity_id in (None, "", "-1", FIRST.id):
            with self.subTest(activity_id=activity_id):
                remote = make_remote(activity_id)
                self.assertIn(remote.current_activity, remote.activity_list)

    def test_state_attributes_carry_the_list_cards_read(self):
        attrs = make_remote().state_attributes
        self.assertEqual(attrs["activity_list"][-1], POWER_OFF)
        self.assertEqual(attrs["current_activity"], POWER_OFF)


class CurrentActivityTests(unittest.TestCase):
    """The built-in Harmony remote reports "PowerOff" when nothing runs."""

    def test_poweroff_when_nothing_is_running(self):
        for activity_id in (None, "", "-1"):
            with self.subTest(activity_id=activity_id):
                remote = make_remote(activity_id)
                self.assertEqual(remote.current_activity, POWER_OFF)
                self.assertFalse(remote.is_on)

    def test_the_running_activity_is_named(self):
        remote = make_remote(FIRST.id)
        self.assertEqual(remote.current_activity, FIRST.name)
        self.assertTrue(remote.is_on)


class SelectPowerOffTests(unittest.IsolatedAsyncioTestCase):
    async def test_picking_poweroff_turns_the_hub_off(self):
        remote = make_remote(FIRST.id)
        await remote.async_turn_on(activity=POWER_OFF)
        remote.coordinator.client.run_activity.assert_awaited_once_with("-1")
        remote.coordinator.async_request_refresh.assert_awaited_once()

    async def test_poweroff_by_id_or_any_case(self):
        # Home Assistant's own Harmony takes "-1" as well as the name.
        for wanted in ("-1", "poweroff", " PowerOff "):
            with self.subTest(wanted=wanted):
                remote = make_remote(FIRST.id)
                await remote.async_turn_on(activity=wanted)
                remote.coordinator.client.run_activity.assert_awaited_once_with("-1")

    async def test_poweroff_is_sent_even_when_the_hub_already_reads_off(self):
        # Same as turn_off: the hub's state can be wrong about the devices.
        remote = make_remote(None)
        await remote.async_turn_on(activity=POWER_OFF)
        remote.coordinator.client.run_activity.assert_awaited_once_with("-1")

    async def test_turn_off_still_runs_the_off_path(self):
        remote = make_remote(FIRST.id)
        await remote.async_turn_off()
        remote.coordinator.client.run_activity.assert_awaited_once_with("-1")

    async def test_a_real_activity_still_starts_by_name_and_by_id(self):
        for wanted in (FIRST.name, FIRST.id):
            with self.subTest(wanted=wanted):
                remote = make_remote(None)
                await remote.async_turn_on(activity=wanted)
                remote.coordinator.client.run_activity.assert_awaited_once_with(FIRST.id)

    async def test_turn_on_without_an_activity_never_picks_poweroff(self):
        remote = make_remote(None)
        await remote.async_turn_on()
        remote.coordinator.client.run_activity.assert_awaited_once_with(FIRST.id)

    async def test_an_unknown_activity_is_still_refused_and_lists_the_choices(self):
        remote = make_remote(None)
        with self.assertRaises(HomeAssistantError) as ctx:
            await remote.async_turn_on(activity="Nope")
        self.assertIn(POWER_OFF, str(ctx.exception))
        remote.coordinator.client.run_activity.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
