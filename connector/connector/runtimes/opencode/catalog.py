"""Project-scoped OpenCode catalogs. Keep only explicitly public fields."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import islice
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
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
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


def _project_preferences(documents, cwd):
    """Use local declarations for ranking only. Never expose raw config fields."""
    if not isinstance(documents, list) or len(documents) > 256:
        return None, set()
    directory = Path(os.path.normpath(cwd))
    configured = set()
    inline = set()
    preferred = None
    nearest = -1
    for doc in documents:
        if not isinstance(doc, dict) or doc.get("type") != "document":
            continue
        path, info = doc.get("path"), doc.get("info")
        if not isinstance(info, dict):
            continue
        # Inline service configuration has no path. Its providers can signal
        # a cold start, but it is not a project-level default.
        parent = None
        if path is not None:
            if not isinstance(path, str) or not 0 < len(path) <= 32768:
                continue
            file = Path(os.path.normpath(path))
            parent = file.parent
            if parent.name == ".opencode":
                parent = parent.parent
            if not directory.is_relative_to(parent) or file.name not in {
                "opencode.json",
                "opencode.jsonc",
            }:
                continue
        model = info.get("model")
        if parent and isinstance(model, dict) and len(parent.parts) >= nearest:
            provider, ident = model.get("providerID"), model.get("model")
            if isinstance(provider, str) and isinstance(ident, str):
                preferred = provider, ident
                nearest = len(parent.parts)
        providers = info.get("providers")
        if not isinstance(providers, dict):
            continue
        for provider, data in providers.items():
            models = data.get("models") if isinstance(data, dict) else None
            if isinstance(models, dict):
                if len(configured) + len(inline) + len(models) > 8192:
                    return preferred, set()
                target = configured if parent else inline
                target.update((provider, ident) for ident in models)
    # An inline provider can be ready before the project's provider.
    return preferred, configured or inline


def _models_starting(entry, preferences):
    if not entry.items:
        return True
    preferred, configured = preferences or (None, set())
    if not configured and not preferred:
        return False
    available = {(m.metadata["providerID"], m.metadata["modelID"]) for m in entry.items}
    return (preferred is not None and preferred not in available) or (
        bool(configured) and configured.isdisjoint(available)
    )


def _models(rows, preferred):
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
            metadata = {"providerID": provider, "modelID": ident, "variant": name}
            if preferred == (provider, ident) and name is None:
                metadata["projectDefault"] = True
            yield RuntimeModelItem(
                id=selection,
                selection_id=selection,
                title=" · ".join(v for v in (title, provider, name) if v),
                metadata=metadata,
            )


def _matches(item, needle, paths, terms):
    if not needle:
        return True
    title = item.title.casefold()
    if not isinstance(item, RuntimeModelItem):
        return needle in title or needle in item.id.casefold()
    ident = item.metadata["modelID"].casefold()
    model = f"{item.metadata['providerID'].casefold()}/{ident}"
    if paths:
        # Match the entire provider prefix, not the end of another provider.
        # A native model ID may also have its own namespace, e.g. org/model.
        if not all(model.startswith(path) or path in ident for path in paths):
            return False
        if not terms:
            return True
    elif needle in title or needle in model:
        return True
    # Model labels often insert version numbers or a product name between
    # the family and release date. Keep numeric runs intact ("family1214").
    text = f"{model} {title}"
    return bool(terms) and all(term in text for term in terms)


@dataclass(frozen=True)
class _Entry:
    expires: float
    revision: int
    items: tuple[RuntimeModelItem | RuntimeAgentItem, ...]
    size: int


@dataclass
class _LoadSlot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    readers: int = 0
    partial: _Entry | None = None
    epoch: int = -1


def _project(kind, value, cwd, now, preferences=None):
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
    # Preserve native order within the default, configured and remaining groups.
    groups = ([], [], [])
    public = sha256()
    seen = set()
    size = 0
    preferred, configured = preferences or (None, set())
    candidates = _models(rows, preferred) if kind == "model" else _agents(rows)
    for item in candidates:
        if item.id in seen or len(seen) >= 8192:
            raise OpenCodeProtocolError()
        seen.add(item.id)
        encoded = json.dumps([item.id, item.title], ensure_ascii=False).encode("utf-8")
        size += len(encoded)
        if size > 2 * 1024 * 1024:
            raise OpenCodeProtocolError()
        rank = 2
        if kind == "model":
            key = item.metadata["providerID"], item.metadata["modelID"]
            rank = 0 if key == preferred else 1 if key in configured else 2
            public.update(bytes([rank]))
        public.update(encoded)
        groups[rank].append(item)
    items = tuple(item for group in groups for item in group)
    return _Entry(now + 30, int.from_bytes(public.digest()[:6], "big"), items, size)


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

    async def _preferences(self, cwd):
        # Same scoped native config API as command discovery. A slow or older
        # server must not make an otherwise usable model list unavailable.
        try:
            async with asyncio.timeout(1.5):
                documents = await self.control.client.read_json(
                    "/api/config", params={"location[directory]": cwd}
                )
        except (
            TimeoutError,
            OpenCodeHTTPError,
            OpenCodeProtocolError,
            OpenCodeTransportError,
        ):
            return None
        return _project_preferences(documents, cwd)

    async def _load(self, kind, cwd, refresh):
        key = (kind, os.path.normcase(os.path.normpath(cwd)) if cwd else None)
        if key not in self.locks and len(self.locks) >= 16:
            raise RuntimeUnavailableError("OpenCode catalog is busy")
        slot = self.locks.setdefault(key, _LoadSlot())
        if slot.readers >= 32:
            raise RuntimeUnavailableError("OpenCode catalog is busy")
        slot.readers += 1
        before = self.entries.get(key)
        try:
            async with slot.lock:
                self.control.check()
                if slot.partial is not None and slot.epoch == self.epoch:
                    return slot.partial
                cached = self.entries.get(key)
                if (
                    cached
                    and cached.expires > self.clock()
                    and (not refresh or before is not cached)
                ):
                    self.entries.move_to_end(key)
                    return cached
                # OpenCode can return a successful empty/built-in catalog
                # before the project's providers have finished initializing.
                scoped_models = kind == "model" and cwd is not None
                delays = (0, 0.2, 0.45) if scoped_models else (0, 0.15)
                preferences = None
                config_epoch = None
                for attempt, delay in enumerate(delays):
                    if delay:
                        await asyncio.sleep(delay)
                        self.control.check()
                    epoch = self.epoch
                    if scoped_models and config_epoch != epoch:
                        preferences = await self._preferences(cwd)
                        config_epoch = epoch
                        self.control.check()
                    response = await self.control.client.read_json(
                        "/api/" + kind,
                        params={"location[directory]": cwd} if cwd else None,
                    )
                    self.control.check()
                    if epoch != self.epoch:
                        continue
                    entry = _project(kind, response, cwd, self.clock(), preferences)
                    if scoped_models and _models_starting(entry, preferences):
                        if attempt == len(delays) - 1:
                            # A permanently unavailable model is not a reason
                            # to invent a choice, or cache a partial result.
                            self.entries.pop(key, None)
                            slot.partial, slot.epoch = entry, epoch
                            return entry
                        continue
                    break
                else:
                    raise RuntimeUnavailableError(
                        "OpenCode configuration changed; refresh the catalog"
                    )
                self.entries[key] = entry
                self.entries.move_to_end(key)
                while (
                    len(self.entries) > 16
                    or sum(e.size for e in self.entries.values()) > 8 * 1024 * 1024
                ):
                    self.entries.popitem(last=False)
                return entry
        finally:
            slot.readers -= 1
            if not slot.readers:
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
        raw = (query or "").strip()
        if kind == "model" and raw.startswith("opencode-model:"):
            matches = (i for i in entry.items if i.id == raw)
        else:
            needle = raw.casefold()
            words = needle.split()
            paths = {word for word in words if "/" in word}
            rest = " ".join(word for word in words if word not in paths)
            terms = set(re.findall(r"[^\W\d_]+|\d+", rest))
            matches = (i for i in entry.items if _matches(i, needle, paths, terms))
        items = tuple(islice(matches, limit))
        params = {
            "runtime": "opencode",
            "runtime_id": self.control.runtime_id,
            "revision": entry.revision,
            "context": context,
        }
        if kind == "agent":
            return RuntimeAgentCatalog(**params, agents=items)
        return RuntimeModelCatalog(**params, models=items)
