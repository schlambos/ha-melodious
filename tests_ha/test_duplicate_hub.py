"""Two entries for one hub must not fight over it (duplicate-hub guard).

Run with HA 2026.1.2 / 2026.11.1, Python 3.13 / 3.14:
uv run --python 3.13 --with homeassistant==2026.1.2 python -m unittest discover -s tests_ha
"""

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.melodious import MelodiousRuntime, async_remove_entry
from homeassistant.const import CONF_HOST, CONF_PORT

from custom_components.melodious.const import DOMAIN
from custom_components.melodious.devices import Entity
from custom_components.melodious.hub import HubClient, HubError, fetch_hub_id

ROOT = Path(__file__).resolve().parents[1]
OLD_ID = "424242"


def make_entry(entry_id, title, host, created_at, port=8080, disabled_by=None):
    tasks = []

    def task(hass, coro, name):
        result = asyncio.create_task(coro)
        tasks.append(result)
        return result

    entry = SimpleNamespace(
        entry_id=entry_id,
        title=title,
        data={CONF_HOST: host, CONF_PORT: port,
              "ha_url": "http://ha", "webhook_id": f"hook-{entry_id}"},
        options={},
        created_at=created_at,
        disabled_by=disabled_by,
        async_create_background_task=task,
    )
    entry._tasks = tasks
    return entry


def make_client(hub_id_value):
    return SimpleNamespace(
        hub_id=AsyncMock(return_value=hub_id_value),
        device_names=AsyncMock(return_value=set()),
        ha_devices=AsyncMock(return_value=[]),
        features=AsyncMock(return_value={"ha-devices-v2"}),
        commit=AsyncMock(return_value={
            "changed": True, "added": [], "updated": [], "removed": [], "retained": []}),
        push_state=AsyncMock(return_value={}),
    )


class DuplicateHubTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entries: list = []
        self.clients: dict = {}
        self.hass = SimpleNamespace(
            states=Mock(get=lambda eid: SimpleNamespace(
                state="on", attributes={}, name="TV")),
            services=SimpleNamespace(async_call=AsyncMock()),
            bus=Mock(),
            data={},
            config_entries=SimpleNamespace(
                async_entries=lambda domain=None, **kw: list(self.entries)),
        )
        self._patchers = [
            patch("custom_components.melodious.hub_client",
                  side_effect=lambda hass, data: self.clients[data[CONF_HOST]]),
            patch("custom_components.melodious.Store"),
            patch("custom_components.melodious.persistent_notification"),
            patch("homeassistant.helpers.issue_registry.async_create_issue"),
            patch("homeassistant.helpers.issue_registry.async_delete_issue"),
            # The mocked create never lands in a registry; report the issue
            # present unless a test says the registry lost it.
            patch("homeassistant.helpers.issue_registry.async_get",
                  return_value=SimpleNamespace(async_get_issue=Mock(
                      return_value=SimpleNamespace(active=True)))),
        ]
        self.addCleanup(lambda: [p.stop() for p in reversed(self._patchers)])
        started = [p.start() for p in self._patchers]
        self.create_issue = started[3]
        self.delete_issue = started[4]
        self.get_issue = started[5].return_value.async_get_issue
        # async_remove_entry awaits the Store removal.
        started[1].return_value.async_remove = AsyncMock()

    def _runtime(self, entry, hub_id_value):
        self.clients[entry.data[CONF_HOST]] = make_client(hub_id_value)
        runtime = MelodiousRuntime(self.hass, entry)
        entry.runtime_data = runtime
        runtime.entities = lambda: [Entity("script.goodnight", "Good Night", state="off")]
        runtime.groups = lambda: []
        runtime.schedule_state_push = lambda immediate=False: None
        runtime.store.async_save = AsyncMock()
        return runtime

    def _pair(self, older_hub_id=OLD_ID, younger_hub_id=OLD_ID,
              older_host="192.168.1.50", younger_host="harmony-hub.local"):
        older = make_entry("older1", "Melodious hub 192.168.1.50", older_host,
                           datetime(2025, 1, 1, tzinfo=timezone.utc))
        younger = make_entry("younger1", "Melodious hub harmony-hub.local", younger_host,
                             datetime(2025, 6, 1, tzinfo=timezone.utc))
        self.entries[:] = [older, younger]
        older_rt = self._runtime(older, older_hub_id)
        younger_rt = self._runtime(younger, younger_hub_id)
        return older, younger, older_rt, younger_rt

    async def test_only_the_oldest_entry_pushes_and_a_repair_issue_is_raised(self):
        older, younger, older_rt, younger_rt = self._pair()
        # The younger entry is set up first: load order must not matter.
        with self.assertLogs("custom_components.melodious", level="WARNING") as logs:
            passive = await younger_rt._async_refresh_duplicate_state()
        self.assertTrue(passive)
        self.assertTrue(younger_rt._passive)
        joined = "\n".join(logs.output)
        self.assertIn("same hub", joined)
        self.assertIn("Hub ID", joined)
        self.assertIn(older.title, joined)
        self.assertIn(younger.title, joined)
        self.assertEqual(len([line for line in logs.output if "WARNING" in line]), 1)

        self.create_issue.assert_called_once()
        args, kwargs = self.create_issue.call_args
        self.assertEqual(args[0], self.hass)
        self.assertEqual(args[1], DOMAIN)
        self.assertEqual(args[2], "duplicate_hub_younger1")
        self.assertEqual(kwargs["translation_key"], "duplicate_hub")
        self.assertEqual(kwargs["translation_placeholders"]["active"], older.title)
        self.assertEqual(kwargs["translation_placeholders"]["passive"], younger.title)

        # The passive entry makes no push calls at all.
        await younger_rt.async_push(force=True)
        young_client = self.clients[younger.data[CONF_HOST]]
        young_client.device_names.assert_not_awaited()
        young_client.features.assert_not_awaited()
        young_client.commit.assert_not_awaited()
        young_client.push_state.assert_not_awaited()

        # The oldest entry stays active and pushes normally.
        self.assertFalse(await older_rt._async_refresh_duplicate_state())
        await older_rt.async_push(force=True)
        self.clients[older.data[CONF_HOST]].commit.assert_awaited_once()

    async def test_the_issue_is_re_raised_if_the_registry_lost_it(self):
        # Loading the issue registry replaces its issues with the stored
        # ones, which can drop an issue raised during setup; the passive
        # recheck must put it back.
        _older, _younger, _older_rt, younger_rt = self._pair()
        await younger_rt._async_refresh_duplicate_state()
        self.create_issue.assert_called_once()
        self.get_issue.return_value = None
        await younger_rt._async_refresh_duplicate_state()
        self.assertEqual(self.create_issue.call_count, 2)

    async def test_passive_entry_sends_no_state_and_runs_no_webhook_command(self):
        _older, _younger, _older_rt, younger_rt = self._pair()
        await younger_rt._async_refresh_duplicate_state()
        client = self.clients[_younger.data[CONF_HOST]]

        younger_rt.sent = {"devices": [{
            "entity": "script.goodnight",
            "commands": [{"name": "Good Night", "value": "turn_on"}],
        }]}
        younger_rt.allowed = {"script.goodnight": {"turn_on"}}
        # The pair helper replaced schedule_state_push with a no-op; put the
        # real one back so its passive gate is what is under test.
        from types import MethodType
        younger_rt.schedule_state_push = MethodType(
            MelodiousRuntime.schedule_state_push, younger_rt)
        younger_rt.schedule_state_push(immediate=True)
        await younger_rt.async_push_state()
        client.push_state.assert_not_awaited()
        client.features.assert_not_awaited()
        self.assertEqual(_younger._tasks, [])

        with self.assertLogs("custom_components.melodious", level="WARNING"):
            younger_rt.run("script.goodnight", "turn_on")
        self.hass.services.async_call.assert_not_awaited()
        self.hass.bus.async_fire.assert_not_called()

    async def test_removing_the_active_entry_promotes_the_remaining_one(self):
        older, younger, _older_rt, younger_rt = self._pair()
        await younger_rt._async_refresh_duplicate_state()
        self.assertTrue(younger_rt._passive)
        young_client = self.clients[younger.data[CONF_HOST]]

        # HA drops the entry from the registry before async_remove_entry runs.
        self.entries.remove(older)
        await async_remove_entry(self.hass, older)
        await asyncio.gather(*younger._tasks)

        self.assertFalse(younger_rt._passive)
        young_client.commit.assert_awaited_once()
        placeholders = self.create_issue.call_args.kwargs["translation_placeholders"]
        self.assertEqual(placeholders["passive"], younger.title)

    async def test_the_heartbeat_promotes_a_passive_entry_once_the_duplicate_gone(self):
        # Even if the removal hook is missed, the surviving entry notices
        # on its own within a heartbeat: no restart, no reload.
        older, younger, _older_rt, younger_rt = self._pair()
        await younger_rt._async_refresh_duplicate_state()
        self.assertTrue(younger_rt._passive)
        self.entries.remove(older)
        younger_rt._heartbeat_fired(None)
        await asyncio.gather(*younger._tasks)
        self.assertFalse(younger_rt._passive)
        self.clients[younger.data[CONF_HOST]].commit.assert_awaited_once()
        self.delete_issue.assert_called()

    async def test_removing_the_passive_entry_leaves_the_active_one_alone_and_clears(self):
        older, younger, older_rt, younger_rt = self._pair()
        await younger_rt._async_refresh_duplicate_state()
        self.entries.remove(younger)
        await async_remove_entry(self.hass, younger)
        self.delete_issue.assert_called_once()
        self.assertEqual(self.delete_issue.call_args.args[1:], (DOMAIN, "duplicate_hub_younger1"))
        self.assertFalse(await older_rt._async_refresh_duplicate_state())
        await older_rt.async_push(force=True)
        self.clients[older.data[CONF_HOST]].commit.assert_awaited_once()

    async def test_two_different_hubs_both_stay_active(self):
        older, younger, older_rt, younger_rt = self._pair(
            older_hub_id="111111", younger_hub_id="222222")
        self.assertFalse(await older_rt._async_refresh_duplicate_state())
        self.assertFalse(await younger_rt._async_refresh_duplicate_state())
        await older_rt.async_push(force=True)
        await younger_rt.async_push(force=True)
        self.clients[older.data[CONF_HOST]].commit.assert_awaited_once()
        self.clients[younger.data[CONF_HOST]].commit.assert_awaited_once()
        self.create_issue.assert_not_called()

    async def test_a_hub_without_an_id_falls_back_to_host_and_port(self):
        older, younger, _older_rt, younger_rt = self._pair(
            older_hub_id=None, younger_hub_id=None,
            older_host="http://192.168.1.50/", younger_host="192.168.1.50")
        with self.assertLogs("custom_components.melodious", level="WARNING") as logs:
            self.assertTrue(await younger_rt._async_refresh_duplicate_state())
        self.assertIn("host:port", "\n".join(logs.output))
        await younger_rt.async_push(force=True)
        self.clients[younger.data[CONF_HOST]].commit.assert_not_awaited()

    async def test_a_disabled_older_entry_does_not_block_the_other(self):
        older, younger, _older_rt, younger_rt = self._pair()
        older.disabled_by = "user"
        self.assertFalse(await younger_rt._async_refresh_duplicate_state())
        self.create_issue.assert_not_called()


class ConfigFlowDuplicateHubTests(unittest.IsolatedAsyncioTestCase):
    """Adding a hub that is already set up aborts, matched by Hub ID too."""

    def _flow(self, clients, existing):
        from custom_components.melodious.config_flow import MelodiousConfigFlow
        from homeassistant.data_entry_flow import FlowResultType

        flow = MelodiousConfigFlow()
        flow.hass = SimpleNamespace(config_entries=SimpleNamespace(
            async_entries=lambda domain=None, **kw: list(existing)))
        flow.flow_id = "dup-flow"
        flow.handler = DOMAIN
        flow.context = {"source": "user"}
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        flow.async_create_entry = Mock(
            side_effect=lambda **kw: {"type": FlowResultType.CREATE_ENTRY, **kw})
        flow.async_abort = Mock(
            side_effect=lambda reason=None, **kw: {
                "type": FlowResultType.ABORT, "reason": reason})
        return flow

    def _existing(self, host="192.168.1.50", unique_id="192.168.1.50"):
        return SimpleNamespace(
            entry_id="existing1", title=f"Melodious hub {host}",
            data={CONF_HOST: host, CONF_PORT: 8080}, unique_id=unique_id,
            disabled_by=None)

    def _clients(self, entered_hub_id, existing_hub_id, existing_host="192.168.1.50"):
        entered = SimpleNamespace(
            hub_id=AsyncMock(return_value=entered_hub_id),
            commit=AsyncMock(return_value={}))
        existing_client = SimpleNamespace(
            hub_id=AsyncMock(return_value=existing_hub_id),
            commit=AsyncMock(return_value={}))
        clients = {"10.9.8.7": entered, existing_host: existing_client}
        return clients, entered

    async def _run(self, entered_host, clients, existing):
        flow = self._flow(clients, existing)
        with patch("custom_components.melodious.config_flow.hub_client",
                   side_effect=lambda hass, data: clients[data[CONF_HOST]]):
            return await flow.async_step_user({
                CONF_HOST: entered_host, CONF_PORT: 8080,
                "username": "", "password": "", "ha_url": "http://192.168.1.10:8123"})

    async def test_aborts_by_hub_id_under_a_different_address(self):
        from homeassistant.data_entry_flow import FlowResultType

        clients, entered = self._clients("777001", "777001")
        result = await self._run("10.9.8.7", clients, [self._existing()])
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "already_configured")
        entered.commit.assert_not_awaited()

    async def test_a_new_hub_id_still_creates_the_entry(self):
        from homeassistant.data_entry_flow import FlowResultType

        clients, entered = self._clients("777001", "999999")
        result = await self._run("10.9.8.7", clients, [self._existing()])
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        entered.commit.assert_awaited_once()

    async def test_no_hub_ids_falls_back_to_the_normalised_host_and_port(self):
        from homeassistant.data_entry_flow import FlowResultType

        # A pre-normalisation entry: unique_id is the raw typed address, so
        # only the host:port fallback can catch the match.
        existing = self._existing(host="http://192.168.1.50/",
                                  unique_id="http://192.168.1.50/")
        clients, entered = self._clients(None, None, existing_host="http://192.168.1.50/")
        clients["192.168.1.50"] = entered
        result = await self._run("192.168.1.50", clients, [existing])
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "already_configured")
        entered.commit.assert_not_awaited()


class HubClientIdentityTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, status, body):
        client = HubClient(Mock(), "hub", 8080)
        response = Mock(status=status)
        response.json = AsyncMock(return_value=body)
        response.__aenter__ = AsyncMock(return_value=response)
        response.__aexit__ = AsyncMock(return_value=False)
        client._session.request = Mock(return_value=response)
        return client

    async def test_hub_id_and_features_come_from_the_version_reply(self):
        client = self._client(200, {"hubId": "424242", "features": ["ha-state"]})
        self.assertEqual(await client.hub_id(), "424242")
        self.assertEqual(await client.features(), {"ha-state"})

    async def test_no_hub_id_means_no_identity(self):
        self.assertIsNone(await self._client(200, {"hubId": ""}).hub_id())
        self.assertIsNone(await self._client(200, {}).hub_id())
        old_hub = self._client(404, {})
        self.assertIsNone(await old_hub.hub_id())
        self.assertEqual(await old_hub.features(), set())

    async def test_fetch_hub_id_swallows_client_oddities(self):
        self.assertIsNone(await fetch_hub_id(SimpleNamespace()))
        broken = SimpleNamespace(hub_id=AsyncMock(side_effect=HubError("down")))
        self.assertIsNone(await fetch_hub_id(broken))
        self.assertIsNone(await fetch_hub_id(None))


class EntryOrderTests(unittest.TestCase):
    def test_oldest_first_then_list_order_then_entry_id(self):
        from custom_components.melodious import _entry_order_key

        older = SimpleNamespace(
            entry_id="b-entry", created_at=datetime(2025, 1, 1, tzinfo=timezone.utc))
        younger = SimpleNamespace(
            entry_id="a-entry", created_at=datetime(2025, 6, 1, tzinfo=timezone.utc))
        legacy = SimpleNamespace(entry_id="z-entry", created_at=None)
        ordered = sorted([younger, older, legacy],
                         key=lambda e: _entry_order_key(e, [younger, older, legacy].index(e)))
        self.assertEqual([e.entry_id for e in ordered], ["z-entry", "b-entry", "a-entry"])

    def test_repair_issue_strings_name_both_entries(self):
        seen = []
        for rel in ("custom_components/melodious/strings.json",
                    "custom_components/melodious/translations/en.json"):
            data = json.loads((ROOT / rel).read_text())
            issue = data["issues"]["duplicate_hub"]
            desc = issue["description"]
            self.assertIn("{active}", desc)
            self.assertIn("{passive}", desc)
            for placeholder in ("{active}", "{passive}"):
                self.assertNotIn(f"'{placeholder}'", desc)
                self.assertNotIn(f'"{placeholder}"', desc)
            self.assertIn("Remove one", desc)
            seen.append(issue)
        self.assertEqual(seen[0], seen[1])


if __name__ == "__main__":
    unittest.main()
