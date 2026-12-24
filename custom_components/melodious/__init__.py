"""Melodious: Home Assistant entities as devices on a Melodious Harmony hub.

Each exposed entity becomes an ordinary Harmony device on the hub, so it can
sit in activities and on remote buttons. Its commands are IP commands: the
hub's engine posts {"device": <entity_id>, "command": <value>} to this
integration's webhook, which runs the matching service call. No Home
Assistant token lives on the hub; the webhook ID is the only secret.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import time
from typing import Any
from urllib.parse import urlparse

from aiohttp import web

from homeassistant.components import persistent_notification, webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME, STATE_UNAVAILABLE, Platform
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .address import hub_host_port, hubs_match, migrate_hub_entry_data, normalize_hub_id
from .const import (
    CONF_AUTOMATION_ENTITIES,
    CONF_DEVICES,
    CONF_ENTITIES,
    CONF_HA_URL,
    CONF_THEATER_LINKS,
    CONF_WEBHOOK_ID,
    DEFAULT_PORT,
    DOMAIN,
    PUSH_DELAY_SECONDS,
    REFUSED_RETRY_SECONDS,
    RETRY_SECONDS,
    STATE_DEBOUNCE_SECONDS,
    STATE_HEARTBEAT_SECONDS,
)
from .coordinator import MelodiousCoordinator
from .devices import (
    DeviceGroup,
    Entity,
    allowed_values,
    automation_service_call,
    build_automation_list,
    build_automation_state_map,
    build_combined_set,
    build_device_set,
    build_state_payload,
    flatten_deduped,
    resolve_v2_command,
    service_call,
    skip_reason,
)
from .entity import device_info_value, hub_device_info
from .hub import HubClient, HubError, HubRefused, fetch_hub_id, mask_webhook_id, redact_secrets
from .webos import POLL_SECONDS, WebOSObservations

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.REMOTE,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.MEDIA_PLAYER,
]

type MelodiousConfigEntry = ConfigEntry[MelodiousRuntime]


def hub_client(hass: HomeAssistant, data: dict[str, Any]) -> HubClient:
    return HubClient(
        async_get_clientsession(hass),
        data[CONF_HOST],
        data[CONF_PORT],
        data.get(CONF_USERNAME) or None,
        data.get(CONF_PASSWORD) or None,
        data.get(CONF_WEBHOOK_ID) or None,
    )


def redact_webhook_url(url: str) -> str:
    """A webhook URL that is safe to log or show, with the ID masked.

    Keeps the scheme, host, port and /api/webhook/, and replaces the ID
    with its last 4 characters. Anything that is not a webhook URL loses
    its path entirely, so a malformed stored target cannot leak either.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}"
        marker = "/api/webhook/"
        if marker in parsed.path:
            webhook_id = parsed.path.split(marker, 1)[1].split("/", 1)[0]
            return f"{origin}/api/webhook/{mask_webhook_id(webhook_id)}"
        return origin
    return "…"


def _webhook_parts(url: str) -> tuple[str, str | None]:
    """(origin, webhook ID) for comparing two webhook targets."""
    parsed = urlparse(url.strip())
    origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" if parsed.netloc else ""
    marker = "/api/webhook/"
    webhook_id = parsed.path.split(marker, 1)[1].split("/", 1)[0] if marker in parsed.path else None
    return origin, webhook_id or None


def webhook_mismatch_detail(stored: str, sent: str) -> str:
    """Which part of two webhook targets differs, without naming either ID."""
    stored_origin, stored_id = _webhook_parts(stored)
    sent_origin, sent_id = _webhook_parts(sent)
    host_differs = stored_origin != sent_origin
    id_differs = stored_id != sent_id
    if host_differs and id_differs:
        return "both the host and the webhook ID differ"
    if host_differs:
        return "only the host differs"
    if id_differs:
        return "only the webhook ID differs"
    return "the targets differ"


def _domain_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Melodious entries HA knows, minus disabled ones; [] when unavailable."""
    async_entries = getattr(getattr(hass, "config_entries", None), "async_entries", None)
    if not callable(async_entries):
        return []
    try:
        return [entry for entry in async_entries(DOMAIN)
                if getattr(entry, "disabled_by", None) is None]
    except Exception:
        return []


def _entry_order_key(entry: ConfigEntry, index: int) -> tuple[float, int, str]:
    """Creation order for duplicate arbitration: oldest first.

    ``created_at`` decides; the entry's place in HA's entry list and then
    its entry_id break ties. HA mints entry_ids as time-ordered ULIDs, so
    legacy entries whose created_at is their load time still order by
    creation, identically on every restart.
    """
    created_at = getattr(entry, "created_at", None)
    timestamp = created_at.timestamp() if hasattr(created_at, "timestamp") else 0.0
    return (timestamp, index, str(getattr(entry, "entry_id", "") or ""))


def _entry_hub_key(entry: ConfigEntry) -> str:
    """An entry's fallback identity: its normalised stored host:port."""
    data = getattr(entry, "data", {}) or {}
    return hub_host_port(data.get(CONF_HOST), data.get(CONF_PORT), DEFAULT_PORT)


class MelodiousRuntime:
    """Keeps the hub's Home Assistant devices in step with the exposed entities."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.client = hub_client(hass, entry.data)
        self.store: Store[dict] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        # The set the hub last took, and the commands a webhook call may run.
        self.sent: dict | None = None
        # The set the hub last refused: re-sending it gets the same answer.
        self._refused: dict | None = None
        self._refused_at = 0.0
        self._hub_seed: dict | None = None
        self.allowed: dict[str, set[str]] = {}
        self.taken_names: set[str] = set()
        self._lock = asyncio.Lock()
        self._timer: CALLBACK_TYPE | None = None
        # Volatile state push (separate lock/timer from the device-set writer).
        self._state_lock = asyncio.Lock()
        self._state_timer: CALLBACK_TYPE | None = None
        self._state_seq = 0
        self._last_state_push = 0.0
        self._ha_state_supported: bool | None = None
        self._ha_state_skip_logged = False
        self._ha_automation_supported: bool | None = None
        self._ha_automation_skip_logged = False
        self._allowed_automation: set[str] = set()
        self.coordinator: MelodiousCoordinator | None = None
        # The hub's device-registry id, which mirrored devices link to.
        self.hub_device_id: str | None = None
        self.webos = WebOSObservations(self._read_webos, self._webos_is_on)
        # Duplicate-hub guard: this hub's reported Hub ID (None until asked,
        # or when the hub reports none) and whether an older entry already
        # serves the same hub. A passive entry pushes nothing to the hub;
        # see _async_refresh_duplicate_state.
        self.hub_id: str | None = None
        self._passive = False
        self._active_entry_id: str | None = None
        self._duplicate_issue_for: str | None = None

    def _webos_is_on(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state in ("on", "idle", "playing", "paused", "buffering")

    async def _read_webos(self, entity_id: str, uri: str) -> dict:
        return await self.hass.services.async_call(
            "webostv", "command", {"entity_id": entity_id, "command": uri},
            blocking=True, return_response=True,
        )

    def _with_webos(self, entity: Entity) -> Entity:
        if entity.platform == "webostv":
            entity.webos_inputs = self.webos.ports.get(entity.entity_id)
            entity.webos_theater = self.webos.theater(entity.entity_id)
        return entity

    async def async_refresh_webos(self) -> None:
        selected = self.entities() + [m for g in self.groups() for m in g.entities]
        await self.webos.refresh([e.entity_id for e in selected
                                  if e.platform == "webostv" and e.domain == "media_player"])
        self.schedule_state_push(immediate=True)
        self._schedule_push_if_changed()

    @callback
    def _webos_poll_fired(self, _now: Any) -> None:
        self.entry.async_create_background_task(
            self.hass, self.async_refresh_webos(), f"{DOMAIN} webOS observations",
        )

    @property
    def webhook_url(self) -> str:
        return f"{self.entry.data[CONF_HA_URL].rstrip('/')}/api/webhook/{self.entry.data[CONF_WEBHOOK_ID]}"

    def log_safe(self, text: str) -> str:
        """Text with any webhook ID masked, safe for a log or notification."""
        return redact_secrets(text, str(self.entry.data.get(CONF_WEBHOOK_ID) or ""))

    async def async_load(self) -> None:
        self.sent = await self.store.async_load()
        self.allowed = allowed_values(self.sent or {})
        self._allowed_automation = {
            str(item["entity"])
            for item in (self.sent or {}).get("automation", [])
            if isinstance(item, dict) and isinstance(item.get("entity"), str)
        }

    async def _async_other_hub_id(self, entry: ConfigEntry) -> str | None:
        """Another entry's Hub ID: its runtime's cache, else ask its hub."""
        cached = normalize_hub_id(
            getattr(getattr(entry, "runtime_data", None), "hub_id", None))
        if cached is not None:
            return cached
        try:
            client = hub_client(self.hass, entry.data)
        except Exception:
            return None
        return await fetch_hub_id(client)

    @callback
    def _raise_duplicate_issue(self, active_entry: ConfigEntry) -> None:
        if not isinstance(getattr(self.hass, "data", None), dict):
            return
        from homeassistant.helpers import issue_registry as ir

        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"duplicate_hub_{self.entry.entry_id}",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="duplicate_hub",
            translation_placeholders={
                "active": str(getattr(active_entry, "title", "") or active_entry.entry_id),
                "passive": str(getattr(self.entry, "title", "") or self.entry.entry_id),
            },
        )
        self._duplicate_issue_for = active_entry.entry_id

    def _duplicate_issue_exists(self) -> bool:
        """Whether the repair issue is actually in the registry.

        Loading the registry replaces its issues with the stored ones, so
        an issue raised during setup may not survive a late load; the
        passive heartbeat re-raises it when it is missing. When the
        registry cannot be asked (test doubles), assume it is there.
        """
        try:
            from homeassistant.helpers import issue_registry as ir

            issue = ir.async_get(self.hass).async_get_issue(
                DOMAIN, f"duplicate_hub_{self.entry.entry_id}")
        except Exception:
            return True
        return bool(issue and issue.active)

    @callback
    def _clear_duplicate_issue(self) -> None:
        if self._duplicate_issue_for is None:
            return
        self._duplicate_issue_for = None
        if not isinstance(getattr(self.hass, "data", None), dict):
            return
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(self.hass, DOMAIN, f"duplicate_hub_{self.entry.entry_id}")

    def _become_active(self) -> None:
        was_passive = self._passive
        self._passive = False
        self._active_entry_id = None
        self._clear_duplicate_issue()
        if was_passive:
            _LOGGER.info(
                "Entry %r is the only Melodious entry left for its hub and is active again",
                self.entry.title,
            )

    async def _async_refresh_duplicate_state(self) -> bool:
        """Re-settle which entry for this hub may push; True when passive.

        Two entries for one hub (typed, say, once as an IP and once as a
        hostname) each force-push a replacement device set and flip the
        hub's stored webhook, deleting each other's devices in turn. So:
        the hub is identified by the Hub ID it reports in /api/version,
        falling back to the normalised host:port when it reports none; the
        oldest entry for it (by creation) stays active and every other one
        goes passive — no device sets, no state pushes, no webhook updates,
        and webhook commands are not run. A passive entry's entities still
        read hub state and still send commands to the hub (its remote and
        mirrored-device buttons): those are read-only or one-shot user
        actions that cannot overwrite the active entry's device set.
        Nothing stored is merged, moved or deleted; the user removes the
        duplicate, and the remaining entry picks up pushing on its own.
        """
        entries = _domain_entries(self.hass)
        if len(entries) <= 1:
            self._become_active()
            return False
        if self.hub_id is None:
            self.hub_id = await fetch_hub_id(self.client)
        own_id = self.entry.entry_id
        ordered = sorted(enumerate(entries),
                         key=lambda pair: _entry_order_key(pair[1], pair[0]))
        if all(other.entry_id != own_id for _index, other in ordered):
            ordered.append((len(ordered), self.entry))
        candidates: list[tuple[ConfigEntry, str | None]] = []
        for _index, other in ordered:
            if other.entry_id == own_id:
                candidates.append((other, self.hub_id))
                continue
            # With no Hub ID of our own the fallback decides anyway, so
            # asking the other hub cannot change the answer.
            other_id = await self._async_other_hub_id(other) if self.hub_id else None
            if hubs_match((self.hub_id, _entry_hub_key(self.entry)),
                          (other_id, _entry_hub_key(other))):
                candidates.append((other, other_id))
        # ordered is oldest first, so candidates[0] is the senior entry.
        active_entry, _active_id = candidates[0]
        if active_entry.entry_id == own_id:
            self._become_active()
            return False
        matched_by = "Hub ID" if self.hub_id and _active_id else "host:port"
        newly = not self._passive or self._active_entry_id != active_entry.entry_id
        self._passive = True
        self._active_entry_id = active_entry.entry_id
        if newly:
            _LOGGER.warning(
                "Two Melodious entries point at the same hub (matched by %s): %r and %r. "
                "Only the oldest entry (%r) sends devices and state to the hub; %r stays "
                "passive and will not overwrite them. Remove the duplicate entry in "
                "Settings > Devices & services.",
                matched_by,
                active_entry.title,
                self.entry.title,
                active_entry.title,
                self.entry.title,
            )
            self._raise_duplicate_issue(active_entry)
        elif self._duplicate_issue_for != active_entry.entry_id \
                or not self._duplicate_issue_exists():
            self._raise_duplicate_issue(active_entry)
        return True

    async def _async_promote_after_removal(self) -> None:
        """After a duplicate entry was removed: push if this entry took over."""
        if not self._passive:
            return
        if await self._async_refresh_duplicate_state():
            return
        await self.async_push(force=True)

    @staticmethod
    def _command_name(reg_entry: Any) -> str | None:
        """An entity's own name without HA's device-name prefix (HA#32)."""
        if reg_entry is None:
            return None
        own = getattr(reg_entry, "name", None) or getattr(reg_entry, "original_name", None)
        return str(own).strip() if own else None

    def _last_known_name(self, entity_id: str | None = None, key: str | None = None) -> str | None:
        """The name the hub (or the stored set) already has for this device.

        An entity with no state at push time must keep that name rather
        than being renamed to its raw entity id on the hub.
        """
        previous = self._previous()
        for lookup in (entity_id, key):
            device = previous.get(lookup) if lookup else None
            if device and device.get("name"):
                return str(device["name"])
        return None

    def entities(self) -> list[Entity]:
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        out = []
        for entity_id in self.entry.options.get(CONF_ENTITIES, []):
            state = self.hass.states.get(entity_id)
            reg_entry = registry.async_get(entity_id)
            device_id = reg_entry.device_id if reg_entry else None
            platform = reg_entry.platform if reg_entry else None
            command_name = self._command_name(reg_entry)
            if state is None:
                out.append(Entity(entity_id,
                                 self._last_known_name(entity_id) or entity_id,
                                 available=False,
                                 device_id=device_id, platform=platform,
                                 state=STATE_UNAVAILABLE, command_name=command_name))
                continue
            name = state.name
            if state.state == STATE_UNAVAILABLE and (not name or name == entity_id):
                # A restored unavailable state may carry no friendly name.
                name = self._last_known_name(entity_id) or name
            out.append(
                Entity(
                    entity_id,
                    name,
                    # Scenes, scripts and buttons sit at "unknown" until used.
                    available=state.state != STATE_UNAVAILABLE,
                    supported_features=int(state.attributes.get("supported_features") or 0),
                    attributes=dict(state.attributes),
                    device_id=device_id,
                    platform=platform,
                    state=state.state,
                    command_name=command_name,
                )
            )
        return [self._with_webos(e) for e in out]

    def groups(self) -> list[DeviceGroup]:
        """The selected HA devices expanded through the entity registry."""
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        from homeassistant.helpers.entity_registry import async_entries_for_device

        groups = []
        for item in self.entry.options.get(CONF_DEVICES, []):
            device_id = item.get("device_id")
            device = dev_reg.async_get(device_id) if device_id else None
            name = (device.name_by_user or device.name) if device else (
                self._last_known_name(key=item.get("key")) or item.get("device_id"))
            manufacturer = device.manufacturer if device else None
            model = device.model if device else None
            wanted = set(item.get("entities") or [])
            members = []
            for reg_entry in async_entries_for_device(ent_reg, device_id):
                if wanted and reg_entry.entity_id not in wanted:
                    continue
                state = self.hass.states.get(reg_entry.entity_id)
                member_name = state.name if state else (
                    self._last_known_name(reg_entry.entity_id) or reg_entry.entity_id)
                if state and state.state == STATE_UNAVAILABLE and (
                        not member_name or member_name == reg_entry.entity_id):
                    member_name = self._last_known_name(reg_entry.entity_id) or member_name
                members.append(Entity(
                    reg_entry.entity_id,
                    member_name,
                    available=False if state is None else state.state != STATE_UNAVAILABLE,
                    supported_features=int((state.attributes.get("supported_features") or 0))
                    if state else 0,
                    attributes=dict(state.attributes) if state else {},
                    device_id=device_id,
                    platform=reg_entry.platform,
                    state=state.state if state else STATE_UNAVAILABLE,
                    command_name=self._command_name(reg_entry),
                ))
            groups.append(DeviceGroup(device_id, name or device_id, manufacturer, model,
                                      [self._with_webos(e) for e in members]))
        return groups

    def _previous(self) -> dict[str, dict]:
        """The last sent set indexed by key and by entity, plus retained hub seeds."""
        previous: dict[str, dict] = {}
        for source in (self.sent, self._hub_seed):
            for device in (source or {}).get("devices", []):
                if device.get("key"):
                    previous.setdefault(device["key"], device)
                    for item in device.get("entities", []):
                        previous.setdefault(item["entity"], device)
                elif device.get("entity"):
                    previous.setdefault(device["entity"], device)
        return previous

    def _device_keys(self) -> dict[str, str]:
        keys = {}
        for item in self.entry.options.get(CONF_DEVICES, []):
            if item.get("device_id") and item.get("key"):
                keys[item["device_id"]] = item["key"]
        return keys

    def _disabled(self) -> dict[str, set[str]]:
        return {
            item["device_id"]: set(item.get("disabled_commands") or [])
            for item in self.entry.options.get(CONF_DEVICES, [])
            if item.get("device_id")
        }

    def _power_entities(self) -> dict[str, str]:
        return {
            item["device_id"]: str(item["power_entity"])
            for item in self.entry.options.get(CONF_DEVICES, [])
            if item.get("device_id") and item.get("power_entity")
        }

    def automation_entity_ids(self) -> list[str]:
        raw = self.entry.options.get(CONF_AUTOMATION_ENTITIES) or []
        return sorted({str(eid) for eid in raw if isinstance(eid, str) and "." in eid})

    def automation_entities(self, extra_ids: set[str] | None = None) -> list[Entity]:
        ids = sorted(set(self.automation_entity_ids()) | (extra_ids or set()))
        out = []
        for entity_id in ids:
            state = self.hass.states.get(entity_id)
            if state is None:
                out.append(Entity(entity_id, self._last_known_name(entity_id) or entity_id,
                                  available=False, state=STATE_UNAVAILABLE))
                continue
            name = state.name
            if state.state == STATE_UNAVAILABLE and (not name or name == entity_id):
                name = self._last_known_name(entity_id) or name
            out.append(Entity(
                entity_id,
                name,
                available=state.state != STATE_UNAVAILABLE,
                supported_features=int(state.attributes.get("supported_features") or 0),
                attributes=dict(state.attributes),
                state=state.state,
            ))
        return out

    def _build(self, warnings: list[str] | None = None) -> dict:
        previous = self._previous()
        groups = self.groups()
        if groups:
            device_set, _ = build_combined_set(
                self.webhook_url, groups, self.entities(), self._device_keys(),
                self._disabled(), previous, self.taken_names, warnings,
                self._power_entities(),
            )
            return device_set
        return build_device_set(self.webhook_url, self.entities(), previous, self.taken_names)

    def _attach_automation(self, device_set: dict, supported: bool | None) -> dict:
        auto_ids = self.automation_entity_ids()
        had_auto = bool((self.sent or {}).get("automation"))
        if supported and (auto_ids or had_auto):
            device_set["automation"] = build_automation_list(
                self.automation_entities(),
                previous=(self.sent or {}).get("automation"),
            )
        elif supported is False and auto_ids and not self._ha_automation_skip_logged:
            self._ha_automation_skip_logged = True
            _LOGGER.warning(
                "Hub does not advertise ha-automation in /api/version; "
                "update Melodious on the hub to show Home Assistant entities on screen remotes"
            )
        return device_set

    def _refused_recently(self, device_set: dict) -> bool:
        return device_set == self._refused and \
            time.monotonic() - self._refused_at < REFUSED_RETRY_SECONDS

    @callback
    def _schedule_push_if_changed(self) -> None:
        if self._passive or self._timer is not None or self.sent is None:
            return
        device_set = self._attach_automation(
            self._build(), self._ha_automation_supported
        )
        if device_set != self.sent and not self._refused_recently(device_set):
            self._timer = async_call_later(self.hass, PUSH_DELAY_SECONDS, self._timer_fired)

    async def async_push(self, force: bool = False) -> None:
        """Send the set to the hub. The hub saves nothing when it hasn't changed."""
        was_passive = self._passive
        if await self._async_refresh_duplicate_state():
            return
        if was_passive:
            # Just took over from a removed duplicate: the hub's set and
            # stored webhook may be the other entry's, so send ours.
            force = True
        self._cancel_timer()
        warnings: list[str] = []
        async with self._lock:
            try:
                self.taken_names = await self.client.device_names()
                if self.sent is None and self._hub_seed is None:
                    try:
                        self._hub_seed = {"devices": await self.client.ha_devices()}
                    except HubError:
                        self._hub_seed = {"devices": []}
                groups = self.groups()
                try:
                    features = await self.client.features()
                    self._ha_state_supported = "ha-state" in features
                    self._ha_automation_supported = "ha-automation" in features
                except HubError:
                    features = {"ha-devices-v2"} if groups else set()
                    self._ha_automation_supported = False
                if groups:
                    if "ha-devices-v2" not in features:
                        persistent_notification.async_create(
                            self.hass,
                            "Update Melodious on the hub to merge devices; "
                            "sending one device per entity until then.",
                            title="Melodious",
                            notification_id=f"{DOMAIN}_{self.entry.entry_id}_v2",
                        )
                        flat = flatten_deduped(groups, self.entities())
                        device_set = build_device_set(
                            self.webhook_url, flat, self._previous(), self.taken_names)
                    else:
                        persistent_notification.async_dismiss(
                            self.hass, f"{DOMAIN}_{self.entry.entry_id}_v2")
                        device_set = self._build(warnings)
                else:
                    device_set = self._build(warnings)
                self._attach_automation(device_set, bool(self._ha_automation_supported))
                for warning in warnings:
                    _LOGGER.warning("Home Assistant device trimmed: %s", warning)
                if self.sent is None and not device_set["devices"] and not device_set.get("automation"):
                    # A new entry, nothing picked yet: removing and re-adding
                    # the integration lands here. The hub treats a set as the
                    # whole list and deletes every Home Assistant device an
                    # activity or button doesn't use, so sending "none" would
                    # wipe what async_remove_entry left in place. The picked
                    # devices reuse the hub's own (_hub_seed) once Configure
                    # saves them.
                    _LOGGER.info(
                        "No Home Assistant devices are picked yet; leaving the "
                        "hub's Home Assistant devices as they are")
                    return
                if not force and (device_set == self.sent or self._refused_recently(device_set)):
                    return
                result = await self.client.commit(device_set)
            except HubRefused as err:
                safe_err = self.log_safe(str(err))
                _LOGGER.warning("The hub refused the Home Assistant devices: %s", safe_err)
                self._refused = device_set
                self._refused_at = time.monotonic()
                persistent_notification.async_create(
                    self.hass,
                    f"The hub didn't take the change: {safe_err}",
                    title="Melodious",
                    notification_id=f"{DOMAIN}_{self.entry.entry_id}",
                )
                return
            except HubError as err:
                _LOGGER.warning(
                    "Could not update the hub's devices, trying again in %ss: %s",
                    RETRY_SECONDS, self.log_safe(str(err)))
                self._timer = async_call_later(self.hass, RETRY_SECONDS, self._timer_fired)
                return
            stored_webhook = result.get("webhook")
            if isinstance(stored_webhook, str) and stored_webhook and stored_webhook != self.webhook_url:
                detail = webhook_mismatch_detail(stored_webhook, self.webhook_url)
                _LOGGER.warning(
                    "Hub stored a different webhook target than the integration sent: "
                    "stored %s, sent %s (%s)",
                    redact_webhook_url(stored_webhook), redact_webhook_url(self.webhook_url), detail)
                persistent_notification.async_create(
                    self.hass,
                    f"The hub will post device commands to {redact_webhook_url(stored_webhook)}, but this "
                    f"integration listens at {redact_webhook_url(self.webhook_url)}. Hub commands for Home "
                    f"Assistant devices will not arrive until both agree ({detail}). Check the Home "
                    "Assistant address in the integration settings.",
                    title="Melodious",
                    notification_id=f"{DOMAIN}_{self.entry.entry_id}_webhook",
                )
            prev_devices = (self.sent or {}).get("devices", []) + (self._hub_seed or {}).get("devices", [])
            self.sent = device_set
            self._refused = None
            self.allowed = allowed_values(device_set)
            self._allowed_automation = {
                str(item["entity"])
                for item in device_set.get("automation") or []
                if isinstance(item, dict) and isinstance(item.get("entity"), str)
            }
            auto_reply = result.get("automation") if isinstance(result.get("automation"), dict) else {}
            for item in auto_reply.get("retained") or []:
                if isinstance(item, dict) and isinstance(item.get("entity"), str):
                    self._allowed_automation.add(item["entity"])
            await self.store.async_save(device_set)
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{self.entry.entry_id}")
            retained = [item for item in (result.get("retained") or []) if isinstance(item, dict)]
            retained_id = f"{DOMAIN}_{self.entry.entry_id}_retained"
            if retained:
                retained_names = {str(item.get("name", "")).lower() for item in retained}
                kept_seeds: list[dict] = []
                seen_keys: set[str] = set()
                for device in prev_devices:
                    dkey = str(device.get("key") or device.get("entity") or "")
                    if dkey and dkey not in seen_keys and str(device.get("name", "")).lower() in retained_names:
                        seen_keys.add(dkey)
                        kept_seeds.append(device)
                self._hub_seed = {"devices": kept_seeds} if kept_seeds else None
                parts = []
                for item in retained:
                    name = str(item.get("name") or item.get("deviceId") or "unknown")
                    where = ", ".join(str(w) for w in (item.get("usedBy") or []) if w)
                    parts.append(f"{name} ({where})" if where else name)
                summary = ", ".join(parts)
                _LOGGER.warning("Hub kept Home Assistant device(s) still in use: %s", summary)
                persistent_notification.async_create(
                    self.hass,
                    f"Other Home Assistant devices were synced, but the hub kept devices still "
                    f"used by activities or buttons: {summary}. Remove them from their activities "
                    f"and buttons on the hub to delete them.",
                    title="Melodious",
                    notification_id=retained_id,
                )
            else:
                self._hub_seed = None
                persistent_notification.async_dismiss(self.hass, retained_id)
            if result.get("changed"):
                _LOGGER.info(
                    "Hub devices: added %s, updated %s, removed %s",
                    result.get("added") or [], result.get("updated") or [], result.get("removed") or [],
                )
        self.schedule_state_push(immediate=True)

    @callback
    def _timer_fired(self, _now: Any) -> None:
        self._timer = None
        self.entry.async_create_background_task(self.hass, self.async_push(), f"{DOMAIN} push")

    @callback
    def _cancel_timer(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None

    @callback
    def _cancel_state_timer(self) -> None:
        if self._state_timer:
            self._state_timer()
            self._state_timer = None

    @callback
    def schedule_state_push(self, immediate: bool = False) -> None:
        """Push now if the last push was long enough ago, else once the interval is up."""
        if self._passive or self._state_timer is not None or self.sent is None:
            return
        now = time.monotonic()
        elapsed = now - self._last_state_push
        if immediate and elapsed >= STATE_DEBOUNCE_SECONDS:
            self.entry.async_create_background_task(
                self.hass, self.async_push_state(), f"{DOMAIN} state push"
            )
            return
        delay = STATE_DEBOUNCE_SECONDS if not immediate else max(0.1, STATE_DEBOUNCE_SECONDS - elapsed)
        if elapsed < STATE_DEBOUNCE_SECONDS:
            delay = max(delay, STATE_DEBOUNCE_SECONDS - elapsed)
        self._state_timer = async_call_later(self.hass, delay, self._state_timer_fired)

    @callback
    def _state_timer_fired(self, _now: Any) -> None:
        self._state_timer = None
        self.entry.async_create_background_task(
            self.hass, self.async_push_state(), f"{DOMAIN} state push"
        )

    def _duplicate_check_stale(self) -> bool:
        """Whether duplicate arbitration may be unresolved: several entries
        exist and some hub's Hub ID is still unknown (unreachable when its
        entry set up, not loaded yet, or a hub with no /api/version)."""
        entries = _domain_entries(self.hass)
        if len(entries) <= 1:
            return False
        if self.hub_id is None:
            return True
        return any(
            normalize_hub_id(getattr(getattr(other, "runtime_data", None), "hub_id", None))
            is None
            for other in entries
            if other.entry_id != self.entry.entry_id
        )

    @callback
    def _heartbeat_fired(self, _now: Any) -> None:
        if self._passive or self._duplicate_check_stale():
            # Passive (a removal may have freed this entry), or unable to
            # tell duplicates apart yet: re-settle in the background, at
            # most once a heartbeat.
            self.entry.async_create_background_task(
                self.hass, self._async_duplicate_heartbeat(), f"{DOMAIN} duplicate check",
            )
            return
        self.schedule_state_push(immediate=True)

    async def _async_duplicate_heartbeat(self) -> None:
        was_passive = self._passive
        if await self._async_refresh_duplicate_state():
            return
        if was_passive:
            await self.async_push(force=True)
            return
        self.schedule_state_push(immediate=True)

    async def async_push_state(self) -> None:
        """Push one batched volatile state snapshot for all exposed devices."""
        if self._passive or self.sent is None:
            return
        async with self._state_lock:
            now = time.monotonic()
            if (now - self._last_state_push) < STATE_DEBOUNCE_SECONDS:
                self.schedule_state_push(immediate=False)
                return
            if self._ha_state_supported is None:
                features = await self.client.features()
                self._ha_state_supported = "ha-state" in features
                self._ha_automation_supported = "ha-automation" in features
            if not self._ha_state_supported:
                if not self._ha_state_skip_logged:
                    self._ha_state_skip_logged = True
                    _LOGGER.debug("Hub does not advertise ha-state in /api/version; skipping state pushes")
                return
            self._state_seq += 1
            payload = build_state_payload(
                self.groups(), self.entities(), self.sent, self._state_seq, int(time.time()),
                self.entry.options.get(CONF_THEATER_LINKS),
            )
            if self._ha_automation_supported and (
                self.automation_entity_ids() or self._allowed_automation
            ):
                payload["automation"] = build_automation_state_map(
                    self.automation_entities(extra_ids=self._allowed_automation)
                )
            self._last_state_push = time.monotonic()
            try:
                await self.client.push_state(payload)
            except HubError as err:
                _LOGGER.debug("Could not push Home Assistant state to the hub: %s", self.log_safe(str(err)))

    @callback
    def async_state_changed(self, _event: Event[EventStateChangedData]) -> None:
        """Push the device set only when it would change; push state straight away."""
        entity_id = _event.data.get("entity_id")
        if entity_id in self.webos.ports or entity_id in self.webos.live:
            self.webos.invalidate(entity_id)
            # HA's source/state event refreshes observations immediately; the
            # interval also catches changes not represented in HA attributes.
            self._webos_poll_fired(None)
        self.schedule_state_push(immediate=True)
        self._schedule_push_if_changed()

    def _find_device(self, device_key: str) -> dict | None:
        for device in (self.sent or {}).get("devices", []):
            if device.get("key") == device_key or device.get("entity") == device_key:
                return device
        return None

    @callback
    def run(self, device_key: str, value: str) -> None:
        """Run one webhook call, without waiting: the hub drops IP commands queued over 500 ms."""
        if self._passive:
            # The hub's devices and webhook target belong to the active
            # entry; a passive entry must not act on commands for them.
            _LOGGER.warning(
                "Ignoring %s for %s: this entry is passive because another "
                "Melodious entry already serves this hub",
                self.log_safe(value), self.log_safe(device_key))
            return
        if value not in self.allowed.get(device_key, set()):
            _LOGGER.warning(
                "Ignoring %s for %s: not a command Melodious set up",
                self.log_safe(value), self.log_safe(device_key))
            return
        device = self._find_device(device_key)
        entity_id, action, command_name = device_key, value, value
        if device is not None and device.get("key"):
            resolved = resolve_v2_command(device, value)
            if resolved is None:
                _LOGGER.warning("Ignoring %s for %s: unknown alias", value, device_key)
                return
            entity_id, action = resolved
        if device is not None:
            command_name = next(
                (c["name"] for c in device.get("commands", []) if c.get("value") == value),
                value,
            )
        state = self.hass.states.get(entity_id)
        attributes = dict(state.attributes) if state else {}
        platform = next(
            (e.platform for e in self.entities() + [
                m for g in self.groups() for m in g.entities
            ] if e.entity_id == entity_id),
            None,
        )
        call = service_call(entity_id, action, attributes, platform, state.state if state else None)
        if call is None:
            _LOGGER.warning("Ignoring %s for %s: no service for it", value, entity_id)
            return
        domain, service, data = call
        _LOGGER.info("Hub sent %s for %s: %s.%s", value, entity_id, domain, service)
        self.hass.bus.async_fire(
            "melodious.command_received",
            {
                "hub": self.entry.data.get("host"),
                "device": device.get("name") if device else device_key,
                "device_key": device.get("key", device.get("entity")) if device else device_key,
                "entity_id": entity_id,
                "command": command_name,
                "action": action,
                "value": value,
            },
        )
        # The event above always fires (the hub did ask); only the service
        # call skips when fresh state already matches (§5.5). theater() is
        # None unless the webOS observation is fresh and the TV is on.
        reason = skip_reason(
            action,
            state.state if state else None,
            state is not None and state.state != STATE_UNAVAILABLE,
            attributes,
            self.webos.theater(entity_id) if platform == "webostv" else None,
        )
        if reason:
            _LOGGER.info("Skipping %s for %s: %s", value, entity_id, reason)
            return
        async def execute_service() -> None:
            is_input = action.startswith("webos_input:")
            try:
                await self.hass.services.async_call(domain, service, data, blocking=is_input)
            except Exception:
                _LOGGER.error(
                    "Hub command %s for %s failed as %s.%s", value, entity_id, domain, service,
                    exc_info=True,
                )
                return
            if is_input:
                self.webos.invalidate(entity_id)
                await self.async_refresh_webos()

        self.entry.async_create_background_task(self.hass, execute_service(), f"{DOMAIN} command")

    @callback
    def run_automation(self, entity_id: str, state: Any) -> None:
        """Apply one automation-set webhook call without blocking the HTTP reply."""
        if self._passive:
            _LOGGER.warning(
                "Ignoring automation-set for %s: this entry is passive because another "
                "Melodious entry already serves this hub",
                self.log_safe(entity_id))
            return
        if entity_id not in self._allowed_automation:
            _LOGGER.warning(
                "Ignoring automation-set for %s: not projected by Melodious",
                self.log_safe(entity_id))
            return
        call = automation_service_call(entity_id, state)
        if call is None:
            _LOGGER.warning(
                "Ignoring automation-set for %s: unsupported state %s",
                self.log_safe(entity_id), self.log_safe(repr(state)))
            return
        domain, service, data = call
        ha_state = self.hass.states.get(entity_id)
        name = ha_state.name if ha_state else entity_id
        _LOGGER.info("Remote set %s: %s.%s %s", entity_id, domain, service, data)
        self.hass.bus.async_fire(
            "melodious.command_received",
            {
                "hub": self.entry.data.get("host"),
                "device": name,
                "device_key": entity_id,
                "entity_id": entity_id,
                "command": "automation-set",
                "action": service,
                "value": state,
            },
        )

        async def execute_service() -> None:
            try:
                await self.hass.services.async_call(domain, service, data, blocking=False)
            except Exception:
                _LOGGER.error(
                    "Remote automation-set for %s failed as %s.%s", entity_id, domain, service,
                    exc_info=True,
                )

        self.entry.async_create_background_task(
            self.hass, execute_service(), f"{DOMAIN} automation command"
        )


async def async_setup_entry(hass: HomeAssistant, entry: MelodiousConfigEntry) -> bool:
    from homeassistant.helpers import device_registry as dr

    runtime = MelodiousRuntime(hass, entry)
    await runtime.async_load()
    coordinator = MelodiousCoordinator(hass, entry, runtime.client)
    runtime.coordinator = coordinator
    entry.runtime_data = runtime
    # Create the hub device before the platforms so mirrored devices can point
    # at it (by its registry id) regardless of platform setup order.
    info = hub_device_info(entry)
    hub_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=device_info_value(info, "identifiers"),
        manufacturer=device_info_value(info, "manufacturer"),
        model=device_info_value(info, "model"),
        name=device_info_value(info, "name"),
        configuration_url=device_info_value(info, "configuration_url"),
    )
    runtime.hub_device_id = hub_device.id
    await coordinator.async_refresh()

    async def handle_webhook(hass: HomeAssistant, webhook_id: str, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("command") == "automation-set":
            runtime.run_automation(str(body.get("device", "")), body.get("state"))
        elif isinstance(body, dict) and (body.get("device") or body.get("command")):
            runtime.run(str(body.get("device", "")), str(body.get("command", "")))
        elif isinstance(body, dict):
            _LOGGER.warning(
                "Hub webhook called with no device or command: keys %s", sorted(body))
        else:
            _LOGGER.warning(
                "Hub webhook called with no device or command: %s body",
                type(body).__name__)
        # Always 200: any other answer makes the hub's engine rescan the network.
        return web.Response(status=200)

    webhook.async_register(
        hass, DOMAIN, entry.title, entry.data[CONF_WEBHOOK_ID], handle_webhook,
        local_only=True, allowed_methods=["POST"],
    )
    entry.async_on_unload(lambda: webhook.async_unregister(hass, entry.data[CONF_WEBHOOK_ID]))
    entry.async_on_unload(runtime._cancel_timer)
    entry.async_on_unload(runtime._cancel_state_timer)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    tracked = set(entry.options.get(CONF_ENTITIES, []))
    tracked.update(runtime.automation_entity_ids())
    for group in runtime.groups():
        tracked.update(member.entity_id for member in group.entities)
    entry.async_on_unload(
        async_track_state_change_event(hass, sorted(tracked), runtime.async_state_changed)
    )
    entry.async_on_unload(
        async_track_time_interval(
            hass, runtime._heartbeat_fired, timedelta(seconds=STATE_HEARTBEAT_SECONDS)
        )
    )
    entry.async_on_unload(async_track_time_interval(
        hass, runtime._webos_poll_fired, timedelta(seconds=POLL_SECONDS),
    ))

    # Duplicate guard before anything can push: a passive entry still gets
    # its entities (they read state and send one-shot commands), but sends
    # no device sets or state and never updates the hub's stored webhook.
    await runtime._async_refresh_duplicate_state()
    entry.async_on_unload(runtime._clear_duplicate_issue)

    async def push_when_started(_hass: HomeAssistant) -> None:
        # Once per start: the hub may have been reset since the last push.
        await runtime.async_refresh_webos()
        await runtime.async_push(force=True)
        runtime.schedule_state_push(immediate=True)

    entry.async_on_unload(async_at_started(hass, push_when_started))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: MelodiousConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _migrate_registries(
    hass: HomeAssistant,
    entry: ConfigEntry,
    old_host: str,
    new_host: str,
    old_key: str,
    new_key: str,
) -> None:
    """Keep device and entity registry identities aligned after host/unique_id normalisation."""
    if (old_host == new_host and old_key == new_key) or not isinstance(
        getattr(hass, "data", None), dict
    ):
        return
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    try:
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
    except (KeyError, AttributeError):
        return

    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        updated_ids: set[tuple[str, str]] = set()
        changed = False
        for domain, identifier in device.identifiers:
            if domain != DOMAIN:
                updated_ids.add((domain, identifier))
                continue
            if old_key != new_key and identifier == old_key:
                updated_ids.add((domain, new_key))
                changed = True
            elif old_host and old_host != new_host and identifier.startswith(f"{old_host}:"):
                updated_ids.add((domain, f"{new_host}{identifier[len(old_host):]}"))
                changed = True
            else:
                updated_ids.add((domain, identifier))
        if changed:
            dev_reg.async_update_device(device.id, new_identifiers=updated_ids)

    if old_key != new_key:
        prefix = f"{old_key}_"
        for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            if ent.unique_id.startswith(prefix):
                new_ent_uid = f"{new_key}_{ent.unique_id[len(prefix):]}"
                if ent_reg.async_get_entity_id(ent.domain, ent.platform, new_ent_uid) is None:
                    ent_reg.async_update_entity(ent.entity_id, new_unique_id=new_ent_uid)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 entries with a raw or URL-form hub address to normalised host/port."""
    if entry.version > 2:
        return False
    if entry.version < 2:
        old_host = entry.data.get(CONF_HOST)
        old_key = entry.unique_id or entry.entry_id
        try:
            new_data, new_unique_id, new_title = migrate_hub_entry_data(
                entry.data,
                title=entry.title,
                default_port=DEFAULT_PORT,
            )
        except ValueError as err:
            # A host the validator rejects may still work today, so never fail
            # the migration (that leaves the entry in "migration error" until
            # it is removed and re-added). Keep everything as it is and only
            # mark it migrated; the registries are left alone.
            _LOGGER.warning(
                "Melodious hub address %r is not in the form the integration now "
                "expects (%s); leaving it exactly as it is",
                # Never log credentials from a stored "user:pass@host" address.
                str(old_host).rpartition("@")[2],
                err,
            )
            hass.config_entries.async_update_entry(entry, version=2)
            return True
        update_kwargs: dict[str, Any] = {
            "data": new_data,
            "unique_id": new_unique_id,
            "version": 2,
        }
        if new_title is not None and new_title != entry.title:
            update_kwargs["title"] = new_title
        hass.config_entries.async_update_entry(entry, **update_kwargs)
        _migrate_registries(
            hass,
            entry,
            str(old_host) if old_host is not None else "",
            new_data[CONF_HOST],
            old_key,
            new_unique_id,
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MelodiousConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget this entry, but leave the hub's devices alone.

    Removing the integration is often the first step of re-adding it; wiping
    the hub here would strand every activity and button that uses a device.
    Unticking a device in Configure is how one comes off the hub.
    """
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
    runtime = getattr(entry, "runtime_data", None)
    clear_issue = getattr(runtime, "_clear_duplicate_issue", None)
    if callable(clear_issue):
        clear_issue()
    # A survivor that was passive only because of this entry takes over
    # without a restart (the heartbeat would catch it too, but not at once).
    for survivor in _domain_entries(hass):
        if survivor.entry_id == entry.entry_id:
            continue
        survivor_runtime = getattr(survivor, "runtime_data", None)
        if not getattr(survivor_runtime, "_passive", False):
            continue
        create_task = getattr(survivor, "async_create_background_task", None)
        promote = getattr(survivor_runtime, "_async_promote_after_removal", None)
        if callable(create_task) and callable(promote):
            create_task(hass, promote(), f"{DOMAIN} duplicate check")
