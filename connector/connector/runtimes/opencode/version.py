"""Forward-compatible release admission, not proof of API or source identity."""

from __future__ import annotations

import re

BASELINE_VERSION = "2.2.5"
SUPPORTED_VERSION_RANGE = ">=2.2.5 <3.0.0"
_BASELINE = (2, 2, 5)
_RELEASE = re.compile(
    r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
    re.ASCII,
)


def version_is_compatible(value: object) -> bool:
    """Admit newer 2.x stable releases; actual response validation still applies.

    Accept a conventional v prefix and build metadata, but keep the original
    string for diagnostics/registration identity. Prereleases are not stable
    releases and an unknown major requires a new protocol adaptation.
    """
    release = release_version(value)
    return release is not None and release[0] == _BASELINE[0] and release >= _BASELINE


def release_version(value: object) -> tuple[int, int, int] | None:
    """Parse a stable release, including unsupported majors for downgrade checks."""
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return None
    match = _RELEASE.fullmatch(value)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())
