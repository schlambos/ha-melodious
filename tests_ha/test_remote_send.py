"""HA runtime tests for remote.send_command by name or ID (#298).

Run inside the HA container (see .github/workflows/tests.yml):

    docker run --rm -v "$PWD:/repo:ro" -w /repo \
        --entrypoint python ghcr.io/home-assistant/home-assistant:2026.1.2 \
        -m unittest discover -s tests_ha -p 'test_remote_send.py'
"""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError

from custom_components.melodious.catalogue import Catalogue
from custom_components.melodious.remote import MelodiousRemote

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "tests/fixtures/hub_activity_config.json").read_text())
LG_ID = "74521691"


def make_remote(client=None):
    cat = Catalogue.from_config(CONFIG)
    coordinator = SimpleNamespace(
        data=(cat, None),
        catalogue=cat,
        activity_id=None,
        client=client or SimpleNamespace(send_command=AsyncMock(return_value={})),
        last_update_success=True,
        async_request_refresh=AsyncMock(),
    )
    entry = SimpleNamespace(entry_id="entry1", unique_id="hub1")
    remote = MelodiousRemote.__new__(MelodiousRemote)
    remote.coordinator = coordinator
    remote._attr_unique_id = "hub1_remote"
    remote._last_activity = None
    return remote


class SendCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_by_id(self):
        remote = make_remote()
        await remote.async_send_command(["InputHdmi1"], device=LG_ID)
        remote.coordinator.client.send_command.assert_awaited_once_with(
            LG_ID, "InputHdmi1"
        )

    async def test_send_by_name(self):
        remote = make_remote()
        await remote.async_send_command(["InputHdmi1"], device="LG TV")
        remote.coordinator.client.send_command.assert_awaited_once_with(
            LG_ID, "InputHdmi1"
        )

    async def test_send_matches_case_insensitively(self):
        remote = make_remote()
        await remote.async_send_command(["inputhdmi1"], device="lg tv")
        remote.coordinator.client.send_command.assert_awaited_once_with(
            LG_ID, "InputHdmi1"
        )

    async def test_unknown_device_raises(self):
        remote = make_remote()
        with self.assertRaises(HomeAssistantError) as ctx:
            await remote.async_send_command(["InputHdmi1"], device="Nope")
        self.assertIn("No device", str(ctx.exception))
        remote.coordinator.client.send_command.assert_not_awaited()

    async def test_missing_device_raises(self):
        remote = make_remote()
        with self.assertRaises(HomeAssistantError) as ctx:
            await remote.async_send_command(["InputHdmi1"])
        self.assertIn("needs a device", str(ctx.exception))

    async def test_unknown_command_raises_and_names_commands(self):
        remote = make_remote()
        with self.assertRaises(HomeAssistantError) as ctx:
            await remote.async_send_command(["InputHdmi5"], device="LG TV")
        self.assertIn("has no command", str(ctx.exception))
        self.assertIn("InputHdmi1", str(ctx.exception))
        remote.coordinator.client.send_command.assert_not_awaited()

    async def test_engine_refusal_raises(self):
        client = SimpleNamespace(
            send_command=AsyncMock(
                return_value={
                    "reply": json.dumps({"code": 566, "msg": "not found"})
                }
            )
        )
        remote = make_remote(client)
        with self.assertRaises(HomeAssistantError) as ctx:
            await remote.async_send_command(["InputHdmi1"], device="LG TV")
        self.assertIn("didn't send", str(ctx.exception))

    async def test_attributes_stay_small_and_list_commands(self):
        remote = make_remote()
        attrs = remote.extra_state_attributes
        self.assertIn("LG TV", attrs["devices"])
        self.assertIn("InputHdmi1", attrs["commands"]["LG TV"])
        self.assertLessEqual(len(json.dumps(attrs["commands"])), 8000)


if __name__ == "__main__":
    unittest.main()
