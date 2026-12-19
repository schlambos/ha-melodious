"""The hub's sleep timer as a sensor and two actions, against a fake hub.

A real HubClient talks HTTP to a small aiohttp server that answers like the
hub's /api/sleep-timer, so the requests and the hub's refusals are the real
ones. HA 2026.1.2:

uv run --python 3.13 --with homeassistant==2026.1.2 python -m unittest discover -s tests_ha
"""

import datetime as dt
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from homeassistant.exceptions import HomeAssistantError

from custom_components.melodious import sensor
from custom_components.melodious.catalogue import Catalogue
from custom_components.melodious.coordinator import MelodiousCoordinator
from custom_components.melodious.hub import HubClient, HubError
from custom_components.melodious.sensor import HubSleepTimerSensor

HOST = "hub.example"
NOW = dt.datetime(2026, 12, 19, 22, 0, 0, tzinfo=dt.timezone.utc)


class FakeHub:
    """The hub's sleep timer: one timer for the running activity."""

    def __init__(self):
        self.timer_id = -1
        self.remaining = 0
        self.activity_running = True
        self.calls = []
        self.mode = "ok"  # ok | down | no-route | unknown-state | empty

    def state(self):
        if self.mode == "unknown-state":
            return {"ok": True, "state": "unknown"}
        if self.timer_id == -1 or self.remaining <= 0 or not self.activity_running:
            return {"ok": True, "state": "off"}
        return {"ok": True, "state": "on", "timerId": self.timer_id, "remainingSeconds": self.remaining}

    async def handle(self, request):
        body = await request.json() if request.can_read_body else None
        self.calls.append((request.method, body, request.headers.get("Content-Type")))
        if self.mode == "no-route":
            return web.json_response({"ok": False, "error": "not found"}, status=404)
        if self.mode == "down":
            return web.json_response({"ok": False, "error": "The hub's activity engine isn't answering."}, status=502)
        if request.method == "GET":
            return web.json_response(self.state())
        if not self.activity_running:
            return web.json_response({"ok": False, "error": "Activity is not running."}, status=409)
        if request.method == "DELETE":
            if self.timer_id == -1:
                return web.json_response({"ok": False, "error": "Timer is not set."}, status=409)
            self.timer_id = -1
        else:
            minutes = (body or {}).get("minutes")
            if not isinstance(minutes, int) or not 1 <= minutes <= 240:
                return web.json_response({"ok": False, "error": "body must be a whole number of minutes"}, status=400)
            self.timer_id = 1 if self.timer_id == -1 else self.timer_id + 2
            self.remaining = minutes * 60
        return web.json_response(self.state())


class SleepTimerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = FakeHub()
        app = web.Application()
        app.router.add_route("*", "/api/sleep-timer", self.hub.handle)
        self.server = TestServer(app)
        await self.server.start_server()
        self.session = aiohttp.ClientSession()
        self.client = HubClient(self.session, "127.0.0.1", self.server.port)

    async def asyncTearDown(self):
        await self.session.close()
        await self.server.close()

    def coordinator(self):
        coordinator = SimpleNamespace(
            data=(Catalogue((), ()), "7"),
            client=self.client,
            sleep_timer=None,
            sleep_timer_read_at=NOW,
            last_update_success=True,
            catalogue=Catalogue((), ()),
            activity_id="7",
        )

        def take(answer):
            coordinator.sleep_timer = answer
            coordinator.sleep_timer_read_at = NOW

        coordinator.set_sleep_timer = take
        return coordinator

    def entity(self, coordinator):
        entry = SimpleNamespace(
            entry_id="e1", unique_id=HOST, title="Melodious hub",
            data={"host": HOST, "port": 8080},
        )
        return HubSleepTimerSensor(coordinator, entry)


class HubClientTests(SleepTimerCase):
    async def test_set_sends_json_minutes_and_returns_the_state(self):
        answer = await self.client.set_sleep_timer(30)
        self.assertEqual(answer, {"ok": True, "state": "on", "timerId": 1, "remainingSeconds": 1800})
        method, body, content_type = self.hub.calls[-1]
        self.assertEqual((method, body), ("POST", {"minutes": 30}))
        self.assertIn("application/json", content_type)

    async def test_cancel_is_a_delete_with_a_json_body(self):
        await self.client.set_sleep_timer(30)
        answer = await self.client.cancel_sleep_timer()
        self.assertEqual(answer["state"], "off")
        method, body, content_type = self.hub.calls[-1]
        self.assertEqual(method, "DELETE")
        self.assertIn("application/json", content_type)

    async def test_the_hubs_refusal_is_its_own_words(self):
        self.hub.activity_running = False
        with self.assertRaises(HubError) as raised:
            await self.client.set_sleep_timer(30)
        self.assertEqual(str(raised.exception), "Activity is not running.")

    async def test_a_hub_without_the_route_says_to_update(self):
        self.hub.mode = "no-route"
        with self.assertRaises(HubError) as raised:
            await self.client.sleep_timer()
        self.assertIn("update Melodious on the hub", str(raised.exception))


class SensorTests(SleepTimerCase):
    async def test_a_running_timer_is_its_end_time(self):
        coordinator = self.coordinator()
        coordinator.sleep_timer = await self.client.set_sleep_timer(30)
        entity = self.entity(coordinator)
        self.assertTrue(entity.available)
        self.assertEqual(entity.native_value, NOW + dt.timedelta(minutes=30))
        self.assertEqual(entity.extra_state_attributes, {"running": True})

    async def test_the_end_does_not_move_when_the_sensor_is_read_again(self):
        coordinator = self.coordinator()
        coordinator.sleep_timer = await self.client.set_sleep_timer(30)
        entity = self.entity(coordinator)
        first = entity.native_value
        with patch("homeassistant.util.dt.utcnow", return_value=NOW + dt.timedelta(minutes=10)):
            self.assertEqual(entity.native_value, first)

    async def test_a_new_answer_moves_the_end(self):
        coordinator = self.coordinator()
        coordinator.sleep_timer = await self.client.set_sleep_timer(30)
        entity = self.entity(coordinator)
        coordinator.sleep_timer = await self.client.set_sleep_timer(60)
        coordinator.sleep_timer_read_at = NOW + dt.timedelta(minutes=5)
        self.assertEqual(entity.native_value, NOW + dt.timedelta(minutes=65))

    async def test_no_timer_is_available_with_no_value(self):
        coordinator = self.coordinator()
        coordinator.sleep_timer = await self.client.sleep_timer()
        entity = self.entity(coordinator)
        self.assertTrue(entity.available)
        self.assertIsNone(entity.native_value)
        self.assertEqual(entity.extra_state_attributes, {"running": False})

    async def test_what_the_hub_cannot_say_is_unavailable_never_off(self):
        entity = self.entity(self.coordinator())
        self.assertFalse(entity.available)  # not read yet
        self.hub.mode = "unknown-state"
        coordinator = self.coordinator()
        coordinator.sleep_timer = await self.client.sleep_timer()
        entity = self.entity(coordinator)
        self.assertFalse(entity.available)
        self.assertIsNone(entity.native_value)
        coordinator.sleep_timer = {"ok": True, "state": "garbage"}
        self.assertFalse(self.entity(coordinator).available)
        coordinator.last_update_success = False
        coordinator.sleep_timer = {"ok": True, "state": "off"}
        self.assertFalse(self.entity(coordinator).available)

    async def test_a_timer_with_no_time_left_has_no_value(self):
        coordinator = self.coordinator()
        coordinator.sleep_timer = {"ok": True, "state": "on", "timerId": 3}
        self.assertIsNone(self.entity(coordinator).native_value)
        coordinator.sleep_timer = {"ok": True, "state": "on", "timerId": 3, "remainingSeconds": 0}
        self.assertIsNone(self.entity(coordinator).native_value)


class ActionTests(SleepTimerCase):
    async def test_set_sleeps_the_hub_and_updates_the_sensor(self):
        coordinator = self.coordinator()
        entity = self.entity(coordinator)
        await entity.async_set_sleep_timer(45)
        self.assertEqual(self.hub.calls[-1][:2], ("POST", {"minutes": 45}))
        self.assertEqual(coordinator.sleep_timer["remainingSeconds"], 2700)
        self.assertTrue(entity.available)

    async def test_cancel_turns_it_off(self):
        coordinator = self.coordinator()
        entity = self.entity(coordinator)
        await entity.async_set_sleep_timer(45)
        await entity.async_cancel_sleep_timer()
        self.assertEqual(coordinator.sleep_timer["state"], "off")

    async def test_a_refusal_is_an_error_not_a_state(self):
        self.hub.activity_running = False
        coordinator = self.coordinator()
        entity = self.entity(coordinator)
        with self.assertRaises(HomeAssistantError) as raised:
            await entity.async_set_sleep_timer(30)
        self.assertIn("Activity is not running.", str(raised.exception))
        self.assertIsNone(coordinator.sleep_timer)

    async def test_cancelling_when_none_is_set_is_an_error(self):
        entity = self.entity(self.coordinator())
        with self.assertRaises(HomeAssistantError) as raised:
            await entity.async_cancel_sleep_timer()
        self.assertIn("Timer is not set.", str(raised.exception))

    async def test_an_unreachable_hub_is_an_error(self):
        self.hub.mode = "down"
        entity = self.entity(self.coordinator())
        with self.assertRaises(HomeAssistantError):
            await entity.async_set_sleep_timer(30)

    async def test_the_range_is_one_to_two_forty(self):
        from custom_components.melodious.sensor import SLEEP_TIMER_MAX_MINUTES
        self.assertEqual(SLEEP_TIMER_MAX_MINUTES, 240)


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_unreadable_timer_is_unknown_and_does_not_fail_the_poll(self):
        client = SimpleNamespace(sleep_timer=AsyncMock(side_effect=HubError("down")))
        coordinator = MelodiousCoordinator.__new__(MelodiousCoordinator)
        coordinator.client = client
        coordinator.sleep_timer = {"ok": True, "state": "on", "remainingSeconds": 60}
        coordinator.sleep_timer_read_at = None
        await coordinator._async_read_sleep_timer()
        self.assertIsNone(coordinator.sleep_timer)

    async def test_a_read_timer_is_kept(self):
        answer = {"ok": True, "state": "off"}
        client = SimpleNamespace(sleep_timer=AsyncMock(return_value=answer))
        coordinator = MelodiousCoordinator.__new__(MelodiousCoordinator)
        coordinator.client = client
        coordinator.sleep_timer = None
        coordinator.sleep_timer_read_at = None
        await coordinator._async_read_sleep_timer()
        self.assertEqual(coordinator.sleep_timer, answer)
        self.assertIsNotNone(coordinator.sleep_timer_read_at)


class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_adds_the_sensor_with_the_other_hub_sensors(self):
        entry = SimpleNamespace(
            entry_id="e1", unique_id=HOST, title="Melodious hub",
            data={"host": HOST, "port": 8080}, options={},
            async_on_unload=lambda callback: None,
        )
        coordinator = SimpleNamespace(
            data=(Catalogue((), ()), None), catalogue=Catalogue((), ()),
            activity_id=None, client=SimpleNamespace(), last_update_success=True,
            sleep_timer=None, sleep_timer_read_at=None,
        )
        entry.runtime_data = SimpleNamespace(coordinator=coordinator)
        added = []
        await sensor.async_setup_entry(None, entry, added.extend)
        self.assertEqual(
            [type(e).__name__ for e in added if isinstance(e, HubSleepTimerSensor)],
            ["HubSleepTimerSensor"],
        )
        timer = next(e for e in added if isinstance(e, HubSleepTimerSensor))
        self.assertEqual(timer.unique_id, f"{HOST}_sleep_timer")
        self.assertFalse(timer.available)


if __name__ == "__main__":
    unittest.main()
