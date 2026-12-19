"""Runtime tests for screen-remote HA automation support (HA 2026.1.2)."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.melodious import MelodiousRuntime
from custom_components.melodious.const import CONF_AUTOMATION_ENTITIES, CONF_HA_URL, CONF_WEBHOOK_ID


class HaAutomationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tasks = []

        def task(hass, coro, name):
            t = asyncio.create_task(coro)
            self.tasks.append(t)
            return t

        self.entry = SimpleNamespace(
            data={CONF_HA_URL: "http://192.168.1.50:8123", CONF_WEBHOOK_ID: "secret-hook", "host": "192.168.1.2"},
            options={CONF_AUTOMATION_ENTITIES: ["light.kitchen", "switch.desk"]},
            entry_id="auto-test",
            title="Test Hub",
            async_create_background_task=task,
        )
        self.states = {
            "light.kitchen": SimpleNamespace(
                state="on",
                name="Kitchen",
                attributes={"supported_color_modes": ["brightness"], "brightness": 127},
            ),
            "switch.desk": SimpleNamespace(state="off", name="Desk", attributes={}),
        }
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=lambda eid: self.states.get(eid)),
            services=SimpleNamespace(async_call=AsyncMock()),
            bus=Mock(),
            data={},
        )
        with patch("custom_components.melodious.hub_client"), patch("custom_components.melodious.Store"):
            self.runtime = MelodiousRuntime(self.hass, self.entry)
        self.runtime.store.async_save = AsyncMock()
        self.runtime.client = SimpleNamespace(
            device_names=AsyncMock(return_value=set()),
            ha_devices=AsyncMock(return_value=[]),
            features=AsyncMock(return_value={"ha-state", "ha-automation"}),
            commit=AsyncMock(return_value={
                "ok": True,
                "changed": True,
                "automation": {"retained": [{"entity": "light.retained"}]},
            }),
            push_state=AsyncMock(return_value={"ok": True}),
        )
        self.runtime.entities = lambda: []
        self.runtime.groups = lambda: []
        self.runtime._async_refresh_duplicate_state = AsyncMock(return_value=False)

    async def asyncTearDown(self):
        self.runtime._cancel_timer()
        self.runtime._cancel_state_timer()
        for t in self.tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def test_automation_only_push_state_and_webhook_service(self):
        with patch("custom_components.melodious.persistent_notification"), \
                patch("custom_components.melodious.async_call_later", return_value=lambda: None):
            await self.runtime.async_push(force=True)
            self.runtime.client.commit.assert_awaited_once()
            sent_set = self.runtime.client.commit.call_args.args[0]
            self.assertEqual(sent_set["devices"], [])
            self.assertEqual(len(sent_set["automation"]), 2)
            self.assertEqual(self.runtime._allowed_automation, {"light.kitchen", "switch.desk", "light.retained"})

            self.runtime._last_state_push = 0.0
            await self.runtime.async_push_state()
            self.runtime.client.push_state.assert_awaited_once()
            pushed = self.runtime.client.push_state.call_args.args[0]
            self.assertEqual(pushed["automation"]["light.kitchen"], {"on": True, "brightness254": 127})
            self.assertEqual(pushed["automation"]["switch.desk"], {"on": False})
            self.assertEqual(pushed["automation"]["light.retained"], {"available": False})

            self.runtime.run_automation("light.kitchen", {"on": True, "brightness": 127})
            await asyncio.gather(*self.tasks)
            self.hass.services.async_call.assert_awaited_once_with(
                "light", "turn_on", {"entity_id": "light.kitchen", "brightness": 128}, blocking=False
            )
            self.hass.bus.async_fire.assert_called_once()
            self.assertEqual(self.hass.bus.async_fire.call_args.args[0], "melodious.command_received")

            self.hass.services.async_call.reset_mock()
            self.runtime.run_automation("light.not_allowed", {"on": True})
            self.hass.services.async_call.assert_not_awaited()

    async def test_skips_automation_without_hub_feature_flag(self):
        self.runtime.client.features = AsyncMock(return_value={"ha-state"})
        with patch("custom_components.melodious.persistent_notification"):
            await self.runtime.async_push(force=True)
        self.runtime.client.commit.assert_not_awaited()
        self.assertEqual(self.runtime._allowed_automation, set())
