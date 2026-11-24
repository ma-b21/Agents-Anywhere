"""Bounded local write-ahead journal. No prompts or native credentials are stored.

An uncertain admission is deliberately never evicted/replayed. Exhaustion or
corruption disables writes rather than making a retry execute twice.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from connector.runtime_protocol.errors import (
    RuntimeConflictError,
    RuntimeUnavailableError,
)

KEY = "opencode.controlJournal"
MAX_BINDINGS = 1024
MAX_OPERATIONS = 4096


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def _text(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and all(ord(c) >= 32 and ord(c) != 127 for c in value)
    )


class ControlStorageError(RuntimeUnavailableError):
    code = "opencode_control_storage_error"

    def __init__(self):
        super().__init__("OpenCode control storage requires repair before writing")


class ControlStore:
    def __init__(self, kv, owner: str):
        self._kv, self._owner = kv, owner
        self._failed = False
        try:
            loaded = kv.get(KEY)
            state = (
                copy.deepcopy(loaded)
                if loaded is not None
                else {"version": 1, "owner": owner, "bindings": {}, "operations": {}}
            )
            self._validate(state)
        except Exception:  # noqa: BLE001 -- sanitize private storage failures
            raise ControlStorageError() from None
        self._state = state

    def _validate(self, state):
        if (
            not isinstance(state, dict)
            or set(state) != {"version", "owner", "bindings", "operations"}
            or type(state["version"]) is not int
            or state["version"] != 1
            or state["owner"] != self._owner
        ):
            raise ValueError()
        bindings, operations = state["bindings"], state["operations"]
        if (
            not isinstance(bindings, dict)
            or len(bindings) > MAX_BINDINGS
            or not isinstance(operations, dict)
            or len(operations) > MAX_OPERATIONS
        ):
            raise ValueError()
        pairs = set()
        for key, b in bindings.items():
            if (
                not isinstance(b, dict)
                or set(b)
                != {
                    "generation",
                    "native",
                    "aa",
                    "takeover",
                    "created",
                    "released",
                    "origin",
                    "head",
                    "busy",
                    "confirmed",
                    "frozen",
                }
                or not all(_text(b[k]) for k in ("generation", "native", "aa"))
                or not b["native"].startswith("ses_")
                or type(b["takeover"]) is not bool
                or type(b["released"]) is not bool
                or b["origin"] not in ("created", "imported")
                or type(b["confirmed"]) is not bool
                or type(b["frozen"]) is not bool
                or (b["head"] is not None and not _text(b["head"]))
                or (
                    b["busy"] is not None
                    and (
                        type(b["busy"]) not in (int, float)
                        or not 0 <= b["busy"] <= 253402300799000
                    )
                )
                or (
                    b["created"] is not None
                    and (
                        type(b["created"]) not in (int, float)
                        or not 0 <= b["created"] <= 253402300799000
                    )
                )
                or key != digest([b["generation"], b["native"]])
                or (b["generation"], b["aa"]) in pairs
            ):
                raise ValueError()
            pairs.add((b["generation"], b["aa"]))
        for key, op in operations.items():
            if (
                not isinstance(op, dict)
                or set(op)
                != {"binding", "id", "fingerprint", "kind", "status", "clientId"}
                or op["binding"] not in bindings
                or not _text(op["id"])
                or not _text(op["fingerprint"])
                or len(op["fingerprint"]) != 64
                or op["kind"]
                not in ("create", "queue", "steer", "selection", "options")
                or op["status"] not in ("prepared", "accepted", "observed", "rejected")
                or (op["clientId"] is not None and not _text(op["clientId"]))
                or key != digest([op["binding"], op["id"]])
            ):
                raise ValueError()

    def _persist(self, state):
        if self._failed:
            raise ControlStorageError()
        try:
            self._validate(state)
            self._kv.set(KEY, state)
        except Exception:  # noqa: BLE001 -- do not expose KV paths or contents
            self._failed = True
            raise ControlStorageError() from None
        self._state = state

    def binding(self, generation, native):
        if self._failed:
            raise ControlStorageError()
        return copy.deepcopy(self._state["bindings"].get(digest([generation, native])))

    def native_for(self, generation, aa):
        if self._failed:
            raise ControlStorageError()
        return next(
            (
                b["native"]
                for b in self._state["bindings"].values()
                if b["generation"] == generation and b["aa"] == aa
            ),
            None,
        )

    def claim_create(self, generation, aa, client_id):
        for op in self._state["operations"].values():
            b = self._state["bindings"][op["binding"]]
            if (
                b["generation"] == generation
                and op["kind"] == "create"
                and op["clientId"] == client_id
                and b["aa"] != aa
            ):
                raise RuntimeConflictError(
                    "OpenCode create request already belongs to another AA session"
                )

    def bind(
        self, generation, native, aa, *, takeover=False, created=None, origin="imported"
    ):
        previous = self.binding(generation, native)
        if previous is not None:
            if previous["aa"] != aa:
                raise RuntimeConflictError("OpenCode session is already bound")
            return previous
        if self.native_for(generation, aa) is not None:
            raise RuntimeConflictError("AA session is already bound to OpenCode")
        if len(self._state["bindings"]) >= MAX_BINDINGS:
            raise ControlStorageError()
        state = copy.deepcopy(self._state)
        state["bindings"][digest([generation, native])] = {
            "generation": generation,
            "native": native,
            "aa": aa,
            "takeover": takeover,
            "created": created,
            "released": False,
            "origin": origin,
            "head": None,
            "busy": None,
            "confirmed": origin == "created",
            "frozen": False,
        }
        self._persist(state)
        return self.binding(generation, native)

    def update_binding(self, generation, native, *, takeover=None, created=None):
        key = digest([generation, native])
        b = self.binding(generation, native)
        if b is None:
            raise ControlStorageError()
        if created is not None and b["created"] is not None and b["created"] != created:
            raise RuntimeConflictError("OpenCode native session identity changed")
        state = copy.deepcopy(self._state)
        if created is not None:
            state["bindings"][key]["created"] = created
        if takeover is not None:
            state["bindings"][key]["takeover"] = takeover
            state["bindings"][key]["released"] = not takeover
        self._persist(state)

    def prepare(self, generation, native, op_id, fingerprint, kind, client_id=None):
        binding = digest([generation, native])
        key = digest([binding, op_id])
        previous = self._state["operations"].get(key)
        if previous is not None:
            if previous["fingerprint"] != fingerprint or previous["kind"] != kind:
                raise RuntimeConflictError(
                    "OpenCode message identity was reused with different input"
                )
            return copy.deepcopy(previous), False
        if len(self._state["operations"]) >= MAX_OPERATIONS:
            raise ControlStorageError()
        state = copy.deepcopy(self._state)
        state["operations"][key] = {
            "binding": binding,
            "id": op_id,
            "fingerprint": fingerprint,
            "kind": kind,
            "status": "prepared",
            "clientId": client_id,
        }
        self._persist(state)
        return copy.deepcopy(state["operations"][key]), True

    def operation(self, generation, native, op_id):
        if self._failed:
            raise ControlStorageError()
        return copy.deepcopy(
            self._state["operations"].get(digest([digest([generation, native]), op_id]))
        )

    def activity(
        self,
        generation,
        native,
        *,
        head=None,
        busy=None,
        frozen=False,
        observed_id=None,
    ):
        state = copy.deepcopy(self._state)
        b = state["bindings"][digest([generation, native])]
        b.update(head=head, busy=busy, frozen=frozen, confirmed=True)
        if observed_id is not None:
            op = state["operations"].get(
                digest([digest([generation, native]), observed_id])
            )
            if (
                op is not None
                and op["kind"] in ("queue", "steer")
                and op["status"] == "accepted"
            ):
                op["status"] = "observed"
        self._persist(state)

    def finish(self, generation, native, op_id, status):
        state = copy.deepcopy(self._state)
        state["operations"][digest([digest([generation, native]), op_id])]["status"] = (
            status
        )
        self._persist(state)

    def client_id(self, generation, native, message_id):
        if self._failed:
            raise ControlStorageError()
        op = self._state["operations"].get(
            digest([digest([generation, native]), message_id])
        )
        return op["clientId"] if op is not None else None
