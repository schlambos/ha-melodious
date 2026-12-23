"""The hub's devices, commands and activities, for the hub's remote entity.

Pure rules, no Home Assistant imports, so tests load this file directly.
Names are matched the way the built-in Harmony integration matches them:
exact name, then numeric ID. A case-insensitive name match is a last resort.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

POWER_OFF = "PowerOff"
HA_TRANSPORT = 64
POWER_DISCRETE = 1
POWER_TOGGLE = 2


@dataclass(frozen=True)
class HubDevice:
    id: str
    name: str
    commands: tuple[str, ...]
    is_ha: bool
    manufacturer: str | None = None
    model: str | None = None
    transport: int | None = None
    ha_tag: str | None = None
    # The {d} token an HA-backed device carries (its integration key).
    key: str | None = None
    # DeviceFeatures.PowerFeature: 1 discrete, 2 toggle, None no power.
    power_type: int | None = None
    power_on_command: str | None = None
    power_off_command: str | None = None
    # DeviceFeatures.InputFeature names, or None when the device has none.
    inputs: tuple[str, ...] | None = None
    # (input name, command) pairs for inputs the hub selects with one press.
    input_commands: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class HubActivity:
    id: str
    name: str
    # Roles[].DeviceId- values, in the activity's order.
    device_ids: tuple[str, ...] = ()
    # (Roles[].__type, Roles[].DeviceId-) pairs.
    roles: tuple[tuple[str, str], ...] = ()

    def role_for(self, device_id: str) -> str | None:
        """The role this device plays in the activity, or None."""
        text = str(device_id)
        return next((role for role, member in self.roles if member == text), None)


@dataclass(frozen=True)
class Catalogue:
    devices: tuple[HubDevice, ...]
    activities: tuple[HubActivity, ...]

    @classmethod
    def from_config(cls, config: dict) -> "Catalogue":
        """From GET /api/activity-config. Commands sit beside Device, not in it."""
        devices = []
        for entry in (config.get("deviceList") or {}).get("DevicesWithFeatures") or []:
            device = entry.get("Device") or {}
            if device.get("Id-") is None or not device.get("Name"):
                continue
            commands = entry.get("Commands") or []
            if not isinstance(commands, list):
                commands = []
            transport = device.get("Transport")
            if type(transport) is not int:
                transport = None
            ha_tag = str(device.get("haTag") or "") or None
            auto = device.get("AutoDetectedDevice")
            auto_id = str(auto.get("Id") or "") if isinstance(auto, dict) else ""
            tokens = device.get("Tokens")
            tokens = tokens.get("Parameters") if isinstance(tokens, dict) else []
            key = next(
                (str(token.get("Value")) for token in tokens
                 if isinstance(token, dict) and token.get("Key") == "{d}"
                 and token.get("Value")),
                None,
            )
            features = entry.get("DeviceFeatures") or []
            if not isinstance(features, list):
                features = []
            power_type, power_on, power_off = _power_fields(features)
            devices.append(HubDevice(
                id=str(device["Id-"]),
                name=str(device["Name"]),
                commands=tuple(str(c["Name"]) for c in commands if c.get("Name")),
                # The hub marks devices the integration pushed with a
                # melodious-ha-* AutoDetectedDevice id and TransportType 64.
                # Either marker (or a haTag) means "never mirror this back".
                is_ha=bool(ha_tag) or transport == HA_TRANSPORT
                or auto_id.startswith("melodious-ha-")
                or any(
                    isinstance(c, dict) and c.get("TransportType") == HA_TRANSPORT
                    for c in commands
                ),
                manufacturer=str(device.get("Manufacturer") or "") or None,
                model=str(device.get("Model") or "") or None,
                transport=transport,
                ha_tag=ha_tag,
                key=key,
                power_type=power_type,
                power_on_command=power_on,
                power_off_command=power_off,
                inputs=_input_names(features),
                input_commands=_input_commands(features),
            ))
        activities = []
        for activity in (config.get("activityList") or {}).get("Activities") or []:
            if activity.get("Id-") is None or not activity.get("Name"):
                continue
            if str(activity["Id-"]) == "-1":
                continue
            roles = []
            for role in activity.get("Roles") or []:
                if not isinstance(role, dict) or role.get("DeviceId-") is None:
                    continue
                roles.append((
                    str(role.get("__type") or ""),
                    str(role["DeviceId-"]),
                ))
            # One membership entry per device, keeping the activity's order.
            device_ids = tuple(dict.fromkeys(member for _, member in roles))
            activities.append(HubActivity(
                id=str(activity["Id-"]),
                name=str(activity["Name"]),
                device_ids=device_ids,
                roles=tuple(roles),
            ))
        return cls(tuple(devices), tuple(activities))

    def device(self, name_or_id: str) -> HubDevice | None:
        return _resolve(self.devices, name_or_id)

    def device_by_id(self, device_id: str) -> HubDevice | None:
        text = str(device_id)
        return next((d for d in self.devices if d.id == text), None)

    def mirror_devices(self) -> tuple[HubDevice, ...]:
        """Hub-only devices that may be mirrored into Home Assistant."""
        return tuple(d for d in self.devices if not d.is_ha)

    def activity(self, name_or_id: str) -> HubActivity | None:
        return _resolve(self.activities, name_or_id)

    def activity_name(self, activity_id: str | None) -> str:
        """The running activity's name; PowerOff for none, like the built-in Harmony."""
        if activity_id in (None, "", "-1"):
            return POWER_OFF
        found = next((a for a in self.activities if a.id == activity_id), None)
        return found.name if found else activity_id


def _first_ir_command(actions) -> str | None:
    """The first IRPressAction's command name, or None."""
    for action in actions or []:
        if isinstance(action, dict) and action.get("IRCommandName"):
            return str(action["IRCommandName"])
    return None


def _power_fields(features: list) -> tuple[int | None, str | None, str | None]:
    """(PowerTypeId, on command, off command) from DeviceFeatures."""
    feature = next(
        (f for f in features
         if isinstance(f, dict) and f.get("__type") == "PowerFeature"),
        None,
    )
    if feature is None:
        return None, None, None
    power_type = feature.get("PowerTypeId")
    if type(power_type) is not int or power_type not in (POWER_DISCRETE, POWER_TOGGLE):
        return None, None, None
    if power_type == POWER_TOGGLE:
        command = _first_ir_command(feature.get("PowerToggleActions"))
        return power_type, command, command
    return (
        power_type,
        _first_ir_command(feature.get("PowerOnActions")),
        _first_ir_command(feature.get("PowerOffActions")),
    )


def _input_names(features: list) -> tuple[str, ...] | None:
    """InputFeature input names, dropping null entries; None when empty."""
    feature = next(
        (f for f in features
         if isinstance(f, dict) and f.get("__type") == "InputFeature"),
        None,
    )
    if feature is None:
        return None
    names = tuple(
        str(item["InputName"])
        for item in feature.get("Inputs") or []
        if isinstance(item, dict) and item.get("InputName")
    )
    return names or None


def _single_press(actions) -> str | None:
    """The command when actions is one plain press, or None.

    A sequence, a wait or a hold is never cut down to its first key.
    """
    if not isinstance(actions, list) or len(actions) != 1:
        return None
    action = actions[0]
    if (
        not isinstance(action, dict)
        or action.get("__type") != "IRPressAction"
        or action.get("Duration")
    ):
        return None
    command = action.get("IRCommandName")
    return command if isinstance(command, str) else None


def _input_commands(features: list) -> tuple[tuple[str, str], ...]:
    """(input name, command) for each input the hub selects with one press."""
    feature = next(
        (f for f in features
         if isinstance(f, dict) and f.get("__type") == "InputFeature"),
        {},
    )
    # The hub plays these around every input, which makes each one a sequence.
    if feature.get("StartActions") or feature.get("FinishActions"):
        return ()
    return tuple(
        (str(item["InputName"]), command)
        for item in feature.get("Inputs") or []
        if isinstance(item, dict) and item.get("InputName")
        and (command := _single_press(item.get("Actions")))
    )


def extract_state_version(reply) -> str | None:
    """The stateVersion inside an /api/state reply, however deeply escaped."""
    if reply is None:
        return None
    raw = reply if isinstance(reply, str) else json.dumps(reply)
    # The engine wraps the digest as a JSON string; drop the escaping so one
    # expression finds stateVersion at any nesting depth, like the web UI.
    match = re.search(r'"stateVersion"\s*:\s*"?(\d+)', raw.replace("\\", ""), re.IGNORECASE)
    return match.group(1) if match else None


def _resolve(items, name_or_id: str):
    text = str(name_or_id).strip()
    for item in items:
        if item.name == text:
            return item
    for item in items:
        if item.id == text:
            return item
    folded = text.casefold()
    for item in items:
        if item.name.casefold() == folded:
            return item
    return None


def ambiguity_note(devices, name_or_id: str) -> str | None:
    """Why an exact name won over a different numeric ID, or None.

    Kept pure (no logger) so tests load this module directly; the caller
    logs the returned note. Mirrors _resolve's order: exact name, then ID.
    """
    text = str(name_or_id).strip()
    named = next((d for d in devices if d.name == text), None)
    if named is None:
        return None
    other = next((d for d in devices if d.id == text and d is not named), None)
    if other is None:
        return None
    return (
        f"{text!r} matches device name {named.name!r} and the ID of "
        f"{other.name!r}; using the exact name"
    )


def plan_device_commands(device: HubDevice, commands) -> list[str]:
    """The hub spellings to send, or ValueError naming the device's commands.

    Pure so tests cover the message without Home Assistant; the caller
    turns ValueError into HomeAssistantError. Fails fast: any unknown
    command aborts the whole call instead of silently sending a subset.
    """
    wanted = list(commands or [])
    if not wanted:
        raise ValueError(f"{device.name} got no command to send")
    resolved: list[str] = []
    unknown: list[str] = []
    for item in wanted:
        name = resolve_command(device, item)
        if name is None:
            unknown.append(str(item))
        else:
            resolved.append(name)
    if unknown:
        known = ", ".join(device.commands) or "none"
        raise ValueError(
            f"{device.name} has no command {unknown[0]!r}; it has: {known}"
        )
    return resolved


#: JSON budget for the remote's per-device command attributes, well under
#: Home Assistant's ~16 KiB state-attribute limit with room for the rest.
MAX_COMMAND_ATTRS_BYTES = 8000


def device_command_attributes(
    devices, max_bytes: int = MAX_COMMAND_ATTRS_BYTES
) -> tuple[dict[str, list[str]], bool]:
    """Per-device command names that fit in max_bytes of JSON, plus truncated.

    Keys are device names; a device whose full list does not fit keeps a
    prefix of its commands. Callers expose the truncated flag so users know
    the attributes are a preview, not the full list.
    """
    attrs: dict[str, list[str]] = {}
    truncated = False
    for device in devices:
        names = list(device.commands)
        while names and len(json.dumps({**attrs, device.name: names})) > max_bytes:
            names = names[:-1]
            truncated = True
        if len(json.dumps({**attrs, device.name: names})) > max_bytes:
            # Even an empty list for this device no longer fits; stop
            # without adding it so the budget always holds.
            truncated = True
            break
        if names != list(device.commands):
            truncated = True
        attrs[device.name] = names
    return attrs, truncated


def resolve_command(device: HubDevice, command: str) -> str | None:
    """The device's own spelling of a command: exact, then case-insensitive."""
    text = str(command).strip()
    if text in device.commands:
        return text
    folded = text.casefold()
    return next((c for c in device.commands if c.casefold() == folded), None)


def engine_reply(raw: str | None) -> dict:
    """The engine's reply that the hub wraps as a JSON string; {} if unreadable."""
    try:
        reply = json.loads(raw or "")
    except ValueError:
        return {}
    return reply if isinstance(reply, dict) else {}


def current_activity_id(state: dict) -> str | None:
    """The running activity's ID from GET /api/activity-state, or None."""
    result = (engine_reply(state.get("reply")).get("data") or {}).get("result")
    return None if result is None else str(result)


def engine_error(raw: str | None) -> str | None:
    """Why the engine refused a command, or None when it took it."""
    reply = engine_reply(raw)
    code = reply.get("code")
    if code in (None, 200, "200"):
        return None
    return str(reply.get("msg") or f"engine code {code}")
