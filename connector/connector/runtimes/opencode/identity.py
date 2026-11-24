"""Persisted source continuity, with explicit confirmation before unsafe reuse."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import math
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol.errors import (
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.control_store import ControlStore
from connector.runtimes.opencode.endpoint import normalize_endpoint

SOURCE_IDENTITY_KEY = "opencode.sourceIdentity"
MAX_SOURCE_ANCHORS = 8
MAX_SAFE_INTEGER = 9_007_199_254_740_991
AnchorFetcher = Callable[[str], Awaitable[Mapping[str, Any] | None]]


class SourceIdentityError(RuntimeUnavailableError):
    code = "source_continuity_unverified"

    def __init__(
        self,
        *,
        challenge_token: str | None = None,
        allowed_decisions: tuple[str, ...] = (),
    ) -> None:
        message = "OpenCode source is quarantined; verify the source before importing"
        if challenge_token is not None:
            actions = "/".join(allowed_decisions)
            message += (
                f"; set sourceDecision={actions} and "
                f"sourceConfirmation={challenge_token} in runtime configuration"
            )
        super().__init__(message)
        self.challenge_token = challenge_token
        self.allowed_decisions = allowed_decisions


class SourceStorageError(SourceIdentityError):
    code = "source_identity_storage_error"

    def __init__(self) -> None:
        RuntimeUnavailableError.__init__(
            self,
            "OpenCode source identity storage is unavailable; repair local runtime "
            "storage and restart before importing",
        )
        self.challenge_token = None
        self.allowed_decisions = ()


class SourceProbeError(SourceIdentityError):
    code = "source_continuity_probe_failed"

    def __init__(self) -> None:
        RuntimeUnavailableError.__init__(
            self,
            "OpenCode source continuity probe failed; restore authentication and "
            "connectivity before retrying",
        )
        self.challenge_token = None
        self.allowed_decisions = ()


def _text(value: Any, limit: int, *, empty: bool = False) -> bool:
    if (
        not isinstance(value, str)
        or len(value) > limit
        or (not empty and not value)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _generation(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    valid = False
    try:
        parsed = uuid.UUID(value)
        valid = parsed.version == 4 and str(parsed) == value
    except ValueError:
        pass
    return valid


def _token(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _created(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_SAFE_INTEGER


def _anchor_created(value: Any) -> bool:
    # Upstream timestamps are JSON numbers. Preserve fractional milliseconds;
    # the integer-only predicate remains in use for process IDs and v1 storage.
    return (
        type(value) in (int, float)
        and 0 <= value <= MAX_SAFE_INTEGER
        and math.isfinite(value)
    )


@dataclass(frozen=True, slots=True)
class SourceTarget:
    logical_source: str
    connection_generation: tuple[str | None, int, str, str | None]

    def __post_init__(self) -> None:
        if not _text(self.logical_source, 4096):
            raise SourceIdentityError()
        if (
            not isinstance(self.connection_generation, tuple)
            or len(self.connection_generation) != 4
        ):
            raise SourceIdentityError()
        instance_id, pid, url, version = self.connection_generation
        if (
            (instance_id is not None and not _text(instance_id, 512))
            or not _created(pid)
            or (version is not None and not _text(version, 128))
        ):
            raise SourceIdentityError()
        invalid = False
        try:
            normalized = normalize_endpoint(url)
        except RuntimeInvalidRequestError:
            invalid = True
        if invalid:
            raise SourceIdentityError()
        object.__setattr__(
            self, "connection_generation", (instance_id, pid, normalized, version)
        )

    def wire(self) -> dict[str, Any]:
        return {
            "logicalSource": self.logical_source,
            "connectionGeneration": list(self.connection_generation),
        }


@dataclass(frozen=True, slots=True)
class VerifiedSource:
    generation: str
    calibration_id: str


class SourceIdentityStore:
    def __init__(self, kv: JsonKeyValueStore, *, owner: str) -> None:
        if not _text(owner, 512):
            raise SourceIdentityError()
        self._kv = kv
        self._owner = owner
        self._lock = asyncio.Lock()
        self._verified: VerifiedSource | None = None
        self._verified_target: SourceTarget | None = None
        self._fenced = False
        self._epoch = 0
        failed = False
        loaded = None
        try:
            loaded = kv.get(SOURCE_IDENTITY_KEY)
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            self._fenced = True
            raise SourceStorageError()
        self._state = (
            copy.deepcopy(dict(loaded))
            if self._valid_state(loaded)
            else self._empty_state()
        )
        self.controls = ControlStore(kv, owner)

    def fence(self) -> None:
        self._epoch += 1
        self._verified = None
        self._verified_target = None

    def assert_current(self, verified: VerifiedSource) -> None:
        if self._fenced:
            raise SourceStorageError()
        if self._verified is None or verified != self._verified:
            raise SourceIdentityError()

    def assert_endpoint(self, verified: VerifiedSource, url: str) -> None:
        """Read-only origin binding; never recalibrate or expose credentials."""
        self.assert_current(verified)
        invalid = False
        try:
            normalized = normalize_endpoint(url)
        except RuntimeInvalidRequestError:
            invalid = True
        if (
            invalid
            or self._verified_target is None
            or normalized != self._verified_target.connection_generation[2]
        ):
            raise SourceIdentityError()

    def session_id(self, verified: VerifiedSource, native_id: str) -> str:
        self.assert_current(verified)
        if not _text(native_id, 512):
            raise SourceIdentityError()
        binding = self.controls.binding(verified.generation, native_id)
        if binding is not None:
            return binding["aa"]
        identity = json.dumps(
            [self._owner, verified.generation, native_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return "opencode-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    async def calibrate(
        self,
        target: SourceTarget,
        fetch_anchor: AnchorFetcher,
        *,
        decision: str = "none",
        confirmation: str | None = None,
    ) -> VerifiedSource:
        async with self._lock:
            if self._fenced:
                raise SourceStorageError()
            if not isinstance(target, SourceTarget) or decision not in (
                "none",
                "continue",
                "new",
            ):
                self.fence()
                raise SourceIdentityError()
            if self._verified is not None and target == self._verified_target:
                return self._verified
            self.fence()
            epoch = self._epoch
            state = copy.deepcopy(self._state)
            challenge = state["challenge"]
            if (
                challenge is not None
                and challenge["target"] == target.wire()
                and challenge["priorGeneration"] == state["generation"]
                and confirmation == challenge["token"]
                and decision in challenge["allowed"]
            ):
                candidate = self._consume(state, target, decision, confirmation)
                self._persist(candidate)
                return self._verify(target, epoch)
            if state["generation"] is None:
                self._require_confirmation(state, target, ("new",))
            if state["logicalSource"] != target.logical_source:
                self._require_confirmation(state, target, ("new",))
            if not state["anchors"]:
                receipt = state["receipt"]
                if (
                    not state["inventoryAcked"]
                    and receipt is not None
                    and receipt["target"] == target.wire()
                    and receipt["generation"] == state["generation"]
                    and state["target"] == target.wire()
                    and state["challenge"] is None
                ):
                    return self._verify(target, epoch)
                self._require_confirmation(state, target, ("continue", "new"))
            matched = False
            conflict = False
            failed = False
            for anchor in state["anchors"]:
                observed = None
                try:
                    observed = await fetch_anchor(anchor["id"])
                except Exception:  # noqa: BLE001
                    failed = True
                if observed is None:
                    continue
                if (
                    not isinstance(observed, Mapping)
                    or not _text(observed.get("id"), 512)
                    or not isinstance(observed.get("time"), Mapping)
                    or not _anchor_created(observed["time"].get("created"))
                ):
                    failed = True
                    continue
                if (
                    observed["id"] == anchor["id"]
                    and observed["time"]["created"] == anchor["created"]
                ):
                    matched = True
                else:
                    conflict = True
            if self._epoch != epoch:
                raise SourceIdentityError()
            if failed:
                raise SourceProbeError()
            if conflict or not matched:
                self._require_confirmation(state, target, ("continue", "new"))
            state["target"] = target.wire()
            state["challenge"] = None
            if self._state["target"] != target.wire():
                state["receipt"] = None
            self._persist(state)
            return self._verify(target, epoch)

    async def record_inventory_acked(
        self, verified: VerifiedSource, *, guard: Callable[[], None] | None = None
    ) -> None:
        if guard is not None and not callable(guard):
            raise TypeError("OpenCode inventory requires a synchronous guard")
        async with self._lock:
            self.assert_current(verified)
            if guard is not None:
                result = guard()
                if result is not None:
                    if inspect.iscoroutine(result):
                        result.close()
                    raise TypeError("OpenCode inventory requires a synchronous guard")
                self.assert_current(verified)
            state = copy.deepcopy(self._state)
            state["inventoryAcked"] = True
            self._persist(state)

    async def record_anchor_after_ack(
        self, verified: VerifiedSource, native_id: str, created: float
    ) -> None:
        async with self._lock:
            self.assert_anchor(verified, native_id, created)
            state = copy.deepcopy(self._state)
            anchors = [item for item in state["anchors"] if item["id"] != native_id]
            anchors.append({"id": native_id, "created": created})
            state["anchors"] = anchors[-MAX_SOURCE_ANCHORS:]
            self._persist(state)

    def assert_anchor(
        self, verified: VerifiedSource, native_id: str, created: float
    ) -> None:
        """Check a known anchor before publication, without recording unACKed facts."""
        self.assert_current(verified)
        if not _text(native_id, 512) or not _anchor_created(created):
            raise SourceIdentityError()
        previous = next(
            (item for item in self._state["anchors"] if item["id"] == native_id), None
        )
        if previous is not None and previous["created"] != created:
            self.fence()
            raise SourceIdentityError()

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": 2,
            "owner": self._owner,
            "generation": None,
            "logicalSource": None,
            "target": None,
            "anchors": [],
            "inventoryAcked": False,
            "challenge": None,
            "receipt": None,
        }

    def _require_confirmation(
        self, state: dict[str, Any], target: SourceTarget, allowed: tuple[str, ...]
    ) -> None:
        challenge = state["challenge"]
        if not (
            challenge is not None
            and challenge["target"] == target.wire()
            and challenge["priorGeneration"] == state["generation"]
            and challenge["allowed"] == list(allowed)
        ):
            challenge = {
                "token": secrets.token_hex(32),
                "target": target.wire(),
                "priorGeneration": state["generation"],
                "allowed": list(allowed),
            }
            state["challenge"] = challenge
            state["receipt"] = None
            self._persist(state)
        raise SourceIdentityError(
            challenge_token=challenge["token"], allowed_decisions=allowed
        )

    def _consume(
        self,
        state: dict[str, Any],
        target: SourceTarget,
        decision: str,
        confirmation: str,
    ) -> dict[str, Any]:
        prior = state["generation"]
        if decision == "new":
            state["generation"] = str(uuid.uuid4())
        state["anchors"] = []
        state["logicalSource"] = target.logical_source
        state["target"] = target.wire()
        state["inventoryAcked"] = False
        state["challenge"] = None
        state["receipt"] = {
            "token": confirmation,
            "decision": decision,
            "target": target.wire(),
            "priorGeneration": prior,
            "generation": state["generation"],
        }
        return state

    def _verify(self, target: SourceTarget, epoch: int) -> VerifiedSource:
        if epoch != self._epoch or self._fenced:
            raise SourceIdentityError()
        verified = VerifiedSource(self._state["generation"], str(uuid.uuid4()))
        self._verified_target = target
        self._verified = verified
        return verified

    def _persist(self, state: dict[str, Any]) -> None:
        # Valid v1 integer anchors migrate on a normal lifecycle write only.
        # Construction/read alone never consumes confirmation or rewrites KV.
        state["version"] = 2
        failed = False
        try:
            self._kv.set(SOURCE_IDENTITY_KEY, state)
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            self.fence()
            self._fenced = True
            raise SourceStorageError()
        self._state = state

    def _valid_target(self, value: Any) -> bool:
        if not isinstance(value, Mapping) or set(value) != {
            "logicalSource",
            "connectionGeneration",
        }:
            return False
        if not isinstance(value["connectionGeneration"], list):
            return False
        valid = False
        try:
            target = SourceTarget(
                value["logicalSource"], tuple(value["connectionGeneration"])
            )
            valid = target.wire() == value
        except SourceIdentityError:
            pass
        return valid

    def _valid_state(self, state: Any) -> bool:
        if not isinstance(state, Mapping) or set(state) != set(self._empty_state()):
            return False
        if (
            type(state["version"]) is not int
            or state["version"] not in (1, 2)
            or state["owner"] != self._owner
            or type(state["inventoryAcked"]) is not bool
            or not isinstance(state["anchors"], list)
            or len(state["anchors"]) > MAX_SOURCE_ANCHORS
        ):
            return False
        if state["generation"] is None:
            if (
                state["logicalSource"] is not None
                or state["target"] is not None
                or state["anchors"]
                or state["inventoryAcked"]
                or state["receipt"] is not None
            ):
                return False
        elif (
            not _generation(state["generation"])
            or not _text(state["logicalSource"], 4096)
            or not self._valid_target(state["target"])
            or state["target"]["logicalSource"] != state["logicalSource"]
        ):
            return False
        ids = set()
        for anchor in state["anchors"]:
            if (
                not isinstance(anchor, Mapping)
                or set(anchor) != {"id", "created"}
                or not _text(anchor["id"], 512)
                or not (
                    _created(anchor["created"])
                    if state["version"] == 1
                    else _anchor_created(anchor["created"])
                )
                or anchor["id"] in ids
            ):
                return False
            ids.add(anchor["id"])
        challenge = state["challenge"]
        if challenge is not None and (
            not isinstance(challenge, Mapping)
            or set(challenge) != {"token", "target", "priorGeneration", "allowed"}
            or not _token(challenge["token"])
            or not self._valid_target(challenge["target"])
            or challenge["priorGeneration"] != state["generation"]
            or challenge["allowed"] not in [["new"], ["continue", "new"]]
            or (state["generation"] is None and challenge["allowed"] != ["new"])
        ):
            return False
        receipt = state["receipt"]
        return receipt is None or not (
            not isinstance(receipt, Mapping)
            or set(receipt)
            != {"token", "decision", "target", "priorGeneration", "generation"}
            or not _token(receipt["token"])
            or receipt["decision"] not in ("continue", "new")
            or not self._valid_target(receipt["target"])
            or receipt["target"] != state["target"]
            or receipt["generation"] != state["generation"]
            or not _generation(receipt["generation"])
            or (
                receipt["priorGeneration"] is not None
                and not _generation(receipt["priorGeneration"])
            )
            or (
                receipt["decision"] == "continue"
                and receipt["generation"] != receipt["priorGeneration"]
            )
            or challenge is not None
        )
