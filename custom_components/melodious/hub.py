"""The Melodious hub's HTTP API, as this integration uses it."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import aiohttp

from .address import format_url_host, normalize_hub_id
from .catalogue import extract_state_version
from .devices import hub_ha_devices

_WEBHOOK_ID_RE = re.compile(r"(/api/webhook/)([^\s/'\"?&#]+)")


def mask_webhook_id(webhook_id: str) -> str:
    """A webhook ID that is safe to show: its last 4 characters, or nothing."""
    return "…" if len(webhook_id) <= 4 else f"…{webhook_id[-4:]}"


def redact_webhook_urls(text: str) -> str:
    """Text with every webhook URL's ID replaced by its last 4 characters.

    Hub error text is shown in logs, notifications and service errors. If
    the hub ever quotes a webhook target back, the ID must not go with it:
    the ID alone is enough to send commands into Home Assistant.
    """
    def masked(match: re.Match[str]) -> str:
        return match.group(1) + mask_webhook_id(match.group(2))
    return _WEBHOOK_ID_RE.sub(masked, text)


def redact_secrets(text: str, webhook_id: str | None = None) -> str:
    """Text safe to log: webhook URLs masked, plus this entry's bare ID.

    A hub can echo the ID on its own, without the /api/webhook/ prefix that
    ``redact_webhook_urls`` looks for, so the known ID is masked wherever
    it appears.
    """
    masked = redact_webhook_urls(text)
    if webhook_id and len(webhook_id) > 4:
        masked = masked.replace(webhook_id, mask_webhook_id(webhook_id))
    return masked


class HubError(Exception):
    """The hub couldn't be reached or didn't take the request."""


class HubRefused(HubError):
    """The hub's writer refused the device set (HTTP 422); retrying won't help."""


async def fetch_hub_id(client: Any) -> str | None:
    """Best-effort Hub ID from a client; None when it has none or cannot say.

    Identity checks run inside setup and the config flow, where a hub that
    cannot answer must fall back to host:port rather than break either.
    """
    hub_id = getattr(client, "hub_id", None)
    if not callable(hub_id):
        return None
    try:
        return normalize_hub_id(await hub_id())
    except Exception:
        return None


class HubClient:
    """codex_webui on the hub. Bodies are JSON with Content-Length; it ignores chunked ones."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        username: str | None = None,
        password: str | None = None,
        webhook_id: str | None = None,
    ) -> None:
        self._session = session
        self._base = f"http://{format_url_host(host)}:{port}"
        self._auth = aiohttp.BasicAuth(username, password or "") if username else None
        self._webhook_id = webhook_id

    def _redact(self, text: str) -> str:
        """Hub text that is safe to put in an exception, a log or the UI."""
        return redact_secrets(text, self._webhook_id)

    async def _request(
        self, method: str, path: str, payload: Any = None, timeout: int = 20, form: dict | None = None
    ) -> Any:
        try:
            async with self._session.request(
                method,
                self._base + path,
                json=payload if form is None else None,
                data=form,
                auth=self._auth,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status == 401:
                    raise HubError("the hub asked for a username and password")
                if response.status == 404:
                    raise HubError(f"the hub has no {path}; update Melodious on the hub")
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    body = None
                if response.status == 422:
                    refused = (body or {}).get("error") or "the hub refused the change"
                    raise HubRefused(self._redact(str(refused)))
                if response.status != 200 or not isinstance(body, dict):
                    detail = (body or {}).get("error") if isinstance(body, dict) else None
                    raise HubError(
                        self._redact(str(detail)) if detail else f"the hub answered HTTP {response.status}"
                    )
                return body
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HubError(self._redact(f"could not reach the hub: {err}")) from err

    async def version(self) -> dict:
        """GET /api/version as a dict; empty when the hub predates it (404)."""
        try:
            version = await self._request("GET", "/api/version")
        except HubError:
            return {}
        return version if isinstance(version, dict) else {}

    async def hub_id(self, timeout: int = 5) -> str | None:
        """The hub's own Hub ID from GET /api/version; None when it has none.

        This is the hub's identity, not its address: the same hub keeps it
        at any IP or hostname, and a different hub at the same address
        reports a different one. Older hubs (no /api/version) and hubs
        whose hub_id file is unreadable answer with nothing usable.
        """
        try:
            version = await self._request("GET", "/api/version", timeout=timeout)
        except HubError:
            return None
        return normalize_hub_id(version.get("hubId") if isinstance(version, dict) else None)

    async def features(self) -> set[str]:
        """Feature flags from GET /api/version; empty when the hub predates it."""
        return set((await self.version()).get("features") or [])

    async def device_names(self) -> set[str]:
        """Names of the hub's devices that aren't Home Assistant devices."""
        config = await self._request("GET", "/api/activity-config")
        names = set()
        for entry in (config.get("deviceList") or {}).get("DevicesWithFeatures") or []:
            device = entry.get("Device") or {}
            tag = str((device.get("AutoDetectedDevice") or {}).get("Id") or "")
            if device.get("Name") and not tag.startswith("melodious-ha-"):
                names.add(str(device["Name"]))
        return names

    async def ha_devices(self) -> list[dict]:
        """The hub's current HA device specs, for seeding _previous on first run."""
        config = await self._request("GET", "/api/activity-config")
        return hub_ha_devices(config)

    async def state_version(self, version: str | None = None) -> tuple[bool, str | None]:
        """GET /api/state?version=<last>: (changed, stateVersion).

        Omitting the version forces a full read. The hub answers HTTP 200
        either way; ``changed`` and the inner ``code`` carry the 304.
        """
        path = "/api/state"
        if version not in (None, ""):
            path += "?version=" + quote(str(version), safe="")
        body = await self._request("GET", path)
        if not body.get("changed"):
            return False, version
        return True, extract_state_version(body.get("reply")) or version

    async def activity_config(self) -> dict:
        return await self._request("GET", "/api/activity-config", timeout=30)

    async def activity_state(self) -> dict:
        return await self._request("GET", "/api/activity-state")

    async def run_activity(self, activity_id: str) -> dict:
        """Start an activity; "-1" is PowerOff. Form-encoded, like the hub's web app."""
        return await self._request("POST", "/api/activity-run", form={"activityId": activity_id}, timeout=60)

    async def send_command(
        self, device_id: str, command: str, status: str | None = None, hold_id: str | None = None
    ) -> dict:
        """POST /api/ir-send. It answers 200 even when the engine refuses; read `reply`."""
        form = {"deviceId": device_id, "command": command}
        if status:
            form.update(status=status, holdId=hold_id or "")
        return await self._request("POST", "/api/ir-send", form=form, timeout=30)

    async def sleep_timer(self) -> dict:
        """GET /api/sleep-timer: {state: on|off|unknown, remainingSeconds, timerId}."""
        return await self._request("GET", "/api/sleep-timer")

    async def set_sleep_timer(self, minutes: int) -> dict:
        """Set (or replace) the hub's sleep timer; the answer is the state read back."""
        return await self._request("POST", "/api/sleep-timer", {"minutes": minutes})

    async def cancel_sleep_timer(self) -> dict:
        """Cancel it. DELETE takes a JSON body like the hub's other changes."""
        return await self._request("DELETE", "/api/sleep-timer", {})

    async def commit(self, device_set: dict, dry_run: bool = False) -> dict:
        """Replace the hub's Home Assistant devices. The writer can take up to 45 s."""
        return await self._request("POST", "/api/ha-devices", {**device_set, "dryRun": dry_run}, timeout=120)

    async def push_state(self, state_payload: dict) -> dict:
        """POST /api/ha-state. Volatile state snapshot (tmpfs only on the hub)."""
        return await self._request("POST", "/api/ha-state", state_payload, timeout=10)
