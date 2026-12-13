"""Device-registry identities for the hub and the devices mirrored from it."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.device_registry import DeviceInfo

from .address import format_url_host
from .catalogue import HubDevice
from .const import DOMAIN

# Home Assistant 2026.11 links a device to its parent by the parent's registry
# id (via_device_id) and deprecates the (domain, identifier) via_device, which
# stops working in 2027.8. Older releases only know via_device. __annotations__
# names the fields on both the older TypedDict and the newer dataclass
# (__optional_keys__ is part of the deprecated dict compatibility layer).
VIA_DEVICE_ID = "via_device_id" in getattr(DeviceInfo, "__annotations__", {})


def device_info_value(info: DeviceInfo, key: str, default: Any = None) -> Any:
    """Read a DeviceInfo field on every supported Home Assistant release.

    Releases before 2026.11 make DeviceInfo a TypedDict, so a plain dict there.
    From 2026.11 it is a dataclass whose unset fields read as UNDEFINED and
    whose dict-style access is deprecated (removed in 2027.12); as_dict()
    returns just the fields that are set, so an unset field takes the
    caller's default there too.
    """
    if isinstance(info, dict):
        return info.get(key, default)
    as_dict = getattr(info, "as_dict", None)
    if callable(as_dict):
        return as_dict().get(key, default)
    return getattr(info, key, default)


def hub_key(entry: ConfigEntry) -> str:
    """The stable per-hub key used by every entity's unique_id."""
    return entry.unique_id or entry.entry_id


def hub_device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, hub_key(entry))},
        manufacturer="Melodious",
        model="Harmony Hub",
        name=entry.title,
        configuration_url=f"http://{format_url_host(entry.data[CONF_HOST])}:{entry.data[CONF_PORT]}",
    )


def mirror_device_info(entry: ConfigEntry, device: HubDevice) -> DeviceInfo:
    """A hub-only device, stable across renames and unique per hub.

    Home Assistant identifiers are (domain, identifier) pairs, so the hub host
    and the hub's numeric device id are joined into one identifier. The hub's
    Id- never changes when the device is renamed.
    """
    fields: dict[str, Any] = {
        "identifiers": {(DOMAIN, f"{entry.data[CONF_HOST]}:{device.id}")},
        "manufacturer": device.manufacturer or "Harmony",
        "model": device.model,
        "name": device.name,
    }
    if not VIA_DEVICE_ID:
        fields["via_device"] = (DOMAIN, hub_key(entry))
    elif hub_device_id := getattr(getattr(entry, "runtime_data", None), "hub_device_id", None):
        # Set up by async_setup_entry before any platform adds an entity.
        fields["via_device_id"] = hub_device_id
    return DeviceInfo(**fields)
