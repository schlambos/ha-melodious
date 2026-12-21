"""Media players for hub devices mirrored into Home Assistant.

One entity per mirrored device, grouping the commands that map to media
player features: power, volume, mute, transport and input selection. The
hub reports no volume level, mute or playing state for these devices, so
none is claimed; on/off comes from activity membership and the source is
the last one picked here, like the power switch and input select beside
it. Commands with no media player feature stay buttons.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .catalogue import HubDevice, engine_error
from .const import CONF_MIRROR_DEVICES
from .coordinator import MelodiousCoordinator
from .entity import hub_key, mirror_device_info
from .hub import HubError
from .mirror import (
    MediaCommands,
    device_power_on,
    input_command,
    media_commands,
    mirror_device_config,
    mirrored_devices,
    pushed_device_keys,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: MelodiousCoordinator = entry.runtime_data.coordinator
    added = False

    @callback
    def _add_players() -> None:
        nonlocal added
        if added or coordinator.data is None:
            return
        added = True
        options = entry.options.get(CONF_MIRROR_DEVICES, [])
        devices = mirrored_devices(
            coordinator.catalogue,
            options,
            pushed_device_keys(entry.options),
        )
        async_add_entities(
            [
                MirrorMediaPlayer(
                    coordinator,
                    entry,
                    device,
                    (mirror_device_config(options, device.id) or {}).get(
                        "disabled_commands"
                    ),
                )
                for device in devices
            ]
        )

    _add_players()
    if not added:
        # The hub was unreachable at setup; add the players once it answers.
        entry.async_on_unload(coordinator.async_add_listener(_add_players))


class MirrorMediaPlayer(CoordinatorEntity[MelodiousCoordinator], MediaPlayerEntity):
    """One mirrored hub device as a media player, with assumed state."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_assumed_state = True

    def __init__(
        self,
        coordinator: MelodiousCoordinator,
        entry: ConfigEntry,
        device: HubDevice,
        disabled_commands: list[str] | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device.id
        self._initial_device = device
        self._disabled_commands = disabled_commands
        self._source: str | None = None
        self._last_activity_id = coordinator.activity_id
        self._attr_unique_id = f"{hub_key(entry)}_{device.id}_media_player"
        self._attr_device_info = mirror_device_info(entry, device)

    @property
    def _device(self) -> HubDevice:
        """The hub's current view of the device, falling back to setup time."""
        return (
            self.coordinator.catalogue.device_by_id(self._device_id)
            or self._initial_device
        )

    @property
    def _commands(self) -> MediaCommands:
        return media_commands(self._device, self._disabled_commands)

    @property
    def state(self) -> MediaPlayerState:
        if device_power_on(
            self.coordinator.catalogue, self.coordinator.activity_id, self._device_id
        ):
            return MediaPlayerState.ON
        return MediaPlayerState.OFF

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        commands = self._commands
        features = MediaPlayerEntityFeature(0)
        for command, feature in (
            (commands.power_on, MediaPlayerEntityFeature.TURN_ON),
            (commands.power_off, MediaPlayerEntityFeature.TURN_OFF),
            (
                commands.volume_up and commands.volume_down,
                MediaPlayerEntityFeature.VOLUME_STEP,
            ),
            (commands.mute, MediaPlayerEntityFeature.VOLUME_MUTE),
            (commands.play, MediaPlayerEntityFeature.PLAY),
            (commands.pause, MediaPlayerEntityFeature.PAUSE),
            (commands.stop, MediaPlayerEntityFeature.STOP),
            (commands.next_track, MediaPlayerEntityFeature.NEXT_TRACK),
            (commands.previous_track, MediaPlayerEntityFeature.PREVIOUS_TRACK),
            (commands.sources, MediaPlayerEntityFeature.SELECT_SOURCE),
        ):
            if command:
                features |= feature
        return features

    @property
    def source(self) -> str | None:
        return self._source

    @property
    def source_list(self) -> list[str]:
        return list(self._commands.sources)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"hub_device_id": self._device_id}

    @callback
    def _handle_coordinator_update(self) -> None:
        # The hub doesn't know the input after an activity change; forget
        # the optimistic pick instead of claiming it is still selected.
        activity_id = self.coordinator.activity_id
        if activity_id != self._last_activity_id:
            self._last_activity_id = activity_id
            self._source = None
        super()._handle_coordinator_update()

    async def async_turn_on(self) -> None:
        await self._send(self._commands.power_on, "power on")

    async def async_turn_off(self) -> None:
        await self._send(self._commands.power_off, "power off")

    async def async_volume_up(self) -> None:
        await self._send(self._commands.volume_up, "volume up")

    async def async_volume_down(self) -> None:
        await self._send(self._commands.volume_down, "volume down")

    async def async_mute_volume(self, mute: bool) -> None:
        # Mute on the hub is a toggle; it cannot honour true or false.
        await self._send(self._commands.mute, "mute")

    async def async_media_play(self) -> None:
        await self._send(self._commands.play, "play")

    async def async_media_pause(self) -> None:
        await self._send(self._commands.pause, "pause")

    async def async_media_stop(self) -> None:
        await self._send(self._commands.stop, "stop")

    async def async_media_play_pause(self) -> None:
        # The default picks play or pause by state, which is never playing
        # here; a device with its own PlayPause command gets that instead.
        command = self._commands.play_pause
        if command is None:
            await super().async_media_play_pause()
        else:
            await self._send(command, "play/pause")

    async def async_media_next_track(self) -> None:
        await self._send(self._commands.next_track, "next track")

    async def async_media_previous_track(self) -> None:
        await self._send(self._commands.previous_track, "previous track")

    async def async_select_source(self, source: str) -> None:
        device = self._device
        if source not in self.source_list:
            raise HomeAssistantError(f"{device.name} has no input {source!r}")
        command = input_command(device, source)
        if command is None:
            _LOGGER.warning(
                "%s has no input command for %r; its commands are: %s",
                device.name,
                source,
                ", ".join(device.commands[:60]),
            )
            raise HomeAssistantError(
                f"The hub has no command to select {source!r} on {device.name}"
            )
        try:
            result = await self.coordinator.client.send_command(device.id, command)
        except HubError as err:
            raise HomeAssistantError(
                f"The hub didn't select {source} on {device.name}: {err}"
            ) from err
        if (why := engine_error(result.get("reply"))) is not None:
            raise HomeAssistantError(
                f"The hub didn't select {source} on {device.name}: {why}"
            )
        self._source = source
        self.async_write_ha_state()

    async def _send(self, command: str | None, name: str) -> None:
        device = self._device
        if not command:
            raise HomeAssistantError(
                f"{device.name} has no {name} command on the hub"
            )
        try:
            result = await self.coordinator.client.send_command(device.id, command)
        except HubError as err:
            raise HomeAssistantError(
                f"The hub didn't send {command} to {device.name}: {err}"
            ) from err
        if (why := engine_error(result.get("reply"))) is not None:
            raise HomeAssistantError(
                f"The hub didn't send {command} to {device.name}: {why}"
            )
