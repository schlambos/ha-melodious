"""Activity sensors for the hub and its mirrored devices.

The mirrored-device sensor is diagnostic: it says which running activity the
device belongs to and the role it plays there. The hub device's sensor is the
current activity and its member devices, the same view the remote exposes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback, async_get_current_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .catalogue import HubDevice
from .const import CONF_MIRROR_DEVICES
from .coordinator import MelodiousCoordinator
from .entity import hub_device_info, hub_key, mirror_device_info
from .hub import HubError
from .mirror import (
    activity_members,
    device_activity_name,
    device_activity_role,
    device_in_activity,
    mirrored_devices,
    pushed_device_keys,
    running_activity,
)

PARALLEL_UPDATES = 0

SERVICE_SET_SLEEP_TIMER = "set_sleep_timer"
SERVICE_CANCEL_SLEEP_TIMER = "cancel_sleep_timer"
SLEEP_TIMER_MAX_MINUTES = 240


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: MelodiousCoordinator = entry.runtime_data.coordinator
    added = False

    @callback
    def _add_sensors() -> None:
        nonlocal added
        if added or coordinator.data is None:
            return
        added = True
        devices = mirrored_devices(
            coordinator.catalogue,
            entry.options.get(CONF_MIRROR_DEVICES, []),
            pushed_device_keys(entry.options),
        )
        entities = [
            MirrorActivitySensor(coordinator, entry, device) for device in devices
        ]
        entities.append(HubActivitySensor(coordinator, entry))
        entities.append(HubSleepTimerSensor(coordinator, entry))
        async_add_entities(entities)

    # No platform when called outside Home Assistant's own setup.
    try:
        platform = async_get_current_platform()
    except RuntimeError:
        platform = None
    if platform is not None:
        platform.async_register_entity_service(
            SERVICE_SET_SLEEP_TIMER,
            {vol.Required("minutes"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=SLEEP_TIMER_MAX_MINUTES))},
            "async_set_sleep_timer",
        )
        platform.async_register_entity_service(
            SERVICE_CANCEL_SLEEP_TIMER, None, "async_cancel_sleep_timer")

    _add_sensors()
    if not added:
        # The hub was unreachable at setup; add the sensors once it answers.
        entry.async_on_unload(coordinator.async_add_listener(_add_sensors))


class MirrorActivitySensor(CoordinatorEntity[MelodiousCoordinator], SensorEntity):
    """Which running activity a mirrored device belongs to, and its role."""

    _attr_has_entity_name = True
    _attr_name = "Activity"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: MelodiousCoordinator,
        entry: ConfigEntry,
        device: HubDevice,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device.id
        self._attr_unique_id = f"{hub_key(entry)}_{device.id}_activity"
        self._attr_device_info = mirror_device_info(entry, device)

    @property
    def native_value(self) -> str:
        return device_activity_name(
            self.coordinator.catalogue, self.coordinator.activity_id, self._device_id
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        catalogue = self.coordinator.catalogue
        activity = running_activity(catalogue, self.coordinator.activity_id)
        member = device_in_activity(activity, self._device_id)
        return {
            "activity_id": activity.id if member else None,
            "role": device_activity_role(
                catalogue, self.coordinator.activity_id, self._device_id
            ),
        }


class HubActivitySensor(CoordinatorEntity[MelodiousCoordinator], SensorEntity):
    """The hub device's current activity and its member devices."""

    _attr_has_entity_name = True
    _attr_name = "Current activity"

    def __init__(
        self,
        coordinator: MelodiousCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{hub_key(entry)}_activity"
        self._attr_device_info = hub_device_info(entry)

    @property
    def native_value(self) -> str:
        return self.coordinator.catalogue.activity_name(self.coordinator.activity_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        catalogue = self.coordinator.catalogue
        activity = running_activity(catalogue, self.coordinator.activity_id)
        return {
            "activity_id": activity.id if activity is not None
            else self.coordinator.activity_id,
            "members": activity_members(catalogue, activity),
        }


class HubSleepTimerSensor(CoordinatorEntity[MelodiousCoordinator], SensorEntity):
    """When the hub's own sleep timer turns the running activity off.

    The hub keeps the timer, so it runs with Home Assistant stopped. The value
    is the end time, or unknown while no timer is set. The sensor is
    unavailable, never off, whenever the hub can't say what the timer is.
    """

    _attr_has_entity_name = True
    _attr_name = "Sleep timer"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: MelodiousCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{hub_key(entry)}_sleep_timer"
        self._attr_device_info = hub_device_info(entry)

    def _timer(self) -> dict | None:
        return self.coordinator.sleep_timer

    @property
    def available(self) -> bool:
        timer = self._timer()
        return (
            super().available
            and isinstance(timer, dict)
            and timer.get("state") in ("on", "off")
        )

    @property
    def native_value(self) -> datetime | None:
        timer = self._timer()
        read_at = self.coordinator.sleep_timer_read_at
        if not isinstance(timer, dict) or timer.get("state") != "on" or read_at is None:
            return None
        remaining = timer.get("remainingSeconds")
        if not isinstance(remaining, (int, float)) or remaining <= 0:
            return None
        return (read_at + timedelta(seconds=int(remaining))).replace(microsecond=0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        timer = self._timer()
        running = isinstance(timer, dict) and timer.get("state") == "on"
        return {"running": running}

    async def async_set_sleep_timer(self, minutes: int) -> None:
        """Turn the running activity off after this many minutes (replaces a running timer)."""
        await self._change(self.coordinator.client.set_sleep_timer(minutes))

    async def async_cancel_sleep_timer(self) -> None:
        await self._change(self.coordinator.client.cancel_sleep_timer())

    async def _change(self, call) -> None:
        try:
            answer = await call
        except HubError as err:
            raise HomeAssistantError(f"The hub refused the sleep timer: {err}") from err
        self.coordinator.set_sleep_timer(answer)
