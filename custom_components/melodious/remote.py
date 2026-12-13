"""The hub as a remote entity, like the built-in Harmony integration's (#87).

remote.send_command sends any hub device's command (IR, Bluetooth or Home
Assistant-backed) by device and command name; remote.turn_on/turn_off start
an activity or PowerOff. Learning and deleting commands stay in the
Melodious app, so those features are not advertised.

activity_list ends with PowerOff, the same list as the hub's Activity select,
so a dropdown built from it (more-info, HomeKit, custom cards) can turn the
hub off and always contains the value current_activity reports. The built-in
Harmony remote leaves PowerOff out of its list, but its current_activity
reads PowerOff when nothing runs, and turn_on takes PowerOff or -1.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable
from contextlib import suppress
from typing import Any

from homeassistant.components.remote import (
    ATTR_ACTIVITY,
    ATTR_DELAY_SECS,
    ATTR_DEVICE,
    ATTR_HOLD_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    RemoteEntity,
    RemoteEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .catalogue import (
    POWER_OFF,
    Catalogue,
    ambiguity_note,
    device_command_attributes,
    engine_error,
    plan_device_commands,
)
from .coordinator import MelodiousCoordinator
from .entity import hub_device_info
from .hub import HubClient, HubError
from .mirror import activity_options

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0
HOLD_REFRESH_SECONDS = 0.2
ATTR_LAST_ACTIVITY = "last_activity"


def _is_power_off(activity: Any) -> bool:
    """PowerOff by name (any case) or by the hub's activity ID, -1."""
    text = str(activity or "").strip()
    return text == "-1" or text.casefold() == POWER_OFF.casefold()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([MelodiousRemote(entry.runtime_data.coordinator, entry)])


class MelodiousRemote(CoordinatorEntity[MelodiousCoordinator], RemoteEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = RemoteEntityFeature.ACTIVITY

    def __init__(self, coordinator: MelodiousCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.unique_id or entry.entry_id}_remote"
        self._attr_device_info = hub_device_info(entry)
        self._last_activity: str | None = None

    @property
    def _catalogue(self) -> Catalogue:
        return self.coordinator.catalogue

    @property
    def _activity_id(self) -> str | None:
        return self.coordinator.activity_id

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def current_activity(self) -> str | None:
        return self._catalogue.activity_name(self._activity_id)

    @property
    def activity_list(self) -> list[str]:
        return activity_options(self._catalogue)

    @property
    def is_on(self) -> bool:
        return self.current_activity != POWER_OFF

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        commands, truncated = device_command_attributes(self._catalogue.devices)
        attrs: dict[str, Any] = {
            "devices": [d.name for d in self._catalogue.devices],
            "commands": commands,
            ATTR_LAST_ACTIVITY: self._last_activity,
        }
        if truncated:
            attrs["commands_truncated"] = True
        return attrs

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._last_activity = last.attributes.get(ATTR_LAST_ACTIVITY)
        self._remember_activity()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._remember_activity()
        super()._handle_coordinator_update()

    def _remember_activity(self) -> None:
        if self.coordinator.data is not None and self.current_activity != POWER_OFF:
            self._last_activity = self.current_activity

    async def async_turn_on(self, **kwargs: Any) -> None:
        catalogue = self._catalogue
        if _is_power_off(kwargs.get(ATTR_ACTIVITY)):
            # PowerOff is in activity_list, so a dropdown picks it through
            # turn_on. Sent even when the hub reads off, like turn_off.
            await self._run("-1")
            return
        wanted = kwargs.get(ATTR_ACTIVITY) or self._last_activity
        activity = catalogue.activity(wanted) if wanted else None
        if activity is None and not kwargs.get(ATTR_ACTIVITY) and catalogue.activities:
            activity = catalogue.activities[0]
        if activity is None:
            raise HomeAssistantError(
                f"No activity {wanted!r} on the hub; it has: "
                f"{', '.join(self.activity_list) or 'none'}"
            )
        if activity.id == self._activity_id:
            _LOGGER.debug("%s is already running", activity.name)
            return
        await self._run(activity.id)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._run("-1")

    async def _run(self, activity_id: str) -> None:
        try:
            await self.coordinator.client.run_activity(activity_id)
        except HubError as err:
            raise HomeAssistantError(f"The hub didn't start the activity: {err}") from err
        await self.coordinator.async_request_refresh()

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        device_arg = kwargs.get(ATTR_DEVICE)
        if not device_arg:
            raise HomeAssistantError(
                f"send_command needs a device; the hub has: {self._device_names()}"
            )
        device = self._catalogue.device(device_arg)
        if device is None:
            raise HomeAssistantError(
                f"No device {device_arg!r} on the hub; it has: {self._device_names()}"
            )
        if (note := ambiguity_note(self._catalogue.devices, device_arg)) is not None:
            _LOGGER.info("%s", note)
        try:
            names = plan_device_commands(device, command)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        repeats = max(1, int(kwargs.get(ATTR_NUM_REPEATS) or 1))
        delay = max(0.0, float(kwargs.get(ATTR_DELAY_SECS, DEFAULT_DELAY_SECS) or 0))
        hold = max(0.0, float(kwargs.get(ATTR_HOLD_SECS) or 0))
        if hold and device.is_ha:
            _LOGGER.warning("%s is a Home Assistant device: holding repeats its command, "
                            "which can fire a toggle more than once", device.name)
        client = self.coordinator.client
        total = repeats * len(names)
        sent = 0
        for _ in range(repeats):
            for name in names:
                try:
                    if hold:
                        await self._hold(client, device.id, name, hold)
                    else:
                        result = await client.send_command(device.id, name)
                        if (why := engine_error(result.get("reply"))) is not None:
                            raise HomeAssistantError(
                                f"The hub didn't send {name} to {device.name}: {why}"
                            )
                except HubError as err:
                    raise HomeAssistantError(f"The hub didn't send {name} to {device.name}: {err}") from err
                sent += 1
                if delay and sent < total:
                    await asyncio.sleep(delay)

    async def _hold(self, client: HubClient, device_id: str, name: str, seconds: float) -> None:
        """Press, keep the hub's hold alive (its lease is 700 ms), then release."""
        hold_id = uuid.uuid4().hex
        await client.send_command(device_id, name, "press", hold_id)
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        try:
            while (remaining := end - loop.time()) > 0:
                await asyncio.sleep(min(HOLD_REFRESH_SECONDS, remaining))
                if end - loop.time() > 0:
                    await client.send_command(device_id, name, "hold", hold_id)
        finally:
            with suppress(HubError):
                await client.send_command(device_id, name, "release", hold_id)

    def _device_names(self) -> str:
        return ", ".join(d.name for d in self._catalogue.devices) or "none"
