"""Project-scoped OpenCode catalogs. Keep only explicitly public fields."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from connector.runtime_protocol import (
    RuntimeAgentCatalog,
    RuntimeAgentItem,
    RuntimeCatalogContext,
    RuntimeInvalidRequestError,
    RuntimeModelCatalog,
    RuntimeModelItem,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.sessions import _text, model_selection_id


def _agents(rows):
    for row in rows:
        if not isinstance(row, dict):
            raise OpenCodeProtocolError()
        if (
            row.get("mode") not in ("primary", "all")
            or row.get("hidden", False) is not False
        ):
            continue
        ident = _text(row.get("id"))
        yield RuntimeAgentItem(
            id=ident,
            selection_id=ident,
            title=_text(row.get("name") or ident, limit=4096),
        )


def _models(rows):
    for row in rows:
        if not isinstance(row, dict):
            raise OpenCodeProtocolError()
        if row.get("enabled") is not True or row.get("status") in (
            "deprecated",
            "disabled",
        ):
            continue
        provider = _text(row.get("providerID"))
        ident = _text(row.get("id"))
        title = _text(row.get("name") or ident, limit=4096)
        variants = row.get("variants", [])
        if not isinstance(variants, list) or len(variants) > 256:
            raise OpenCodeProtocolError()
        options = [None]
        for variant in variants:
            if not isinstance(variant, dict):
                raise OpenCodeProtocolError()
            if variant.get("disabled", False) is False:
                options.append(_text(variant.get("id")))
        for name in options:
            selection = model_selection_id(provider, ident, name)
            yield RuntimeModelItem(
                id=selection,
                selection_id=selection,
                title=" · ".join(v for v in (title, provider, name) if v),
                metadata={"providerID": provider, "modelID": ident, "variant": name},
            )


@dataclass(frozen=True)
class _Entry:
    expires: float
    revision: int
    items: tuple[RuntimeModelItem | RuntimeAgentItem, ...]
    size: int


def _project(kind, value, cwd, now):
    if not isinstance(value, dict) or not isinstance(value.get("location"), dict):
        raise OpenCodeProtocolError()
    actual = _text(value["location"].get("directory"), limit=32768)
    if cwd and os.path.normcase(os.path.normpath(actual)) != os.path.normcase(
        os.path.normpath(cwd)
    ):
        raise OpenCodeProtocolError()
    rows = value.get("data")
    if not isinstance(rows, list) or len(rows) > 8192:
        raise OpenCodeProtocolError()
    # The native model.settings can contain credentials and endpoints. Never
    # put raw rows, request defaults, permissions or plugin code into the cache.
    items = []
    public = sha256()
    seen = set()
    size = 0
    for item in (_models if kind == "model" else _agents)(rows):
        if item.id in seen or len(items) >= 8192:
            raise OpenCodeProtocolError()
        seen.add(item.id)
        encoded = json.dumps([item.id, item.title], ensure_ascii=False).encode("utf-8")
        size += len(encoded)
        if size > 2 * 1024 * 1024:
            raise OpenCodeProtocolError()
        public.update(encoded)
        items.append(item)
    return _Entry(
        now + 30, int.from_bytes(public.digest()[:6], "big"), tuple(items), size
    )


class ProjectCatalogs:
    def __init__(self, control, *, clock=time.monotonic):
        self.control = control
        self.clock = clock
        self.entries = OrderedDict()
        self.locks = {}
        self.epoch = 0

    def clear(self):
        self.epoch += 1
        self.entries.clear()

    async def _load(self, kind, cwd, refresh):
        key = (kind, os.path.normcase(os.path.normpath(cwd)) if cwd else None)
        if key not in self.locks and len(self.locks) >= 16:
            raise RuntimeUnavailableError("OpenCode catalog is busy")
        slot = self.locks.setdefault(key, [asyncio.Lock(), 0])
        if slot[1] >= 32:
            raise RuntimeUnavailableError("OpenCode catalog is busy")
        slot[1] += 1
        before = self.entries.get(key)
        try:
            async with slot[0]:
                self.control.check()
                cached = self.entries.get(key)
                if (
                    cached
                    and cached.expires > self.clock()
                    and (not refresh or before is not cached)
                ):
                    self.entries.move_to_end(key)
                    return cached
                # First access can initialize the native project and raise a
                # project.updated event. Re-read once instead of caching a stale
                # projection or requiring a second click.
                for attempt in range(2):
                    if attempt:
                        # Project initialization emits project, provider,
                        # model and agent updates in a single short burst.
                        await asyncio.sleep(0.15)
                        self.control.check()
                    epoch = self.epoch
                    response = await self.control.client.read_json(
                        "/api/" + kind,
                        params={"location[directory]": cwd} if cwd else None,
                    )
                    self.control.check()
                    if epoch == self.epoch:
                        break
                else:
                    raise RuntimeUnavailableError(
                        "OpenCode configuration changed; refresh the catalog"
                    )
                entry = _project(kind, response, cwd, self.clock())
                self.entries[key] = entry
                self.entries.move_to_end(key)
                while (
                    len(self.entries) > 16
                    or sum(e.size for e in self.entries.values()) > 8 * 1024 * 1024
                ):
                    self.entries.popitem(last=False)
                return entry
        finally:
            slot[1] -= 1
            if not slot[1]:
                del self.locks[key]

    async def list(self, kind, context=None, query=None, limit=100, refresh=False):
        self.control.check()
        if (
            kind not in ("model", "agent")
            or type(limit) is not int
            or not 1 <= limit <= 200
        ):
            raise RuntimeInvalidRequestError("Invalid OpenCode catalog request")
        scope = context or RuntimeCatalogContext()
        cwd = scope.cwd
        if scope.session_id:
            native = self.control.resolve(
                scope.session_id, scope.external_session_id, owned=False
            )
            detail = await self.control.detail(native)
            if cwd and cwd != detail.cwd:
                raise RuntimeInvalidRequestError(
                    "OpenCode directory differs from session"
                )
            cwd = detail.cwd
        elif scope.external_session_id:
            raise RuntimeInvalidRequestError("OpenCode session scope is required")
        if cwd is not None and (not Path(cwd).is_absolute() or "\x00" in cwd):
            raise RuntimeInvalidRequestError(
                "OpenCode requires an absolute project directory"
            )
        entry = await self._load(kind, cwd, refresh)
        needle = (query or "").strip().casefold()
        items = tuple(
            i
            for i in entry.items
            if not needle or needle in i.title.casefold() or needle in i.id.casefold()
        )[:limit]
        params = {
            "runtime": "opencode",
            "runtime_id": self.control.runtime_id,
            "revision": entry.revision,
            "context": context,
        }
        if kind == "agent":
            return RuntimeAgentCatalog(**params, agents=items)
        return RuntimeModelCatalog(**params, models=items)
