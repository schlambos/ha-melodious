"""Tests for custom_components/melodious/address.py.

Run from the repo root:

    python3 -m unittest discover -s tests -p 'test_*.py'
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "melodious_address_test"
_package = types.ModuleType(PACKAGE)
_package.__path__ = [str(ROOT / "custom_components/melodious")]
sys.modules[PACKAGE] = _package


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.{name}", ROOT / f"custom_components/melodious/{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"{PACKAGE}.{name}"] = module
    spec.loader.exec_module(module)
    return module


address = _load("address")


class NormalizeHubAddressTests(unittest.TestCase):
    def test_accepts_plain_ipv4_and_hostnames(self):
        cases = [
            ("192.168.1.50", ("192.168.1.50", None)),
            ("hub.local", ("hub.local", None)),
            ("Harmony-Hub.Local", ("harmony-hub.local", None)),
            ("melodious", ("melodious", None)),
            ("hub.local.", ("hub.local", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_accepts_underscore_names_that_resolve_on_home_networks(self):
        cases = [
            ("harmony_hub.lan", ("harmony_hub.lan", None)),
            ("Harmony_Hub.LAN", ("harmony_hub.lan", None)),
            ("http://harmony_hub.lan/", ("harmony_hub.lan", None)),
            ("https://harmony_hub.lan:8443/status", ("harmony_hub.lan", 8443)),
            ("harmony_hub.lan:8081", ("harmony_hub.lan", 8081)),
            ("my_hub", ("my_hub", None)),
            ("living_room.hub_1.lan", ("living_room.hub_1.lan", None)),
            ("_hub.lan", ("_hub.lan", None)),
            ("hub_.lan", ("hub_.lan", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_accepts_single_label_names(self):
        cases = [
            ("harmonyhub", ("harmonyhub", None)),
            ("HarmonyHub", ("harmonyhub", None)),
            ("http://harmonyhub/", ("harmonyhub", None)),
            ("harmonyhub:8081", ("harmonyhub", 8081)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_accepts_local_names(self):
        cases = [
            ("harmonyhub.local", ("harmonyhub.local", None)),
            ("Harmony-Hub.LOCAL", ("harmony-hub.local", None)),
            ("harmony_hub.local", ("harmony_hub.local", None)),
            ("http://harmonyhub.local:8080/", ("harmonyhub.local", 8080)),
            ("harmonyhub.local.", ("harmonyhub.local", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_strips_http_and_https_prefixes(self):
        cases = [
            ("http://192.168.1.50", ("192.168.1.50", None)),
            ("https://192.168.1.50", ("192.168.1.50", None)),
            ("HTTP://192.168.1.50", ("192.168.1.50", None)),
            ("https://Hub.Local", ("hub.local", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_strips_trailing_slash_and_path(self):
        cases = [
            ("192.168.1.50/", ("192.168.1.50", None)),
            ("http://192.168.1.50/", ("192.168.1.50", None)),
            ("http://192.168.1.50/remote/page", ("192.168.1.50", None)),
            ("https://192.168.1.50/api/version?a=1#frag", ("192.168.1.50", None)),
            ("hub.local/index.html", ("hub.local", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_extracts_port(self):
        cases = [
            ("192.168.1.50:8080", ("192.168.1.50", 8080)),
            ("192.168.1.50:8081", ("192.168.1.50", 8081)),
            ("http://192.168.1.50:8080/", ("192.168.1.50", 8080)),
            ("https://hub.local:8443/status", ("hub.local", 8443)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_strips_surrounding_spaces(self):
        self.assertEqual(
            address.normalize_hub_address("  http://192.168.1.50:8080/  "),
            ("192.168.1.50", 8080),
        )
        self.assertEqual(
            address.normalize_hub_address("\t 192.168.1.50 \n"),
            ("192.168.1.50", None),
        )

    def test_accepts_ipv6_in_brackets_and_bare(self):
        cases = [
            ("[::1]", ("::1", None)),
            ("[2001:db8::1]", ("2001:db8::1", None)),
            ("[2001:0db8::1]:8080", ("2001:db8::1", 8080)),
            ("http://[2001:db8::1]:8081/api", ("2001:db8::1", 8081)),
            ("https://[::1]/", ("::1", None)),
            ("[fe80::1%eth0]:8080", ("fe80::1%eth0", 8080)),
            ("2001:db8::1", ("2001:db8::1", None)),
            ("::1", ("::1", None)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(address.normalize_hub_address(raw), expected)

    def test_same_hub_typed_multiple_ways_produces_same_normalized_host(self):
        forms = [
            "192.168.1.50",
            "  192.168.1.50  ",
            "http://192.168.1.50",
            "https://192.168.1.50/",
            "http://192.168.1.50:8080/api",
            "192.168.1.50:8080",
        ]
        normalized = {address.normalize_hub_address(f)[0] for f in forms}
        self.assertEqual(normalized, {"192.168.1.50"})

        v6_forms = [
            "2001:db8::1",
            "[2001:db8::1]",
            "[2001:0db8::1]:8080",
            "http://[2001:db8::1]/",
        ]
        self.assertEqual(
            {address.normalize_hub_address(f)[0] for f in v6_forms},
            {"2001:db8::1"},
        )

    def test_rejects_invalid_hosts(self):
        bad_inputs = [
            None,
            "",
            "   ",
            "http://",
            "https://",
            "ftp://192.168.1.50",
            "http:/192.168.1.50",
            "http:192.168.1.50",
            "//192.168.1.50",
            "/192.168.1.50",
            "not a host",
            "192.168.1.50 extra",
            "http://192.168.1.50/foo bar",
            "192.168.1.999",
            "192.168.1",
            "12345",
            "192.168.1.50:0",
            "192.168.1.50:99999",
            "192.168.1.50:abc",
            "192.168.1.50:",
            "192.168.1.50:-1",
            "192.168.1.50:80:80",
            "[::1]:",
            "[::1]:0",
            "[::1]:70000",
            "[192.168.1.50]",
            "[not-ipv6]",
            "[::1",
            "::1]",
            "2001:db8:::1",
            "user:pass@192.168.1.50",
            "hub@home",
            "-bad.local",
            "bad-.local",
            "bad..local",
            ".bad.local",
            ".",
            "..",
            "a" * 64 + ".local",
            # Underscores are allowed, but nothing else that can never be a host.
            "harmony hub.lan",
            "harmony_hub.lan extra",
            "ftp://harmony_hub.lan",
            "harmony_hub.lan:abc",
            "harmony_hub.lan:0",
            "user@harmony_hub.lan",
            "user:pass@harmony_hub.lan",
            "http:///harmony_hub",
            "-bad_.local",
            "bad_-.local",
            "harmony!hub.lan",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    address.normalize_hub_address(raw)


class FormatUrlHostTests(unittest.TestCase):
    def test_brackets_ipv6_for_urls(self):
        self.assertEqual(address.format_url_host("192.168.1.50"), "192.168.1.50")
        self.assertEqual(address.format_url_host("hub.local"), "hub.local")
        self.assertEqual(address.format_url_host("::1"), "[::1]")
        self.assertEqual(address.format_url_host("2001:db8::1"), "[2001:db8::1]")
        self.assertEqual(address.format_url_host("[::1]"), "[::1]")


class MigrateHubEntryDataTests(unittest.TestCase):
    def test_migrates_bad_stored_hosts_and_titles(self):
        new_data, new_uid, new_title = address.migrate_hub_entry_data(
            {"host": "http://192.168.1.50:8081/foo", "port": 8080, "ha_url": "http://ha:8123"},
            title="Melodious hub http://192.168.1.50:8081/foo",
        )
        self.assertEqual(new_data["host"], "192.168.1.50")
        self.assertEqual(new_data["port"], 8081)
        self.assertEqual(new_uid, "192.168.1.50")
        self.assertEqual(new_title, "Melodious hub 192.168.1.50")

    def test_migrates_bracketed_ipv6_and_preserves_custom_title_and_port(self):
        new_data, new_uid, new_title = address.migrate_hub_entry_data(
            {"host": "  https://[2001:0db8::1]/  ", "port": 9090},
            title="Living Room Hub",
        )
        self.assertEqual(new_data["host"], "2001:db8::1")
        self.assertEqual(new_data["port"], 9090)
        self.assertEqual(new_uid, "2001:db8::1")
        self.assertEqual(new_title, "Living Room Hub")

    def test_rejects_unrecoverable_host(self):
        with self.assertRaises(ValueError):
            address.migrate_hub_entry_data({"host": "http://", "port": 8080})

    def test_underscore_host_migrates_without_changing_the_name(self):
        new_data, new_uid, new_title = address.migrate_hub_entry_data(
            {"host": "harmony_hub.lan", "port": 8080},
            title="Melodious hub harmony_hub.lan",
        )
        self.assertEqual(new_data["host"], "harmony_hub.lan")
        self.assertEqual(new_data["port"], 8080)
        self.assertEqual(new_uid, "harmony_hub.lan")
        self.assertEqual(new_title, "Melodious hub harmony_hub.lan")


class HubIdentityTests(unittest.TestCase):
    """Two entries for one hub must be recognised whatever address was typed."""

    def test_normalizes_the_reported_hub_id(self):
        self.assertEqual(address.normalize_hub_id("12345678"), "12345678")
        self.assertEqual(address.normalize_hub_id(" 12345678\n"), "12345678")
        self.assertEqual(address.normalize_hub_id(12345678), "12345678")
        # A hub file edited by hand may carry leading zeros; it is the same hub.
        self.assertEqual(address.normalize_hub_id("0012345678"), "12345678")
        self.assertEqual(address.normalize_hub_id("12345678-sim"), "12345678-sim")

    def test_a_hub_reporting_no_id_is_none(self):
        for value in (None, "", "   ", 0):
            with self.subTest(value=value):
                self.assertIsNone(address.normalize_hub_id(value))

    def test_fallback_key_is_the_normalised_host_and_port(self):
        self.assertEqual(
            address.hub_host_port("192.168.1.50", 8080), "192.168.1.50:8080")
        self.assertEqual(
            address.hub_host_port("http://192.168.1.50/", 8080), "192.168.1.50:8080")
        self.assertEqual(
            address.hub_host_port("192.168.1.50:8081", 8080), "192.168.1.50:8081")
        self.assertEqual(
            address.hub_host_port("Hub.Local.", None), "hub.local:8080")
        self.assertEqual(
            address.hub_host_port("[2001:0db8::1]:8080", 9090), "2001:db8::1:8080")

    def test_fallback_key_keeps_an_unnormalisable_stored_host_usable(self):
        # #44 deliberately leaves un-normalisable stored hosts untouched; the
        # fallback must still produce a stable key from what is stored.
        self.assertEqual(address.hub_host_port("ftp://hub.local", 9090), "ftp://hub.local:9090")
        self.assertEqual(address.hub_host_port(None, None), ":8080")

    def test_same_hub_matches_by_hub_id_across_addresses(self):
        by_ip = ("424242", "192.168.1.50:8080")
        by_name = ("424242", "harmony-hub.local:8080")
        self.assertTrue(address.hubs_match(by_ip, by_name))

    def test_different_hub_ids_are_different_hubs_even_at_the_same_address(self):
        # A replacement hub reusing the old hub's IP must not be taken for it.
        self.assertFalse(address.hubs_match(("1111", "192.168.1.50:8080"),
                                            ("2222", "192.168.1.50:8080")))

    def test_without_both_ids_the_fallback_decides(self):
        self.assertTrue(address.hubs_match((None, "192.168.1.50:8080"),
                                           ("424242", "192.168.1.50:8080")))
        self.assertTrue(address.hubs_match((None, "192.168.1.50:8080"),
                                           (None, "192.168.1.50:8080")))
        self.assertFalse(address.hubs_match((None, "192.168.1.50:8080"),
                                            (None, "192.168.1.51:8080")))
        self.assertFalse(address.hubs_match((None, "192.168.1.50:8080"),
                                            (None, "192.168.1.50:8081")))


if __name__ == "__main__":
    unittest.main()
