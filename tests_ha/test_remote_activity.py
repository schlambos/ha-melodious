"""HA runtime tests for the remote entity's activity list and PowerOff.

Melodious follows Home Assistant's own Harmony remote here. That remote's
`activity_list` is the hub's real activities only: its `HarmonyData.activities`
is "all non-poweroff activity objects", and PowerOff is offered through the
Activity select instead. What the remote does carry for PowerOff is
`current_activity` reading "PowerOff" when nothing runs (and `is_on` false).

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
    def test_activity_list_does_not_contain_poweroff(self):
        # HA's built-in Harmony remote leaves PowerOff out of activity_list
        # (HarmonyData.activities = "all non-poweroff activity objects") and
        # offers it through its select. Melodious keeps that convention: the
        # list is the hub's activities, nothing more.
        remote = make_remote()
        names = [a.name for a in CATALOGUE.activities]
        self.assertGreaterEqual(len(names), 2)
        self.assertEqual(remote.activity_list, names)
        self.assertNotIn(POWER_OFF, remote.activity_list)
        self.assertNotIn(POWER_OFF, remote.state_attributes["activity_list"])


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


class TurnOnOffTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_off_runs_the_off_path(self):
        remote = make_remote(FIRST.id)
        await remote.async_turn_off()
        remote.coordinator.client.run_activity.assert_awaited_once_with("-1")
        remote.coordinator.async_request_refresh.assert_awaited_once()

    async def test_a_real_activity_starts_by_name_and_by_id(self):
        for wanted in (FIRST.name, FIRST.id):
            with self.subTest(wanted=wanted):
                remote = make_remote(None)
                await remote.async_turn_on(activity=wanted)
                remote.coordinator.client.run_activity.assert_awaited_once_with(FIRST.id)

    async def test_turn_on_without_an_activity_never_picks_poweroff(self):
        remote = make_remote(None)
        await remote.async_turn_on()
        remote.coordinator.client.run_activity.assert_awaited_once_with(FIRST.id)

    async def test_an_unknown_activity_is_refused_and_lists_the_choices(self):
        remote = make_remote(None)
        with self.assertRaises(HomeAssistantError) as ctx:
            await remote.async_turn_on(activity="Nope")
        self.assertIn(FIRST.name, str(ctx.exception))
        remote.coordinator.client.run_activity.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
