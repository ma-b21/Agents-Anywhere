"""Local-only connection values. Never serialize resolved credentials."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from connector.runtime_protocol.errors import RuntimeInvalidRequestError


def normalize_endpoint(value: str) -> str:
    """Accept a literal loopback origin, not a URL that could redirect a request.

    `localhost` is pinned to IPv4 loopback instead of relying on DNS or a hosts
    entry. A path, userinfo, query, fragment or scoped address is not an origin.
    No validation error includes the input, which may contain credentials.
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
        or any(char in value for char in "\\%?#")
    ):
        raise RuntimeInvalidRequestError(
            "OpenCode endpoint must be a loopback HTTP(S) origin"
        )
    invalid = False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or (port is not None and not 1 <= port <= 65535)
            or parsed.netloc.endswith(":")
            or re.fullmatch(
                r"(?:localhost|[0-9.]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?",
                parsed.netloc,
                flags=re.IGNORECASE,
            )
            is None
        ):
            raise ValueError
        if host.lower() == "localhost":
            host = "127.0.0.1"
        address = ipaddress.ip_address(host)
        if not address.is_loopback or (
            address.version == 6 and address != ipaddress.IPv6Address("::1")
        ):
            raise ValueError
    except (ValueError, UnicodeError):
        invalid = True
    if invalid:
        raise RuntimeInvalidRequestError(
            "OpenCode endpoint must be a loopback HTTP(S) origin"
        )
    if port == (443 if parsed.scheme == "https" else 80):
        port = None
    authority = f"[{address.compressed}]" if address.version == 6 else str(address)
    if port is not None:
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}"


def _valid_utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


@dataclass(frozen=True)
class OpenCodeEndpoint:
    url: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "url", normalize_endpoint(self.url))
        if (self.username is None) != (self.password is None):
            raise RuntimeInvalidRequestError(
                "OpenCode Basic auth requires a username and password"
            )
        if self.username is not None and (
            not isinstance(self.username, str)
            or not self.username
            or len(self.username) > 256
            or ":" in self.username
            or any(ord(char) < 32 or ord(char) == 127 for char in self.username)
            or not _valid_utf8(self.username)
        ):
            raise RuntimeInvalidRequestError("OpenCode Basic auth username is invalid")
        if self.password is not None and (
            not isinstance(self.password, str)
            or len(self.password) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in self.password)
            or not _valid_utf8(self.password)
        ):
            raise RuntimeInvalidRequestError("OpenCode Basic auth password is invalid")


def endpoint_from_environment(
    url: str,
    *,
    username: str | None = None,
    password_env: str | None = None,
    environment: Mapping[str, str] | None = None,
) -> OpenCodeEndpoint:
    """Resolve a public environment-variable reference only on the Connector."""
    if password_env is None:
        return OpenCodeEndpoint(url, username=username)
    if (
        not isinstance(password_env, str)
        or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", password_env) is None
    ):
        raise RuntimeInvalidRequestError("OpenCode passwordEnv reference is invalid")
    values = os.environ if environment is None else environment
    password = values.get(password_env)
    if password is None:
        raise RuntimeInvalidRequestError(
            "OpenCode passwordEnv is not set on this Connector"
        )
    return OpenCodeEndpoint(url, username=username or "opencode", password=password)
