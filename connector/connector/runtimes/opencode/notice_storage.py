"""Runtime-owned, all-generation notice KV budget; no deletion or replay."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import threading
from dataclasses import dataclass

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol.errors import RuntimeUnavailableError

NOTICE_KEY_PREFIX = "opencode.notices."
_KEY = re.compile(r"opencode\.notices\.[a-f0-9]{64}\Z", re.ASCII)


class OpenCodeNoticeStorageError(RuntimeUnavailableError):
    code = "opencode_notice_storage_unavailable"

    def __init__(self, *, capacity=False):
        self.capacity = capacity
        super().__init__(
            "OpenCode notice storage reached its bounded capacity; recovery is required"
            if capacity
            else "OpenCode notice storage is unavailable; repair and restart"
        )


@dataclass(frozen=True, slots=True)
class NoticeStorageLimits:
    max_keys: int = 1024
    max_item_bytes: int = 4 * 1024 * 1024
    max_total_bytes: int = 16 * 1024 * 1024

    def __post_init__(self):
        for value, ceiling in (
            (self.max_keys, 1024),
            (self.max_item_bytes, 4 * 1024 * 1024),
            (self.max_total_bytes, 16 * 1024 * 1024),
        ):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid OpenCode notice storage budget")


class BudgetedNoticeStore:
    """One handle per runtime, same event loop and real KV object as the Host.

    All reserved keys in that file count, including prior source generations.
    Bounds are canonical UTF-8 value bytes, not file framing, other KV data or
    RSS. Reads never treat a malformed non-object as an absent outbox. Nothing
    is evicted, even at capacity; settled identity facts must not disappear.
    """

    def __init__(self, kv, identity, source, *, limits=None):
        if not isinstance(kv, JsonKeyValueStore):
            raise TypeError("OpenCode notice budgeting requires the original JSON KV")
        self._kv, self._identity, self._source = kv, identity, source
        self.limits = limits or NoticeStorageLimits()
        if not isinstance(self.limits, NoticeStorageLimits):
            raise TypeError("Invalid OpenCode notice storage limits")
        self._original_limits = self.limits
        self._loop = asyncio.get_running_loop()
        self._thread = threading.get_ident()
        self._failed = False
        self.check()

    def assert_binding(self, kv, identity, source):
        if (
            kv is not self._kv
            or identity is not self._identity
            or source is not self._source
        ):
            raise ValueError(
                "OpenCode notices require their original budgeted KV owner"
            )
        self._check()

    def _check(self):
        if self._failed:
            raise OpenCodeNoticeStorageError()
        if self.limits is not self._original_limits:
            raise OpenCodeNoticeStorageError()
        if (
            threading.get_ident() != self._thread
            or asyncio.get_running_loop() is not self._loop
        ):
            raise ValueError("OpenCode notice storage belongs to its runtime loop")
        self._identity.assert_current(self._source)

    def _fail(self):
        self._failed = True
        self._identity.fence()
        raise OpenCodeNoticeStorageError()

    def _size(self, value):
        # Shape/depth validation happens before encoding: JSONEncoder otherwise
        # accepts integer object keys, and arbitrarily deep data can retain raw
        # exceptions. No complete second encoded value is retained here.
        stack = [(value, 0)]
        while stack:
            item, depth = stack.pop()
            if depth > 64:
                raise ValueError("Invalid notice storage JSON")
            if item is None or type(item) in (str, int, bool):
                continue
            if type(item) is float and math.isfinite(item):
                continue
            if isinstance(item, list):
                stack.extend((child, depth + 1) for child in item)
            elif isinstance(item, dict) and all(isinstance(key, str) for key in item):
                stack.extend((child, depth + 1) for child in item.values())
            else:
                raise ValueError("Invalid notice storage JSON")
        size = 0
        for chunk in json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).iterencode(value):
            size += len(chunk.encode("utf-8"))
            if size > self.limits.max_item_bytes:
                raise OpenCodeNoticeStorageError(capacity=True)
        return size

    def _validate(self, values):
        count = total = 0
        for key, value in values.items():
            if not isinstance(key, str):
                raise TypeError("Invalid notice storage key")
            if not key.startswith(NOTICE_KEY_PREFIX):
                continue
            if not _KEY.fullmatch(key) or not isinstance(value, dict):
                raise ValueError("Invalid reserved notice storage entry")
            count += 1
            total += self._size(value)
            if count > self.limits.max_keys or total > self.limits.max_total_bytes:
                raise OpenCodeNoticeStorageError(capacity=True)

    def _access(self, key=None, value=None, *, write=False):
        self._check()
        if key is not None and (not isinstance(key, str) or not _KEY.fullmatch(key)):
            raise ValueError("Invalid OpenCode notice storage key")
        failed = False
        try:
            # Same object lock protects the entire reload/validate/write segment;
            # no document is cached across an await or delegated back to set().
            with self._kv._lock:
                document = self._kv.read_document()
                values = document["values"]
                self._validate(values)
                if write:
                    if not isinstance(value, dict):
                        raise ValueError("Invalid notice storage value")
                    values[key] = copy.deepcopy(value)
                    self._validate(values)  # Replacement, never old+new double count.
                    self._check()
                    self._kv.write_document(document)
                    self._check()
                    return None
                return copy.deepcopy(values.get(key)) if key is not None else None
        except OpenCodeNoticeStorageError:
            raise
        except Exception:  # noqa: BLE001 -- raw paths/JSON never escape as context
            failed = True
        if failed:
            self._fail()

    def check(self):
        self._access()

    def get(self, key):
        return self._access(key)

    def set(self, key, value):
        self._access(key, value, write=True)
