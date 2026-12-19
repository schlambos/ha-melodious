"""One shared poll of the hub's catalogue and running activity."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .catalogue import Catalogue, current_activity_id
from .const import DOMAIN
from .hub import HubClient, HubError

_LOGGER = logging.getLogger(__name__)

# The state-version check is one cheap request; only an activity change pays
# for the full activity-config + activity-state read.
POLL = timedelta(seconds=5)
# One failed poll keeps the last answer, so a blip doesn't flap the entities.
GRACE_FAILURES = 1


class MelodiousCoordinator(DataUpdateCoordinator[tuple[Catalogue, str | None]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HubClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=POLL,
        )
        self.client = client
        self._failures = 0
        # The last stateVersion the hub reported; None forces a full read.
        self._state_version: str | None = None
        # The hub's sleep timer, read when its state version moves (setting,
        # cancelling and running out all move it). None: not known right now.
        self.sleep_timer: dict | None = None
        self.sleep_timer_read_at: datetime | None = None

    @property
    def catalogue(self) -> Catalogue:
        return self.data[0] if self.data else Catalogue((), ())

    @property
    def activity_id(self) -> str | None:
        return self.data[1] if self.data else None

    async def _async_update_data(self) -> tuple[Catalogue, str | None]:
        try:
            if self.data is not None and self._state_version is not None:
                changed, next_version = await self.client.state_version(self._state_version)
                if not changed:
                    self._failures = 0
                    return self.data
            else:
                # No version yet: omit the query parameter for a full read.
                _, next_version = await self.client.state_version(None)
            config = await self.client.activity_config()
            state = await self.client.activity_state()
        except HubError as err:
            self._failures += 1
            if self.data is not None and self._failures <= GRACE_FAILURES:
                return self.data
            raise UpdateFailed(str(err)) from err
        self._failures = 0
        await self._async_read_sleep_timer()
        # Only advance after the full read succeeded, so a failed fetch is
        # retried instead of being hidden behind an "unchanged" answer.
        self._state_version = next_version
        return Catalogue.from_config(config), current_activity_id(state)

    async def _async_read_sleep_timer(self) -> None:
        """Never fails the update: a hub without the route, or one that can't say, is unknown."""
        try:
            answer = await self.client.sleep_timer()
        except HubError:
            answer = None
        self._store_sleep_timer(answer)

    def set_sleep_timer(self, answer: dict | None) -> None:
        """Take the hub's answer to a set or cancel, without waiting for the next poll."""
        self._store_sleep_timer(answer)
        self.async_update_listeners()

    def _store_sleep_timer(self, answer: dict | None) -> None:
        # The hub reports seconds left; the end is that from when it said so.
        self.sleep_timer = answer
        self.sleep_timer_read_at = dt_util.utcnow()
