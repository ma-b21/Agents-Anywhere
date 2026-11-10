from __future__ import annotations

import re
from collections.abc import Sequence

CLIENT_FEATURES_HEADER = "X-AA-Client-Features"
OPENCODE_UI_FEATURE = "opencode-ui-v1"
MAX_CLIENT_FEATURES_BYTES = 1024
MAX_CLIENT_FEATURES_TOKENS = 32
_FEATURE_TOKEN = re.compile(r"[a-z][a-z0-9-]{0,63}", re.ASCII)


def parse_client_features(values: Sequence[str]) -> frozenset[str] | None:
    """Parse a bounded HTTP token list; None means malformed, not supported.

    This is a non-secret client compatibility claim, never authorization.
    Repeated header lines are equivalent to a comma-separated list.
    """
    if not values:
        return frozenset()
    if sum(map(len, values)) + len(values) - 1 > MAX_CLIENT_FEATURES_BYTES:
        return None
    tokens = ",".join(values).split(",")
    if len(tokens) > MAX_CLIENT_FEATURES_TOKENS:
        return None
    features: set[str] = set()
    for raw_token in tokens:
        token = raw_token.strip(" \t")
        if _FEATURE_TOKEN.fullmatch(token) is None:
            return None
        features.add(token)
    return frozenset(features)
