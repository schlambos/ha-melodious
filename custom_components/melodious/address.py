"""Hub address normalisation, formatting, and config-entry migration helpers.

Pure rules, no Home Assistant imports, so tests can load this module directly.
"""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://(.*)$")
_BARE_HTTP_SCHEME_RE = re.compile(r"^https?:", re.IGNORECASE)
_BRACKETED_NETLOC_RE = re.compile(r"^\[([^\]]+)\](?::(\d+))?$")
# Underscores are not valid in public DNS names, but many home routers hand
# out names such as ``harmony_hub.lan`` and they resolve, so accept them.
_HOST_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")


def normalize_hub_address(raw: Any) -> tuple[str, int | None]:
    """Return ``(host, port)`` from a user-entered hub address, or raise ValueError.

    Accepts bare IPv4/IPv6 addresses, bracketed IPv6 literals, hostnames,
    ``http://`` or ``https://`` prefixes, trailing slashes or paths,
    ``host:port``, and surrounding whitespace. IPv6 addresses are returned
    without brackets in canonical compressed form; hostnames are lowercased.
    """
    if not isinstance(raw, str):
        raise ValueError("Hub address must be a string")
    text = raw.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("Invalid hub address")

    # Handle bare IPv4/IPv6 literals first so unbracketed IPv6 colons are not
    # misinterpreted as host:port by urlsplit.
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        return str(ip), None

    scheme_match = _SCHEME_RE.match(text)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported scheme: {scheme}")
        url_to_split = f"{scheme}://{scheme_match.group(2)}"
    else:
        if text.startswith(("/", "://")) or _BARE_HTTP_SCHEME_RE.match(text):
            raise ValueError("Invalid hub address")
        url_to_split = f"http://{text}"

    parts = urlsplit(url_to_split)
    netloc = parts.netloc
    if not netloc or "@" in netloc or parts.username is not None or parts.password is not None:
        raise ValueError("Invalid hub address")

    bracketed = "[" in netloc or "]" in netloc
    if bracketed:
        if not _BRACKETED_NETLOC_RE.match(netloc):
            raise ValueError("Invalid bracketed IPv6 address")
    elif ":" in netloc:
        host_part, _, port_part = netloc.partition(":")
        if not host_part or not port_part or not port_part.isdigit():
            raise ValueError("Invalid port in hub address")

    port = parts.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Port out of range")

    host = parts.hostname
    if not host:
        raise ValueError("Missing host in hub address")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if bracketed:
        if not isinstance(ip, ipaddress.IPv6Address):
            raise ValueError("Bracketed host must be an IPv6 address")
        return str(ip), port
    if ip is not None:
        return str(ip), port

    if host.endswith("."):
        host = host[:-1]
    if not host:
        raise ValueError("Missing host in hub address")

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as err:
        raise ValueError("Invalid hostname") from err

    if len(ascii_host) > 253:
        raise ValueError("Hostname too long")
    labels = ascii_host.split(".")
    if any(not _HOST_LABEL_RE.match(label) for label in labels):
        raise ValueError("Invalid hostname")
    # Reject numeric TLDs (e.g. malformed IPv4 like 192.168.1.999 or 192.168.1).
    if labels[-1].isdigit():
        raise ValueError("Invalid IPv4 address or hostname")

    return ascii_host, port


def normalize_hub_id(value: Any) -> str | None:
    """The hub's reported Hub ID (``hubId`` in GET /api/version), or None.

    The hub answers with the contents of its hub_id file, or an empty
    string when it has none, and older hubs have no /api/version at all.
    A hand-edited file may carry leading zeros; an all-digit ID compares
    by number so those still match.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return text.lstrip("0") or None
    return text


def hub_host_port(host: Any, port: Any, default_port: int = 8080) -> str:
    """Fallback hub identity: the normalised ``host:port``.

    A stored host the normaliser rejects (kept untouched by the #44
    migration) falls back to the raw stored text so the key stays stable.
    """
    try:
        normalised, parsed_port = normalize_hub_address(host)
    except (TypeError, ValueError):
        normalised, parsed_port = str(host if host is not None else "").strip(), None
    effective_port = parsed_port if parsed_port is not None else port
    if effective_port is None:
        effective_port = default_port
    return f"{normalised}:{effective_port}"


def hubs_match(first: tuple[str | None, str], second: tuple[str | None, str]) -> bool:
    """Whether two ``(hub_id, host:port)`` identities are the same hub.

    When both sides report a Hub ID it decides: a replacement hub at the
    same address is a different hub. When either side has none, the
    normalised host:port is the only signal there is.
    """
    first_id, first_key = first
    second_id, second_key = second
    if first_id and second_id:
        return first_id == second_id
    return first_key == second_key


def format_url_host(host: str) -> str:
    """Wrap an IPv6 literal in brackets for URLs; leave IPv4 and hostnames bare."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def migrate_hub_entry_data(
    data: Mapping[str, Any],
    title: str | None = None,
    default_port: int = 8080,
) -> tuple[dict[str, Any], str, str | None]:
    """Normalise stored config-entry data, unique_id, and auto-generated title."""
    old_host = data.get("host")
    new_host, parsed_port = normalize_hub_address(old_host)
    new_data = dict(data)
    new_data["host"] = new_host
    if parsed_port is not None:
        new_data["port"] = parsed_port
    elif new_data.get("port") is None:
        new_data["port"] = default_port
    new_title = (
        f"Melodious hub {new_host}"
        if title == f"Melodious hub {old_host}"
        else title
    )
    return new_data, new_host, new_title
