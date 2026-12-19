"""Set up Melodious: the hub, and the entities it gets as devices."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.network import NoURLAvailableError, get_url

from . import hub_client
from .address import hub_host_port, hubs_match, normalize_hub_address, normalize_hub_id
from .catalogue import Catalogue
from .const import (
    CONF_AUTOMATION_ENTITIES,
    CONF_DEVICES,
    CONF_ENTITIES,
    CONF_HA_URL,
    CONF_MIRROR_DEVICES,
    CONF_THEATER_LINKS,
    CONF_WEBHOOK_ID,
    DEFAULT_PORT,
    DOMAIN,
)
from .devices import AUTOMATION_DOMAINS, SUPPORTED_DOMAINS
from .hub import HubError, HubRefused, fetch_hub_id
from .mirror import mirror_picker_options

_LOGGER = logging.getLogger(__name__)


class _EmptyableSelectSelector(selector.SelectSelector):
    """A single select that may be left empty.

    Home Assistant validates a submitted form against its schema before
    the step runs, and the stock select selector rejects anything outside
    its options, including the empty value an optional field needs. An
    empty submission (cleared, or None) validates to None here; any other
    value must still be one of the options.
    """

    def __call__(self, data: Any) -> Any:
        if data is None or data == "":
            return None
        return super().__call__(data)


class MelodiousConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        data: dict[str, Any] | None = None
        entered_client = None
        if user_input is not None:
            data = {**user_input}
            data[CONF_HA_URL] = str(user_input.get(CONF_HA_URL) or "").strip().rstrip("/")
            try:
                host, parsed_port = normalize_hub_address(user_input.get(CONF_HOST))
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            else:
                data[CONF_HOST] = host
                if parsed_port is not None:
                    data[CONF_PORT] = parsed_port
                elif data.get(CONF_PORT) is None:
                    data[CONF_PORT] = DEFAULT_PORT
                await self.async_set_unique_id(data[CONF_HOST])
                self._abort_if_unique_id_configured()
                # The same hub under a different address (hostname vs IP)
                # has a different unique_id but the same Hub ID: refuse it
                # too, or the two entries would fight over the one hub.
                # A client that cannot even be built is left for the dry
                # run below to report in the form.
                try:
                    entered_client = hub_client(self.hass, data)
                except Exception:
                    entered_client = None
                if entered_client is not None and await self._async_hub_already_configured(
                        data, await fetch_hub_id(entered_client)):
                    return self.async_abort(reason="already_configured")
            # The hub can't verify Let's Encrypt certificates.
            if not data[CONF_HA_URL].startswith("http://"):
                errors[CONF_HA_URL] = "http_only"
            if not errors:
                try:
                    # A dry run: proves the hub has the device writer, saves nothing.
                    client = entered_client or hub_client(self.hass, data)
                    await client.commit({"devices": []}, dry_run=True)
                except HubRefused:
                    pass  # It answered; an activity just uses a device already there.
                except HubError as err:
                    errors["base"] = "cannot_connect"
                    placeholders["error"] = str(err)
                except Exception as err:
                    # First contact with a hub must never surface as Home
                    # Assistant's "Unknown error occurred" (#23): whatever
                    # went wrong, name it in the form so it can be reported.
                    _LOGGER.exception("Unexpected error talking to the hub")
                    errors["base"] = "cannot_connect"
                    placeholders["error"] = str(err) or err.__class__.__name__
            if not errors:
                return self.async_create_entry(
                    title=f"Melodious hub {data[CONF_HOST]}",
                    data={**data, CONF_WEBHOOK_ID: webhook.async_generate_id()},
                    options={CONF_ENTITIES: []},
                )

        try:
            guess = get_url(self.hass, allow_external=False, allow_ip=True, require_ssl=False)
        except NoURLAvailableError:
            guess = ""
        if data is not None and CONF_HOST not in errors:
            defaults = data
        else:
            defaults = user_input or {CONF_HA_URL: guess if guess.startswith("http://") else ""}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): int,
                vol.Optional(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): str,
                vol.Optional(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Required(CONF_HA_URL, default=defaults.get(CONF_HA_URL, "")): str,
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors, description_placeholders=placeholders
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the hub address and the Home Assistant URL (ha#49, #604).

        The entry, its devices and its settings are kept: only host, port
        and ha_url in the entry data change, and the entry is reloaded.
        The reload's startup push sends the device set built from the new
        ha_url, so the hub gets the new webhook address. The unique_id
        deliberately stays as it is, because device and entity registry
        identities are anchored to it.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        data: dict[str, Any] | None = None
        if user_input is not None:
            data = {**entry.data}
            data[CONF_HA_URL] = str(user_input.get(CONF_HA_URL) or "").strip().rstrip("/")
            try:
                host, parsed_port = normalize_hub_address(user_input.get(CONF_HOST))
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            else:
                data[CONF_HOST] = host
                if parsed_port is not None:
                    data[CONF_PORT] = parsed_port
                elif user_input.get(CONF_PORT) is not None:
                    data[CONF_PORT] = user_input[CONF_PORT]
            # The hub can't verify Let's Encrypt certificates (as at setup).
            if not data[CONF_HA_URL].startswith("http://"):
                errors[CONF_HA_URL] = "http_only"
            if not errors:
                # Same first contact as setup: a dry run proves the new
                # address answers, and saves nothing on the hub.
                try:
                    client = hub_client(self.hass, data)
                    await client.commit({"devices": []}, dry_run=True)
                except HubRefused:
                    pass  # It answered; an activity just uses a device already there.
                except HubError as err:
                    errors["base"] = "cannot_connect"
                    placeholders["error"] = str(err)
                except Exception as err:
                    _LOGGER.exception("Unexpected error talking to the hub")
                    errors["base"] = "cannot_connect"
                    placeholders["error"] = str(err) or err.__class__.__name__
            if not errors:
                new_hub_id = await fetch_hub_id(client)
                current_hub_id = normalize_hub_id(
                    getattr(getattr(entry, "runtime_data", None), "hub_id", None))
                if current_hub_id is None:
                    try:
                        old_client = hub_client(self.hass, entry.data)
                    except Exception:
                        old_client = None
                    current_hub_id = await fetch_hub_id(old_client)
                if (new_hub_id is not None and current_hub_id is not None
                        and new_hub_id != current_hub_id):
                    # The new address answers, but as another hub: pointing
                    # this entry at it would hand its devices to the wrong hub.
                    errors["base"] = "different_hub"
                elif await self._async_hub_already_configured(
                        data, new_hub_id,
                        exclude_entry_id=getattr(entry, "entry_id", None)):
                    return self.async_abort(reason="already_configured")
            if not errors:
                updates: dict[str, Any] = {
                    "data_updates": {
                        CONF_HOST: data[CONF_HOST],
                        CONF_PORT: data[CONF_PORT],
                        CONF_HA_URL: data[CONF_HA_URL],
                    },
                }
                if entry.title == f"Melodious hub {entry.data.get(CONF_HOST)}":
                    updates["title"] = f"Melodious hub {data[CONF_HOST]}"
                return self.async_update_reload_and_abort(entry, **updates)

        defaults = {**entry.data, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): int,
                vol.Required(CONF_HA_URL, default=defaults.get(CONF_HA_URL, "")): str,
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors,
            description_placeholders=placeholders
        )

    async def _async_hub_already_configured(
        self, data: dict[str, Any], entered_hub_id: str | None,
        exclude_entry_id: str | None = None
    ) -> bool:
        """Whether an existing entry already serves the hub being added.

        Matched by Hub ID when both hubs report one (the entered address
        may be a hostname for a hub set up by IP), else by normalised
        host:port. An existing hub that cannot be asked simply has no ID
        to compare.
        """
        async_entries = getattr(
            getattr(self.hass, "config_entries", None), "async_entries", None)
        if not callable(async_entries):
            return False
        try:
            entries = [entry for entry in async_entries(DOMAIN)
                       if getattr(entry, "disabled_by", None) is None]
        except Exception:
            return False
        entered = (
            entered_hub_id,
            hub_host_port(data.get(CONF_HOST), data.get(CONF_PORT), DEFAULT_PORT),
        )
        for other in entries:
            if exclude_entry_id is not None \
                    and getattr(other, "entry_id", None) == exclude_entry_id:
                continue
            other_id = normalize_hub_id(
                getattr(getattr(other, "runtime_data", None), "hub_id", None))
            # With no Hub ID from the entered hub the fallback decides
            # anyway, so asking the existing hub cannot change the answer.
            if other_id is None and entered_hub_id is not None:
                try:
                    other_client = hub_client(self.hass, other.data)
                except Exception:
                    other_client = None
                other_id = await fetch_hub_id(other_client)
            other_data = getattr(other, "data", {}) or {}
            other_key = hub_host_port(
                other_data.get(CONF_HOST), other_data.get(CONF_PORT), DEFAULT_PORT)
            if hubs_match(entered, (other_id, other_key)):
                return True
        return False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MelodiousOptionsFlow()


class MelodiousOptionsFlow(OptionsFlow):
    """Pick the entities the hub gets as devices."""

    def _own_entities(self) -> list[str]:
        """Every entity this config entry created, mirrored or on the hub."""
        hass = getattr(self, "hass", None)
        entry_id = getattr(self.config_entry, "entry_id", None)
        if hass is None or entry_id is None:
            return []
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.entity_registry import async_entries_for_config_entry

        return [
            entry.entity_id
            for entry in async_entries_for_config_entry(
                er.async_get(hass), entry_id
            )
        ]

    @staticmethod
    def _device_ids(devices: list[Any] | None) -> list[str]:
        """Device IDs from either the picker's strings or the stored groups."""
        return [
            str(item.get("device_id") if isinstance(item, dict) else item)
            for item in devices or []
        ]

    def _loop_labels(
        self, devices: list[Any] | None, entities: list[str] | None
    ) -> list[str]:
        """Picks that would push this integration's own entities back to the hub.

        A whole device is rejected when every entity on it belongs to this
        config entry: that is a mirror-only device (or the hub itself). A
        stored group is also rejected when any selected entity is ours. A real
        Home Assistant device that also has a mirrored counterpart keeps its
        own integration's entities and is allowed.
        """
        own = set(self._own_entities())
        if not own:
            return []
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.entity_registry import async_entries_for_device

        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        labels: list[str] = []
        for item in devices or []:
            if isinstance(item, dict):
                device_id = str(item.get("device_id", ""))
                # A stored group with no entities means every entity on it.
                selected = [str(entity) for entity in item.get("entities") or []]
            else:
                # The init picker only knows the device; the review step
                # narrows the entities and is validated when it saves.
                device_id = str(item)
                selected = None
            entries = async_entries_for_device(
                ent_reg, device_id, include_disabled_entities=True
            )
            registry_ids = [entry.entity_id for entry in entries]
            mirror_only = bool(registry_ids) and all(
                entity_id in own for entity_id in registry_ids
            )
            bad = mirror_only or (
                selected is not None
                and any(entity_id in own for entity_id in selected or registry_ids)
            )
            if bad:
                device = dev_reg.async_get(device_id)
                name = (device.name_by_user or device.name) if device else None
                labels.append(name or device_id)
        labels.extend(str(entity) for entity in entities or [] if str(entity) in own)
        return list(dict.fromkeys(labels))

    def _init_schema(self, defaults: dict[str, Any] | None = None) -> vol.Schema:
        defaults = defaults or {}
        saved_devices = [
            d.get("device_id") for d in self.config_entry.options.get(CONF_DEVICES, [])
        ]
        return vol.Schema(
            {
                vol.Optional(
                    CONF_DEVICES,
                    default=defaults.get(CONF_DEVICES, saved_devices),
                ): selector.DeviceSelector(
                    selector.DeviceSelectorConfig(multiple=True)
                ),
                vol.Optional(
                    "edit_mirror_devices",
                    default=defaults.get("edit_mirror_devices", False),
                ): bool,
                vol.Optional(
                    "edit_theater_links",
                    default=defaults.get("edit_theater_links", False),
                ): bool,
                vol.Optional(
                    CONF_ENTITIES,
                    default=defaults.get(
                        CONF_ENTITIES,
                        self.config_entry.options.get(CONF_ENTITIES, []),
                    ),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain=list(SUPPORTED_DOMAINS),
                        multiple=True,
                        # Mirrored buttons, switches, selects, sensors and the
                        # hub's own remote/activity entities must never be
                        # pushed back to the hub as devices.
                        exclude_entities=self._own_entities(),
                    )
                ),
                vol.Optional(
                    CONF_AUTOMATION_ENTITIES,
                    default=defaults.get(
                        CONF_AUTOMATION_ENTITIES,
                        self.config_entry.options.get(CONF_AUTOMATION_ENTITIES, []),
                    ),
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain=list(AUTOMATION_DOMAINS),
                        multiple=True,
                        exclude_entities=self._own_entities(),
                    )
                ),
            }
        )

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            picked_devices = user_input.get(CONF_DEVICES) or []
            picked_entities = user_input.get(CONF_ENTITIES) or []
            picked_automation = user_input.get(CONF_AUTOMATION_ENTITIES) or []
            bad = self._loop_labels(picked_devices, list(picked_entities) + list(picked_automation))
            if bad:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._init_schema(user_input),
                    errors={"base": "mirror_loop"},
                    description_placeholders={"devices": ", ".join(bad)},
                )
            # Remember the device pick; the review step expands it.
            self._picked_devices = picked_devices
            self._picked_entities = picked_entities
            self._picked_automation = picked_automation
            self._edit_theater_links = user_input.get("edit_theater_links", False)
            self._edit_mirror_devices = user_input.get("edit_mirror_devices", False)
            self._mirror_done = False
            self._theater_done = False
            if self._picked_devices:
                return await self.async_step_review()
            return await self._finish({
                CONF_ENTITIES: self._picked_entities,
                CONF_AUTOMATION_ENTITIES: self._picked_automation,
                CONF_DEVICES: [],
            })
        return self.async_show_form(step_id="init", data_schema=self._init_schema())

    async def async_step_review(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Per device: which entities to merge and which commands to skip."""
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.entity_registry import async_entries_for_device

        from .devices import DeviceGroup, Entity, merge_device

        dev_reg = dr.async_get(self.hass)
        ent_reg = er.async_get(self.hass)
        picked = getattr(self, "_picked_devices", None)
        if picked is None:
            picked = [d.get("device_id") for d in self.config_entry.options.get(CONF_DEVICES, [])]
        entities_pick = getattr(self, "_picked_entities",
                                self.config_entry.options.get(CONF_ENTITIES, []))
        saved = {d["device_id"]: d for d in self.config_entry.options.get(CONF_DEVICES, [])}

        def _group(device_id: str, entity_ids: list[str] | None = None) -> DeviceGroup:
            device = dev_reg.async_get(device_id)
            members = []
            for reg_entry in async_entries_for_device(ent_reg, device_id):
                if entity_ids is not None and reg_entry.entity_id not in entity_ids:
                    continue
                state = self.hass.states.get(reg_entry.entity_id)
                _runtime = getattr(self.config_entry, "runtime_data", None)
                own = getattr(reg_entry, "name", None) or getattr(reg_entry, "original_name", None)
                members.append((_runtime._with_webos if _runtime else (lambda e: e))(Entity(
                    reg_entry.entity_id,
                    state.name if state else reg_entry.entity_id,
                    available=False if state is None else True,
                    supported_features=int((state.attributes.get("supported_features") or 0))
                    if state else 0,
                    attributes=dict(state.attributes) if state else {},
                    device_id=device_id,
                    platform=reg_entry.platform,
                    state=state.state if state else "unavailable",
                    command_name=str(own).strip() if own else None,
                )))
            return DeviceGroup(
                device_id,
                (device.name_by_user or device.name) if device else device_id,
                device.manufacturer if device else None,
                device.model if device else None,
                members,
            )

        bad: list[str] = []
        if user_input is not None:
            devices = []
            for device_id in picked:
                group = _group(device_id)
                reg_ids = [e.entity_id for e in group.entities]
                entities = user_input.get(f"entities_{device_id}") or reg_ids
                preview = merge_device(group, key=entities[0] if entities else device_id)
                valid = {c["name"] for c in (preview["commands"] if preview else [])}
                stored = saved.get(device_id, {})
                power = user_input.get(f"power_{device_id}")
                if power and power not in entities:
                    power = None
                devices.append({
                    "device_id": device_id,
                    # The hub key is chosen at push time (existing v1 device
                    # first); a stored key survives re-configuration.
                    "key": stored.get("key"),
                    "entities": [e for e in entities if e in reg_ids] or reg_ids,
                    "disabled_commands": [c for c in
                                          (user_input.get(f"disabled_{device_id}") or [])
                                          if c in valid],
                    "power_entity": power or None,
                })
            bad = self._loop_labels(
                [device["device_id"] for device in devices], entities_pick
            )
            if not bad:
                picked_automation = getattr(
                    self, "_picked_automation",
                    self.config_entry.options.get(CONF_AUTOMATION_ENTITIES, []),
                )
                # The review's picks ride along until the mirror/theater steps save them.
                self._pending_options = {**self.config_entry.options,
                                         CONF_DEVICES: devices, CONF_ENTITIES: entities_pick,
                                         CONF_AUTOMATION_ENTITIES: picked_automation}
                self._edit_mirror_devices = user_input.get("edit_mirror_devices", False)
                self._edit_theater_links = user_input.get("edit_theater_links", False)
                self._mirror_done = False
                self._theater_done = False
                return await self._finish({
                    CONF_DEVICES: devices,
                    CONF_ENTITIES: entities_pick,
                    CONF_AUTOMATION_ENTITIES: picked_automation,
                })

        schema_dict: dict[Any, Any] = {}
        warnings: list[str] = []
        for device_id in picked:
            group = _group(device_id)
            prev = saved.get(device_id, {})
            if user_input is not None:
                prev = {
                    "entities": user_input.get(f"entities_{device_id}"),
                    "disabled_commands": user_input.get(f"disabled_{device_id}"),
                    "power_entity": user_input.get(f"power_{device_id}"),
                }
            reg_ids = [e.entity_id for e in group.entities]
            schema_dict[vol.Optional(
                f"entities_{device_id}",
                default=[e for e in (prev.get("entities") or []) if e in reg_ids]
                        or reg_ids,
            )] = selector.SelectSelector(selector.SelectSelectorConfig(
                options=reg_ids, multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN))
            # Power can be left empty (the automatic choice), and a stored
            # entity that is no longer on the device must not be offered
            # back as the default: the selector rejects any value outside
            # its options, which would stop the form from opening at all.
            stored_power = prev.get("power_entity")
            schema_dict[vol.Optional(
                f"power_{device_id}",
                default=stored_power if stored_power in reg_ids else None,
            )] = _EmptyableSelectSelector(selector.SelectSelectorConfig(
                options=reg_ids, multiple=False,
                mode=selector.SelectSelectorMode.DROPDOWN))
            preview = merge_device(group, key=reg_ids[0] if reg_ids else device_id,
                                   warnings=warnings)
            command_names = [c["name"] for c in (preview["commands"] if preview else [])]
            schema_dict[vol.Optional(
                f"disabled_{device_id}",
                default=[c for c in (prev.get("disabled_commands") or [])
                         if c in command_names],
            )] = selector.SelectSelector(selector.SelectSelectorConfig(
                options=command_names, multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN))
        schema_dict[vol.Optional(
            "edit_mirror_devices",
            default=(user_input or {}).get("edit_mirror_devices", False),
        )] = bool
        schema_dict[vol.Optional(
            "edit_theater_links",
            default=(user_input or {}).get("edit_theater_links", False),
        )] = bool
        warning_text = "\n".join(warnings)
        return self.async_show_form(
            step_id="review", data_schema=vol.Schema(schema_dict),
            errors={"base": "mirror_loop"} if bad else None,
            description_placeholders={
                "warnings": f"\n\n{warning_text}" if warning_text else "",
                "devices": ", ".join(bad),
            },
        )

    async def _finish(self, options: dict) -> ConfigFlowResult:
        # Unrelated device configuration must never silently delete links or
        # mirrored devices; only the steps the user opened replace them.
        self._pending_options = {
            **getattr(self.config_entry, "options", {}),
            **getattr(self, "_pending_options", {}),
            **options,
        }
        # The pickers hide these, but a direct options write or a future UI
        # change must not be able to push this integration's own entities back
        # to the hub and create a command loop.
        bad = self._loop_labels(
            self._pending_options.get(CONF_DEVICES),
            list(self._pending_options.get(CONF_ENTITIES) or [])
            + list(self._pending_options.get(CONF_AUTOMATION_ENTITIES) or []),
        )
        if bad:
            return self.async_show_form(
                step_id="init",
                data_schema=self._init_schema({
                    **self._pending_options,
                    CONF_DEVICES: self._device_ids(
                        self._pending_options.get(CONF_DEVICES)
                    ),
                }),
                errors={"base": "mirror_loop"},
                description_placeholders={"devices": ", ".join(bad)},
            )
        if getattr(self, "_edit_mirror_devices", False) \
                and not getattr(self, "_mirror_done", False):
            return await self.async_step_mirror()
        if getattr(self, "_edit_theater_links", False) \
                and not getattr(self, "_theater_done", False):
            return await self.async_step_theater()
        return self.async_create_entry(data=self._pending_options)

    async def async_step_mirror(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick hub-only devices to mirror into Home Assistant."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None:
            return self.async_show_form(
                step_id="mirror", data_schema=vol.Schema({}),
                errors={"base": "cannot_connect"},
            )
        if user_input is not None:
            picked = [str(item) for item in user_input.get(CONF_MIRROR_DEVICES, [])]
            self._picked_mirror_ids = [
                item for item in picked if item in getattr(self, "_mirror_device_ids", set())
            ]
            if self._picked_mirror_ids:
                return await self.async_step_mirror_review()
            self._pending_options = {
                **getattr(self, "_pending_options", self.config_entry.options),
                CONF_MIRROR_DEVICES: [],
            }
            self._mirror_done = True
            return await self._finish({})
        try:
            config = await runtime.client.activity_config()
        except HubError:
            return self.async_show_form(
                step_id="mirror", data_schema=vol.Schema({}),
                errors={"base": "cannot_connect"},
            )
        catalogue = Catalogue.from_config(config)
        self._mirror_catalogue = catalogue
        integration_options = getattr(self, "_pending_options", self.config_entry.options)
        options = mirror_picker_options(catalogue, integration_options)
        self._mirror_device_ids = {option["value"] for option in options}
        if not options:
            # Nothing on this hub can be mirrored; keep the rest of the flow.
            self._pending_options = {
                **getattr(self, "_pending_options", self.config_entry.options),
                CONF_MIRROR_DEVICES: [],
            }
            self._mirror_done = True
            return await self._finish({})
        saved = {
            str(item.get("device_id"))
            for item in self.config_entry.options.get(CONF_MIRROR_DEVICES, [])
        }
        defaults = [option["value"] for option in options if option["value"] in saved]
        schema = vol.Schema({
            vol.Optional(CONF_MIRROR_DEVICES, default=defaults): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        })
        return self.async_show_form(step_id="mirror", data_schema=schema)

    async def async_step_mirror_review(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Per mirrored device: which commands to leave off Home Assistant."""
        catalogue: Catalogue | None = getattr(self, "_mirror_catalogue", None)
        if catalogue is None:
            return await self.async_step_mirror()
        picked = [
            device_id for device_id in getattr(self, "_picked_mirror_ids", [])
            if catalogue.device_by_id(device_id) is not None
        ]
        saved = {
            str(item.get("device_id")): item
            for item in self.config_entry.options.get(CONF_MIRROR_DEVICES, [])
        }
        if user_input is not None:
            devices = []
            for device_id in picked:
                device = catalogue.device_by_id(device_id)
                if device is None:
                    continue
                disabled = [
                    command for command in user_input.get(f"disabled_{device_id}") or []
                    if command in device.commands
                ]
                devices.append({
                    "device_id": device.id,
                    "name": device.name,
                    "manufacturer": device.manufacturer,
                    "model": device.model,
                    "disabled_commands": disabled,
                })
            self._pending_options = {
                **getattr(self, "_pending_options", self.config_entry.options),
                CONF_MIRROR_DEVICES: devices,
            }
            self._mirror_done = True
            return await self._finish({})
        schema: dict[Any, Any] = {}
        for device_id in picked:
            device = catalogue.device_by_id(device_id)
            if device is None:
                continue
            previous = saved.get(device_id, {})
            schema[vol.Optional(
                f"disabled_{device_id}",
                default=[
                    command for command in previous.get("disabled_commands") or []
                    if command in device.commands
                ],
            )] = selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(device.commands),
                multiple=True,
                mode=selector.SelectSelectorMode.LIST,
            ))
        return self.async_show_form(
            step_id="mirror_review", data_schema=vol.Schema(schema),
            description_placeholders={
                "devices": ", ".join(
                    catalogue.device_by_id(device_id).name
                    for device_id in picked
                    if catalogue.device_by_id(device_id) is not None
                ),
            },
        )

    async def async_step_theater(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Explicit display-only HDMI-port to hub-device links; no control writes."""
        import re
        from homeassistant.helpers import entity_registry as er

        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None:
            return self.async_show_form(step_id="theater", data_schema=vol.Schema({}), errors={"base": "cannot_connect"})
        errors = {}
        if user_input is not None and hasattr(self, "_link_fields"):
            links = []
            for field, (entity_id, port_id) in self._link_fields.items():
                for device_id in user_input.get(field) or []:
                    if device_id not in self._link_device_ids:
                        errors["base"] = "unknown_device"
                        continue
                    links.append({"entity_id": entity_id, "port_id": port_id,
                                  "hub_device_id": device_id})
            if not errors:
                self._theater_done = True
                return await self._finish({CONF_THEATER_LINKS: links})
        try:
            config = await runtime.client.activity_config()
        except HubError:
            return self.async_show_form(step_id="theater", data_schema=vol.Schema({}),
                                        errors={"base": "cannot_connect"})
        entries = (config.get("deviceList") or {}).get("DevicesWithFeatures") or []
        devices = [{"value": str(item["Device"]["Id-"]), "label": str(item["Device"]["Name"])}
                   for item in entries if item.get("Device", {}).get("Id-") is not None]
        self._link_device_ids = {d["value"] for d in devices}
        self._link_fields = {}
        schema = {}
        selected = self._pending_options
        wanted = set(selected.get(CONF_ENTITIES) or [])
        for group in selected.get(CONF_DEVICES) or []:
            wanted.update(group.get("entities") or [])
        saved = selected.get(CONF_THEATER_LINKS) or []
        registry = er.async_get(self.hass)
        lg_entities = [eid for eid in wanted if (reg := registry.async_get(eid))
                       and reg.platform == "webostv" and eid.startswith("media_player.")]
        await runtime.webos.refresh(lg_entities)
        # The last hub spec supplies stable ports when the TV is off. Live
        # observations supply friendly labels, never a guessed new port list.
        for entity_id in sorted(lg_entities):
            spec = next((spec for spec in (runtime.sent or {}).get("devices", [])
                         if entity_id == spec.get("entity") or any(
                             e.get("entity") == entity_id for e in spec.get("entities") or [])), {})
            ports = {p["id"]: p["label"] for p in runtime.webos.ports.get(entity_id, [])}
            for command in spec.get("commands") or []:
                match = re.fullmatch(r"Input HDMI ([1-9]\d?)", command.get("name", ""))
                if match:
                    ports.setdefault(f"HDMI_{match[1]}", f"HDMI {match[1]}")
            for port_id, label in sorted(ports.items()):
                field = f"{entity_id} · {port_id.replace('_', ' ')} · {label}"
                self._link_fields[field] = (entity_id, port_id)
                defaults = [str(link["hub_device_id"]) for link in saved
                            if link.get("entity_id") == entity_id and link.get("port_id") == port_id
                            and str(link.get("hub_device_id")) in self._link_device_ids]
                schema[vol.Optional(field, default=defaults)] = selector.SelectSelector(
                    selector.SelectSelectorConfig(options=devices, multiple=True))
        return self.async_show_form(step_id="theater", data_schema=vol.Schema(schema), errors=errors)
