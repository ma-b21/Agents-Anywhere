"""Bounded receipt digests, never a native replay log or a payload outbox."""

from __future__ import annotations

import copy
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol.errors import RuntimeUnavailableError
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource

CHECKPOINT_KEY = "opencode.sessionReadCheckpoints"
MAX_CHECKPOINT_SESSIONS = 1024
MAX_CHECKPOINT_BYTES = 1024 * 1024
PROJECTION_UNITS = frozenset({"meta", "source", "state"})
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_ATTEMPT = re.compile(r"[0-9a-f]{32}\Z")
_SESSION = re.compile(r"opencode-[0-9a-f]{64}\Z")
_GENERATION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")


class OpenCodeCheckpointError(RuntimeUnavailableError):
    code = "opencode_checkpoint_unavailable"

    def __init__(self, *, capacity: bool = False) -> None:
        super().__init__(
            "OpenCode read checkpoints reached their bounded capacity"
            if capacity
            else "OpenCode read checkpoint storage is unavailable; repair and restart"
        )
        self.capacity = capacity


@dataclass(frozen=True, slots=True)
class CheckpointAttempt:
    generation: str
    session_id: str
    attempt_id: str
    digests: tuple[tuple[str, str], ...]


class ProjectionCheckpointStore:
    """One runtime-owned key lifecycle; synchronous operations on its event loop.

    Multiple non-caching handles require the same identity/KV and the runtime's
    common publication lock across prepare -> send -> anchor -> acknowledge.
    Each operation reloads the document; no document survives an await here.

    Disk facts are not permissions to skip native calibration after a restart or
    Server reconnect. A new attempt supersedes pending digests, never replays an
    old payload. Storage failure fences this store and its verified source.
    """

    def __init__(self, kv: JsonKeyValueStore, identity: SourceIdentityStore):
        self._kv = kv
        self._identity = identity
        self._failed = False

    def _check(self, source: VerifiedSource) -> None:
        if self._failed:
            raise OpenCodeCheckpointError()
        self._identity.assert_current(source)

    def _fail(self) -> None:
        self._failed = True
        self._identity.fence()
        raise OpenCodeCheckpointError()

    def _document(self, source: VerifiedSource) -> dict[str, Any]:
        self._check(source)
        failed = False
        missing = object()
        try:
            # JsonKeyValueStore.get collapses an existing non-object into None.
            # Do not silently overwrite a corrupt owned entry as "absent".
            value = (
                self._kv.read_document()["values"].get(CHECKPOINT_KEY, missing)
                if isinstance(self._kv, JsonKeyValueStore)
                else self._kv.get(CHECKPOINT_KEY)
            )
            if not isinstance(self._kv, JsonKeyValueStore) and value is None:
                value = missing  # Structural KV contract exposes only get().
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            self._fail()
        if value is missing:
            return {"version": 1, "generation": source.generation, "entries": []}
        valid = self._valid_document(value)
        if not valid:
            self._fail()
        if value["generation"] != source.generation:
            return {"version": 1, "generation": source.generation, "entries": []}
        # read_document deserializes a new document on each call. Structural
        # stores may instead expose live entries, which still need detaching.
        return value if type(self._kv) is JsonKeyValueStore else copy.deepcopy(value)

    @staticmethod
    def _valid_document(value: Any) -> bool:
        if (
            not isinstance(value, dict)
            or value.keys() != {"version", "generation", "entries"}
            or type(value["version"]) is not int
            or value["version"] != 1
            or not isinstance(value["generation"], str)
            or not _GENERATION.fullmatch(value["generation"])
            or not isinstance(value["entries"], list)
            or len(value["entries"]) > MAX_CHECKPOINT_SESSIONS
        ):
            return False
        sessions = set()
        for row in value["entries"]:
            if (
                not isinstance(row, dict)
                or row.keys() != {"sessionId", "attempt", "pending", "acked"}
                or not isinstance(row["sessionId"], str)
                or not _SESSION.fullmatch(row["sessionId"])
                or row["sessionId"] in sessions
                or not isinstance(row["attempt"], str)
                or not _ATTEMPT.fullmatch(row["attempt"])
            ):
                return False
            sessions.add(row["sessionId"])
            for key in ("pending", "acked"):
                if not isinstance(row[key], dict) or row[key].keys() - PROJECTION_UNITS:
                    return False
                for digest in row[key].values():
                    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
                        return False
        return (
            len(json.dumps(value, separators=(",", ":")).encode())
            <= MAX_CHECKPOINT_BYTES
        )

    def _persist(self, source: VerifiedSource, document: dict[str, Any]) -> None:
        self._check(source)
        if not self._valid_document(document):
            raise OpenCodeCheckpointError(capacity=True)
        failed = False
        try:
            self._kv.set(CHECKPOINT_KEY, document)
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            self._fail()
        self._check(source)

    def prepare(
        self, source: VerifiedSource, session_id: str, digests: dict[str, str]
    ) -> CheckpointAttempt:
        if (
            not isinstance(session_id, str)
            or not _SESSION.fullmatch(session_id)
            or not isinstance(digests, dict)
            or digests.keys() != PROJECTION_UNITS
            or any(
                not isinstance(value, str) or not _HEX64.fullmatch(value)
                for value in digests.values()
            )
        ):
            raise ValueError("Invalid OpenCode projection checkpoint")
        document = self._document(source)
        entries = document["entries"]
        previous = next(
            (row for row in entries if row["sessionId"] == session_id), None
        )
        if previous is not None:
            entries.remove(previous)
        elif len(entries) >= MAX_CHECKPOINT_SESSIONS:
            evict = next(
                (i for i, row in enumerate(entries) if not row["pending"]), None
            )
            if evict is None:
                raise OpenCodeCheckpointError(capacity=True)
            entries.pop(evict)
        attempt_id = secrets.token_hex(16)
        entries.append(
            {
                "sessionId": session_id,
                "attempt": attempt_id,
                "pending": dict(digests),
                "acked": dict(previous["acked"]) if previous else {},
            }
        )
        self._persist(source, document)
        return CheckpointAttempt(
            source.generation, session_id, attempt_id, tuple(sorted(digests.items()))
        )

    def acknowledge(
        self,
        source: VerifiedSource,
        attempt: CheckpointAttempt,
        accepted: frozenset[str],
    ) -> bool:
        self._check(source)
        if (
            not isinstance(attempt, CheckpointAttempt)
            or attempt.generation != source.generation
            or not isinstance(attempt.session_id, str)
            or not _SESSION.fullmatch(attempt.session_id)
            or not isinstance(attempt.attempt_id, str)
            or not _ATTEMPT.fullmatch(attempt.attempt_id)
            or not isinstance(attempt.digests, tuple)
            or len(attempt.digests) != len(PROJECTION_UNITS)
            or any(
                not isinstance(pair, tuple)
                or len(pair) != 2
                or not isinstance(pair[0], str)
                or pair[0] not in PROJECTION_UNITS
                or not isinstance(pair[1], str)
                or not _HEX64.fullmatch(pair[1])
                for pair in attempt.digests
            )
            or not isinstance(accepted, frozenset)
            or accepted - PROJECTION_UNITS
        ):
            return False
        document = self._document(source)
        row = next(
            (
                entry
                for entry in document["entries"]
                if entry["sessionId"] == attempt.session_id
            ),
            None,
        )
        digests = dict(attempt.digests)
        if digests.keys() != PROJECTION_UNITS:
            return False
        if row is None or row["attempt"] != attempt.attempt_id:
            return False
        if any(row["pending"].get(key) != digests.get(key) for key in accepted):
            return False
        if accepted:
            for key in accepted:
                row["acked"][key] = row["pending"].pop(key)
            self._persist(source, document)
        return True
