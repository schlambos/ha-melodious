"""Config entry migration and IPv6 URL formatting tests."""

from __future__ import annotations

import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from homeassistant import config_entries, loader
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame

from custom_components.melodious import async_migrate_entry
from custom_components.melodious.config_flow import MelodiousConfigFlow
from custom_components.melodious.const import CONF_HA_URL, CONF_WEBHOOK_ID, DEFAULT_PORT, DOMAIN
from custom_components.melodious.entity import device_info_value, hub_device_info
from custom_components.melodious.hub import HubClient


def _make_entry(
    *,
    version: int = 1,
    host: str = "192.168.1.50",
    port: int = DEFAULT_PORT,
    title: str | None = None,
    unique_id: str | None = None,
):
    fields = dict(
        version=version,
        minor_version=1,
        domain=DOMAIN,
        title=title if title is not None else f"Melodious hub {host}",
        data={
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_HA_URL: "http://192.168.1.10:8123",
            CONF_WEBHOOK_ID: "hook1234",
        },
        source="user",
        options={},
        unique_id=unique_id,
        discovery_keys={},
        subentries_data=None,
    )
    accepted = config_entries.ConfigEntry.__init__.__code__.co_varnames
    return config_entries.ConfigEntry(**{k: v for k, v in fields.items() if k in accepted})


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self._dir.name)
        loader.async_setup(self.hass)
        if hasattr(frame, "async_setup"):
            frame.async_setup(self.hass)
        self.hass.config_entries = config_entries.ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        for registry in (dr, er):
            if hasattr(registry, "async_setup"):
                registry.async_setup(self.hass)
            await registry.async_load(self.hass)

    async def asyncTearDown(self):
        await self.hass.async_stop(force=True)
        self._dir.cleanup()

    def _register(self, entry):
        self.hass.config_entries._entries[entry.entry_id] = entry
        return entry

    async def test_migrates_bad_stored_hosts_without_readding(self):
        cases = [
            ("http://192.168.1.50", 8080, "192.168.1.50", 8080),
            ("https://192.168.1.50/", 8080, "192.168.1.50", 8080),
            ("192.168.1.50/remote", 9000, "192.168.1.50", 9000),
            ("  192.168.1.50:8081/api  ", 8080, "192.168.1.50", 8081),
            ("[2001:0db8::1]", 8080, "2001:db8::1", 8080),
            ("http://[::1]:8081/", 8080, "::1", 8081),
        ]
        for raw_host, old_port, expected_host, expected_port in cases:
            with self.subTest(raw_host=raw_host):
                entry = self._register(
                    _make_entry(version=1, host=raw_host, port=old_port, unique_id=raw_host)
                )
                ok = await async_migrate_entry(self.hass, entry)
                self.assertTrue(ok)
                self.assertEqual(entry.version, 2)
                self.assertEqual(entry.data[CONF_HOST], expected_host)
                self.assertEqual(entry.data[CONF_PORT], expected_port)
                self.assertEqual(entry.unique_id, expected_host)
                self.assertEqual(entry.title, f"Melodious hub {expected_host}")
                self.hass.config_entries._entries.pop(entry.entry_id, None)

    async def test_migration_preserves_custom_title_and_custom_port(self):
        entry = self._register(
            _make_entry(
                version=1,
                host="http://192.168.1.50/",
                port=9090,
                title="Theater Hub",
                unique_id="http://192.168.1.50/",
            )
        )
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.data[CONF_HOST], "192.168.1.50")
        self.assertEqual(entry.data[CONF_PORT], 9090)
        self.assertEqual(entry.title, "Theater Hub")
        self.assertEqual(entry.unique_id, "192.168.1.50")

    async def test_migration_updates_registries_and_prevents_duplicate_add(self):
        old_host = "[2001:0db8::1]"
        entry = self._register(
            _make_entry(version=1, host=old_host, port=8080, unique_id=old_host)
        )
        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        hub_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, old_host)},
            name=entry.title,
        )
        mirror_dev = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{old_host}:81897247")},
            name="Nakamichi Amp",
        )
        remote_ent = ent_reg.async_get_or_create(
            "remote", DOMAIN, f"{old_host}_remote", config_entry=entry, device_id=hub_dev.id
        )
        button_ent = ent_reg.async_get_or_create(
            "button",
            DOMAIN,
            f"{old_host}_81897247_button_VolumeUp",
            config_entry=entry,
            device_id=mirror_dev.id,
        )

        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.unique_id, "2001:db8::1")
        self.assertEqual(dev_reg.async_get(hub_dev.id).identifiers, {(DOMAIN, "2001:db8::1")})
        self.assertEqual(
            dev_reg.async_get(mirror_dev.id).identifiers,
            {(DOMAIN, "2001:db8::1:81897247")},
        )
        self.assertEqual(ent_reg.async_get(remote_ent.entity_id).unique_id, "2001:db8::1_remote")
        self.assertEqual(
            ent_reg.async_get(button_ent.entity_id).unique_id,
            "2001:db8::1_81897247_button_VolumeUp",
        )

        flow = MelodiousConfigFlow()
        flow.hass = self.hass
        flow.flow_id = "dup-after-migrate"
        flow.handler = DOMAIN
        flow.context = {"source": "user"}
        with patch("custom_components.melodious.config_flow.hub_client") as hub_cls:
            with self.assertRaises(AbortFlow) as caught:
                await flow.async_step_user(
                    {
                        CONF_HOST: "http://[2001:db8::1]:8080/api",
                        CONF_PORT: 8080,
                        "username": "",
                        "password": "",
                        CONF_HA_URL: "http://192.168.1.10:8123",
                    }
                )
        self.assertEqual(caught.exception.reason, "already_configured")
        hub_cls.assert_not_called()

    async def test_unrecoverable_host_stays_loadable_and_unchanged(self):
        # A host the validator rejects may still work today, so the migration
        # must never put the entry into "migration error".
        for raw_host in ("http://", "not a host", "ftp://hub.local", "192.168.1.999"):
            with self.subTest(raw_host=raw_host):
                entry = self._register(
                    _make_entry(version=1, host=raw_host, port=9090, unique_id=raw_host)
                )
                data_before = dict(entry.data)
                title_before = entry.title
                dev_reg = dr.async_get(self.hass)
                ent_reg = er.async_get(self.hass)
                device = dev_reg.async_get_or_create(
                    config_entry_id=entry.entry_id,
                    identifiers={(DOMAIN, raw_host), (DOMAIN, f"{raw_host}:81897247")},
                    name=entry.title,
                )
                remote_ent = ent_reg.async_get_or_create(
                    "remote", DOMAIN, f"{raw_host}_remote", config_entry=entry, device_id=device.id
                )

                with self.assertLogs("custom_components.melodious", level="WARNING") as logs:
                    ok = await async_migrate_entry(self.hass, entry)

                self.assertTrue(ok)
                self.assertEqual(entry.version, 2)
                self.assertEqual(dict(entry.data), data_before)
                self.assertEqual(entry.unique_id, raw_host)
                self.assertEqual(entry.title, title_before)
                self.assertEqual(
                    dev_reg.async_get(device.id).identifiers,
                    {(DOMAIN, raw_host), (DOMAIN, f"{raw_host}:81897247")},
                )
                self.assertEqual(
                    ent_reg.async_get(remote_ent.entity_id).unique_id, f"{raw_host}_remote"
                )
                self.assertEqual(len(logs.records), 1)
                self.assertEqual(logs.records[0].levelname, "WARNING")
                self.assertIn(raw_host, logs.records[0].getMessage())

                # Already at version 2 now: a later start leaves it alone.
                self.assertTrue(await async_migrate_entry(self.hass, entry))
                self.assertEqual(dict(entry.data), data_before)
                self.assertEqual(entry.unique_id, raw_host)
                self.hass.config_entries._entries.pop(entry.entry_id, None)

    async def test_unrecoverable_host_warning_does_not_leak_user_info(self):
        entry = self._register(
            _make_entry(
                version=1,
                host="admin:s3cret@hub.local",
                port=8080,
                unique_id="admin:s3cret@hub.local",
            )
        )
        with self.assertLogs("custom_components.melodious", level="WARNING") as logs:
            self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.version, 2)
        self.assertEqual(entry.data[CONF_HOST], "admin:s3cret@hub.local")
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertIn("hub.local", message)
        self.assertNotIn("s3cret", message)

    async def test_underscore_and_single_label_hosts_migrate_without_changes(self):
        for raw_host in ("harmony_hub.lan", "harmonyhub", "harmonyhub.local"):
            with self.subTest(raw_host=raw_host):
                entry = self._register(
                    _make_entry(version=1, host=raw_host, port=8080, unique_id=raw_host)
                )
                with self.assertNoLogs("custom_components.melodious", level="WARNING"):
                    self.assertTrue(await async_migrate_entry(self.hass, entry))
                self.assertEqual(entry.version, 2)
                self.assertEqual(entry.data[CONF_HOST], raw_host)
                self.assertEqual(entry.data[CONF_PORT], 8080)
                self.assertEqual(entry.unique_id, raw_host)
                self.assertEqual(entry.title, f"Melodious hub {raw_host}")
                self.hass.config_entries._entries.pop(entry.entry_id, None)

    async def test_underscore_host_url_form_migrates_to_the_bare_name(self):
        entry = self._register(
            _make_entry(
                version=1,
                host="http://Harmony_Hub.lan:8081/",
                port=8080,
                unique_id="http://Harmony_Hub.lan:8081/",
            )
        )
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.data[CONF_HOST], "harmony_hub.lan")
        self.assertEqual(entry.data[CONF_PORT], 8081)
        self.assertEqual(entry.unique_id, "harmony_hub.lan")

    async def test_already_v2_entry_is_untouched(self):
        entry = self._register(
            _make_entry(version=2, host="192.168.1.50", port=8080, unique_id="192.168.1.50")
        )
        self.assertTrue(await async_migrate_entry(self.hass, entry))
        self.assertEqual(entry.version, 2)
        self.assertEqual(entry.data[CONF_HOST], "192.168.1.50")

    def test_ipv6_hosts_are_bracketed_in_client_and_device_info(self):
        client = HubClient(Mock(), "2001:db8::1", 8080)
        self.assertEqual(client._base, "http://[2001:db8::1]:8080")
        info = hub_device_info(
            SimpleNamespace(
                unique_id="2001:db8::1",
                entry_id="e1",
                title="Melodious hub 2001:db8::1",
                data={CONF_HOST: "2001:db8::1", CONF_PORT: 8080},
            )
        )
        self.assertEqual(device_info_value(info, "configuration_url"), "http://[2001:db8::1]:8080")


if __name__ == "__main__":
    unittest.main()
