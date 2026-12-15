"""Fresh-install config flow tests (issue #23).

uv run --python 3.13 --with homeassistant==2026.1.2 python -m unittest discover -s tests_ha
"""

import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import config_entries, loader
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
from homeassistant.helpers import frame

from custom_components.melodious import MelodiousRuntime
from custom_components.melodious.config_flow import MelodiousConfigFlow
from custom_components.melodious.const import (
    CONF_ENTITIES,
    CONF_HA_URL,
    CONF_WEBHOOK_ID,
    DEFAULT_PORT,
    DOMAIN,
)
from custom_components.melodious.devices import Entity, build_device_set
from custom_components.melodious.hub import HubError, HubRefused

ROOT = Path(__file__).resolve().parents[1]

USER_INPUT = {
    "host": "192.168.1.50",
    "port": 8080,
    "username": "",
    "password": "",
    "ha_url": "http://192.168.1.10:8123",
}


def make_flow(commit_side_effect=None, commit_result=None):
    flow = MelodiousConfigFlow()
    flow.hass = SimpleNamespace()
    flow.flow_id = "fresh-install"
    flow.handler = DOMAIN
    flow.context = {"source": "user"}
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = Mock()
    client = SimpleNamespace(
        commit=AsyncMock(return_value=commit_result or {}, side_effect=commit_side_effect)
    )
    created = {}

    def create_entry(**kwargs):
        created.update(kwargs)
        return {"type": FlowResultType.CREATE_ENTRY, **kwargs}

    flow.async_create_entry = Mock(side_effect=create_entry)
    return flow, client, created


class FreshInstallFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_render_shows_the_form(self):
        flow, _client, _created = make_flow()
        with patch("custom_components.melodious.config_flow.get_url", return_value="http://ha:8123"):
            result = await flow.async_step_user()
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "user")

    async def test_fresh_install_creates_the_entry(self):
        flow, client, created = make_flow()
        with patch("custom_components.melodious.config_flow.hub_client", return_value=client):
            result = await flow.async_step_user(dict(USER_INPUT))
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        flow.async_set_unique_id.assert_awaited_once_with("192.168.1.50")
        client.commit.assert_awaited_once()
        self.assertEqual(created["title"], "Melodious hub 192.168.1.50")
        self.assertTrue(created["data"][CONF_WEBHOOK_ID])
        self.assertEqual(created["options"], {CONF_ENTITIES: []})

    async def test_a_refused_dry_run_still_creates_the_entry(self):
        flow, client, _created = make_flow(commit_side_effect=HubRefused("device in use"))
        with patch("custom_components.melodious.config_flow.hub_client", return_value=client):
            result = await flow.async_step_user(dict(USER_INPUT))
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)

    async def test_a_hub_error_comes_back_as_a_form_error(self):
        flow, client, _created = make_flow(commit_side_effect=HubError("no route"))
        with patch("custom_components.melodious.config_flow.hub_client", return_value=client), \
             patch("custom_components.melodious.config_flow.get_url", return_value=""):
            result = await flow.async_step_user(dict(USER_INPUT))
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["errors"], {"base": "cannot_connect"})

    async def test_an_unexpected_dry_run_failure_is_a_form_error_not_a_crash(self):
        # Anything odd on first contact with the hub (a client construction
        # error, an odd answer) must surface as "Could not use the hub: ..."
        # in the form, never as Home Assistant's "Unknown error occurred".
        flow, client, _created = make_flow(commit_side_effect=RuntimeError("boom"))
        with patch("custom_components.melodious.config_flow.hub_client", return_value=client), \
             patch("custom_components.melodious.config_flow.get_url", return_value=""):
            result = await flow.async_step_user(dict(USER_INPUT))
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["errors"], {"base": "cannot_connect"})
        self.assertIn("boom", result["description_placeholders"]["error"])

    async def test_an_unexpected_client_failure_is_a_form_error_not_a_crash(self):
        flow, _client, _created = make_flow()
        with patch(
            "custom_components.melodious.config_flow.hub_client",
            side_effect=ValueError("bad credentials encoding"),
        ), patch("custom_components.melodious.config_flow.get_url", return_value=""):
            result = await flow.async_step_user(dict(USER_INPUT))
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["errors"], {"base": "cannot_connect"})
        self.assertIn("bad credentials encoding", result["description_placeholders"]["error"])

    async def test_version_is_bumped_for_host_migration(self):
        self.assertEqual(MelodiousConfigFlow.VERSION, 2)

    async def test_accepts_and_normalises_all_address_forms(self):
        cases = [
            ("http://192.168.1.50", 8080, "192.168.1.50", 8080),
            ("https://192.168.1.50", 8080, "192.168.1.50", 8080),
            ("192.168.1.50/", 8080, "192.168.1.50", 8080),
            ("http://192.168.1.50/remote/page", 8080, "192.168.1.50", 8080),
            ("192.168.1.50:8080", 8080, "192.168.1.50", 8080),
            ("192.168.1.50:8081", 8080, "192.168.1.50", 8081),
            ("http://192.168.1.50:8081/api", 8080, "192.168.1.50", 8081),
            ("  http://192.168.1.50:8080/  ", 8080, "192.168.1.50", 8080),
            ("[2001:db8::1]", 8080, "2001:db8::1", 8080),
            ("[::1]:8081", 8080, "::1", 8081),
            ("http://[2001:0db8::1]:8080/status", 8080, "2001:db8::1", 8080),
            ("  Harmony-Hub.Local  ", 9000, "harmony-hub.local", 9000),
            ("harmony_hub.lan", 8080, "harmony_hub.lan", 8080),
            ("http://Harmony_Hub.lan:8081/", 8080, "harmony_hub.lan", 8081),
            ("harmonyhub", 8080, "harmonyhub", 8080),
            ("harmonyhub.local", 8080, "harmonyhub.local", 8080),
        ]
        for raw_host, input_port, expected_host, expected_port in cases:
            with self.subTest(raw_host=raw_host):
                flow, client, created = make_flow()
                payload = {**USER_INPUT, CONF_HOST: raw_host, CONF_PORT: input_port}
                with patch("custom_components.melodious.config_flow.hub_client", return_value=client) as hub_cls:
                    result = await flow.async_step_user(payload)
                self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
                flow.async_set_unique_id.assert_awaited_once_with(expected_host)
                self.assertEqual(created["data"][CONF_HOST], expected_host)
                self.assertEqual(created["data"][CONF_PORT], expected_port)
                self.assertEqual(created["title"], f"Melodious hub {expected_host}")
                self.assertEqual(hub_cls.call_args.args[1][CONF_HOST], expected_host)
                self.assertEqual(hub_cls.call_args.args[1][CONF_PORT], expected_port)

    async def test_invalid_host_shows_plain_field_error_without_connecting(self):
        for bad_host in ("", "   ", "http://", "https://", "not a host", "192.168.1.999", "192.168.1.50:abc", "ftp://192.168.1.50", "[not-ipv6]", "harmony hub.lan", "user@harmony_hub.lan", "harmony_hub.lan:abc"):
            with self.subTest(bad_host=bad_host):
                flow, client, _created = make_flow()
                payload = {**USER_INPUT, CONF_HOST: bad_host}
                with patch("custom_components.melodious.config_flow.hub_client", return_value=client) as hub_cls, \
                     patch("custom_components.melodious.config_flow.get_url", return_value=""):
                    result = await flow.async_step_user(payload)
                self.assertEqual(result["type"], FlowResultType.FORM)
                self.assertEqual(result["errors"], {CONF_HOST: "invalid_host"})
                flow.async_set_unique_id.assert_not_awaited()
                hub_cls.assert_not_called()
                client.commit.assert_not_awaited()

    def test_translation_strings_explain_what_to_type_for_invalid_host(self):
        for rel in ("custom_components/melodious/strings.json", "custom_components/melodious/translations/en.json"):
            data = json.loads((ROOT / rel).read_text())
            msg = data["config"]["error"]["invalid_host"]
            self.assertIn("192.168.1.50", msg)
            self.assertTrue(len(msg) > 10)

    async def test_duplicate_hub_typed_two_ways_aborts_with_already_configured(self):
        tmpdir = tempfile.TemporaryDirectory()
        hass = HomeAssistant(tmpdir.name)
        try:
            loader.async_setup(hass)
            if hasattr(frame, "async_setup"):
                frame.async_setup(hass)
            hass.config_entries = config_entries.ConfigEntries(hass, {})
            await hass.config_entries.async_initialize()
            accepted = config_entries.ConfigEntry.__init__.__code__.co_varnames
            fields = dict(
                version=2, minor_version=1, domain=DOMAIN, title="Melodious hub 192.168.1.50",
                data={CONF_HOST: "192.168.1.50", CONF_PORT: DEFAULT_PORT}, source="user", options={},
                unique_id="192.168.1.50", discovery_keys={}, subentries_data=None,
            )
            existing = config_entries.ConfigEntry(**{k: v for k, v in fields.items() if k in accepted})
            hass.config_entries._entries[existing.entry_id] = existing

            flow = MelodiousConfigFlow()
            flow.hass = hass
            flow.flow_id = "dup-check"
            flow.handler = DOMAIN
            flow.context = {"source": "user"}
            with patch("custom_components.melodious.config_flow.hub_client") as hub_cls:
                with self.assertRaises(AbortFlow) as caught:
                    await flow.async_step_user({**USER_INPUT, CONF_HOST: "http://192.168.1.50:8080/api"})
            self.assertEqual(caught.exception.reason, "already_configured")
            hub_cls.assert_not_called()

            v6_fields = dict(
                version=2, minor_version=1, domain=DOMAIN, title="Melodious hub 2001:db8::1",
                data={CONF_HOST: "2001:db8::1", CONF_PORT: DEFAULT_PORT}, source="user", options={},
                unique_id="2001:db8::1", discovery_keys={}, subentries_data=None,
            )
            existing_v6 = config_entries.ConfigEntry(**{k: v for k, v in v6_fields.items() if k in accepted})
            hass.config_entries._entries[existing_v6.entry_id] = existing_v6
            flow_v6 = MelodiousConfigFlow()
            flow_v6.hass = hass
            flow_v6.flow_id = "dup-check-v6"
            flow_v6.handler = DOMAIN
            flow_v6.context = {"source": "user"}
            with patch("custom_components.melodious.config_flow.hub_client") as hub_cls:
                with self.assertRaises(AbortFlow) as caught:
                    await flow_v6.async_step_user({**USER_INPUT, CONF_HOST: "[2001:0db8::1]:8080"})
            self.assertEqual(caught.exception.reason, "already_configured")
            hub_cls.assert_not_called()
        finally:
            await hass.async_stop(force=True)
            tmpdir.cleanup()


OLD_HOST = "192.168.1.50"
NEW_HOST = "192.168.1.60"
OLD_HA_URL = "http://192.168.1.10:8123"
NEW_HA_URL = "http://192.168.1.20:8123"


def make_reconfigure_flow(current_hub_id="424242", new_hub_id="424242",
                          new_commit_side_effect=None):
    entry = SimpleNamespace(
        entry_id="entry1",
        title=f"Melodious hub {OLD_HOST}",
        data={
            "host": OLD_HOST, "port": 8080, "username": "", "password": "",
            "ha_url": OLD_HA_URL, "webhook_id": "hook-entry1",
        },
        options={"entities": ["light.lamp"]},
        unique_id=OLD_HOST,
        runtime_data=SimpleNamespace(hub_id=current_hub_id),
    )
    flow = MelodiousConfigFlow()
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_entries=lambda domain=None, **kw: [entry]))
    flow.flow_id = "reconfigure-flow"
    flow.handler = DOMAIN
    flow.context = {"source": "reconfigure"}
    flow._get_reconfigure_entry = Mock(return_value=entry)
    flow.async_update_reload_and_abort = Mock(
        side_effect=lambda e, **kw: {
            "type": FlowResultType.ABORT, "reason": "reconfigure_successful", **kw})
    flow.async_abort = Mock(
        side_effect=lambda reason=None, **kw: {
            "type": FlowResultType.ABORT, "reason": reason})
    clients = {
        OLD_HOST: SimpleNamespace(
            hub_id=AsyncMock(return_value=current_hub_id),
            commit=AsyncMock(return_value={})),
        NEW_HOST: SimpleNamespace(
            hub_id=AsyncMock(return_value=new_hub_id),
            commit=AsyncMock(return_value={}, side_effect=new_commit_side_effect)),
    }
    return flow, entry, clients


class ReconfigureFlowTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, flow, clients, user_input):
        with patch("custom_components.melodious.config_flow.hub_client",
                   side_effect=lambda hass, data: clients[data["host"]]) as hub_cls:
            result = await flow.async_step_reconfigure(user_input)
        return result, hub_cls

    async def test_first_render_shows_the_current_address(self):
        flow, _entry, clients = make_reconfigure_flow()
        result, hub_cls = await self._run(flow, clients, None)
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "reconfigure")
        hub_cls.assert_not_called()

    async def test_first_render_prefills_the_current_home_assistant_url(self):
        flow, _entry, clients = make_reconfigure_flow()
        result, hub_cls = await self._run(flow, clients, None)
        defaults = result["data_schema"]({})
        self.assertEqual(defaults[CONF_HOST], OLD_HOST)
        self.assertEqual(defaults[CONF_HA_URL], OLD_HA_URL)
        hub_cls.assert_not_called()

    async def test_new_address_of_the_same_hub_updates_only_host_and_port(self):
        flow, entry, clients = make_reconfigure_flow()
        result, _hub_cls = await self._run(
            flow, clients,
            {"host": f"http://{NEW_HOST}:8080/", "port": 8080, "ha_url": OLD_HA_URL})
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reconfigure_successful")
        flow.async_update_reload_and_abort.assert_called_once()
        args, kwargs = flow.async_update_reload_and_abort.call_args
        self.assertIs(args[0], entry)
        self.assertEqual(
            kwargs["data_updates"],
            {"host": NEW_HOST, "port": 8080, "ha_url": OLD_HA_URL})
        self.assertEqual(kwargs["title"], f"Melodious hub {NEW_HOST}")
        # The dry run proves the new address answers; nothing else changes.
        clients[NEW_HOST].commit.assert_awaited_once()
        self.assertEqual(clients[NEW_HOST].commit.await_args.kwargs, {"dry_run": True})
        clients[OLD_HOST].commit.assert_not_awaited()
        self.assertEqual(entry.data["host"], OLD_HOST)
        self.assertEqual(entry.options, {"entities": ["light.lamp"]})

    async def test_a_different_hub_at_the_new_address_is_refused(self):
        flow, _entry, clients = make_reconfigure_flow(new_hub_id="999999")
        result, _hub_cls = await self._run(
            flow, clients, {"host": NEW_HOST, "port": 8080, "ha_url": OLD_HA_URL})
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["errors"], {"base": "different_hub"})
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_an_unreachable_new_address_changes_nothing(self):
        flow, entry, clients = make_reconfigure_flow(
            new_commit_side_effect=HubError("no route"))
        result, _hub_cls = await self._run(
            flow, clients, {"host": NEW_HOST, "port": 8080, "ha_url": OLD_HA_URL})
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["errors"], {"base": "cannot_connect"})
        flow.async_update_reload_and_abort.assert_not_called()
        self.assertEqual(entry.data["host"], OLD_HOST)

    async def test_a_moved_hub_whose_old_address_is_silent_still_reconfigures(self):
        # The old address no longer answers, so it has no Hub ID to compare;
        # the new address answering at all is what can be checked.
        flow, _entry, clients = make_reconfigure_flow(current_hub_id=None)
        result, _hub_cls = await self._run(
            flow, clients, {"host": NEW_HOST, "port": 8080, "ha_url": OLD_HA_URL})
        self.assertEqual(result["reason"], "reconfigure_successful")

    async def test_an_invalid_address_is_a_field_error_without_connecting(self):
        flow, _entry, clients = make_reconfigure_flow()
        result, hub_cls = await self._run(
            flow, clients, {"host": "not a host", "port": 8080, "ha_url": OLD_HA_URL})
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["errors"], {"host": "invalid_host"})
        hub_cls.assert_not_called()
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_changing_only_the_home_assistant_url_keeps_the_hub_address(self):
        flow, entry, clients = make_reconfigure_flow()
        result, _hub_cls = await self._run(
            flow, clients,
            {"host": OLD_HOST, "port": 8080, "ha_url": f"  {NEW_HA_URL}/  "})
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reconfigure_successful")
        flow.async_update_reload_and_abort.assert_called_once()
        args, kwargs = flow.async_update_reload_and_abort.call_args
        self.assertIs(args[0], entry)
        # Normalised as at setup: trimmed, trailing slash gone.
        self.assertEqual(
            kwargs["data_updates"],
            {"host": OLD_HOST, "port": 8080, "ha_url": NEW_HA_URL})
        self.assertEqual(kwargs.get("title", entry.title), f"Melodious hub {OLD_HOST}")
        clients[OLD_HOST].commit.assert_awaited_once()
        self.assertEqual(clients[OLD_HOST].commit.await_args.kwargs, {"dry_run": True})
        self.assertEqual(entry.data["ha_url"], OLD_HA_URL)
        self.assertEqual(entry.options, {"entities": ["light.lamp"]})

    async def test_changing_both_addresses_updates_both(self):
        flow, _entry, clients = make_reconfigure_flow()
        result, _hub_cls = await self._run(
            flow, clients, {"host": NEW_HOST, "port": 8080, "ha_url": NEW_HA_URL})
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reconfigure_successful")
        _args, kwargs = flow.async_update_reload_and_abort.call_args
        self.assertEqual(
            kwargs["data_updates"],
            {"host": NEW_HOST, "port": 8080, "ha_url": NEW_HA_URL})
        self.assertEqual(kwargs["title"], f"Melodious hub {NEW_HOST}")
        clients[NEW_HOST].commit.assert_awaited_once()
        self.assertEqual(clients[NEW_HOST].commit.await_args.kwargs, {"dry_run": True})

    async def test_a_non_http_home_assistant_url_is_refused_without_connecting(self):
        for bad_url in ("https://192.168.1.20:8123", "", "192.168.1.20:8123"):
            with self.subTest(bad_url=bad_url):
                flow, entry, clients = make_reconfigure_flow()
                result, hub_cls = await self._run(
                    flow, clients,
                    {"host": OLD_HOST, "port": 8080, "ha_url": bad_url})
                self.assertEqual(result["type"], FlowResultType.FORM)
                self.assertEqual(result["errors"], {CONF_HA_URL: "http_only"})
                hub_cls.assert_not_called()
                flow.async_update_reload_and_abort.assert_not_called()
                self.assertEqual(entry.data["ha_url"], OLD_HA_URL)

    async def test_the_reloaded_entry_pushes_the_new_webhook_to_the_hub(self):
        # After a successful reconfigure Home Assistant applies the data
        # updates and reloads the entry; the startup force-push then sends
        # the device set built from the new Home Assistant URL.
        flow, entry, clients = make_reconfigure_flow()
        result, _hub_cls = await self._run(
            flow, clients, {"host": OLD_HOST, "port": 8080, "ha_url": NEW_HA_URL})
        self.assertEqual(result["reason"], "reconfigure_successful")
        entry.data = {**entry.data, **result["data_updates"]}
        lamp = Entity("light.lamp", "Lamp", state="on")
        old_webhook = f"{OLD_HA_URL}/api/webhook/hook-entry1"
        pushed = build_device_set(old_webhook, [lamp])
        client = SimpleNamespace(
            device_names=AsyncMock(return_value=set()),
            ha_devices=AsyncMock(return_value=[]),
            features=AsyncMock(return_value={"ha-devices-v2"}),
            commit=AsyncMock(return_value={}),
        )
        hass = SimpleNamespace(
            states=Mock(),
            services=SimpleNamespace(async_call=AsyncMock()),
            bus=Mock(),
        )
        with patch("custom_components.melodious.hub_client", return_value=client), \
                patch("custom_components.melodious.Store"):
            runtime = MelodiousRuntime(hass, entry)
        runtime.client = client
        runtime.sent = pushed
        runtime.store.async_save = AsyncMock()
        runtime.entities = lambda: [lamp]
        runtime.groups = list
        runtime.schedule_state_push = lambda immediate=False: None
        with patch("custom_components.melodious.persistent_notification"):
            await runtime.async_push(force=True)
        client.commit.assert_awaited_once()
        payload = client.commit.await_args.args[0]
        self.assertEqual(payload["webhook"], f"{NEW_HA_URL}/api/webhook/hook-entry1")
        self.assertEqual(payload["devices"], pushed["devices"])

    def test_repair_text_tells_the_user_to_reconfigure(self):
        for rel in ("custom_components/melodious/strings.json",
                    "custom_components/melodious/translations/en.json"):
            data = json.loads((ROOT / rel).read_text())
            desc = data["issues"]["duplicate_hub"]["description"]
            self.assertIn("Remove one", desc)
            self.assertIn("Reconfigure", desc)
            self.assertNotIn("!", desc)

    def test_reconfigure_strings_exist(self):
        for rel in ("custom_components/melodious/strings.json",
                    "custom_components/melodious/translations/en.json"):
            data = json.loads((ROOT / rel).read_text())
            step = data["config"]["step"]["reconfigure"]
            self.assertEqual(set(step["data"]), {"host", "port", "ha_url"})
            self.assertIn("different hub", data["config"]["error"]["different_hub"])


if __name__ == "__main__":
    unittest.main()
