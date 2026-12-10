"""Diagnostics for Melodious."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import CONF_WEBHOOK_ID

# The webhook ID lets anyone who has it send commands into Home Assistant,
# and the hub password guards the hub's web UI. Neither leaves in a download
# that users attach to a bug report.
TO_REDACT = {CONF_WEBHOOK_ID, CONF_PASSWORD}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry, with the secrets masked."""
    return {
        "entry": async_redact_data(
            {"data": dict(entry.data), "options": dict(entry.options)}, TO_REDACT
        )
    }
