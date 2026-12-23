"""Bounded local write-ahead journal. No prompts or native credentials are stored.

An uncertain admission is deliberately never evicted/replayed. Exhaustion or
corruption disables writes rather than making a retry execute twice.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from typing import Any

from connector.runtime_protocol.errors import (
    RuntimeConflictError,
    RuntimeUnavailableError,
)

KEY = "opencode.controlJournal"
_LEGACY_BINDINGS = 1024
_LEGACY_OPERATIONS = 4096
_MAX_DB_BYTES = 256 * 1024 * 1024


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
        self.path = (
            kv.path.with_suffix(".opencode-control.sqlite")
            if hasattr(kv, "path")
            else None
        )
        self._marker = None
        try:
            state = kv.get(KEY)
            if state is None:
                if (
                    self.path is not None
                    and self.path.exists()
                    and self.path.stat().st_size
                ):
                    raise ControlStorageError()
                return  # Discovery/read-only imports do not create a journal.
            if state.get("version") == 1:
                self._validate(state)
                self._initialize(state)
                return
            if (
                state.get("owner") != owner
                or state.get("version") != 2
                or set(state)
                not in (
                    {"version", "owner", "database"},
                    {"version", "owner", "database", "migrating"},
                )
                or uuid.UUID(state["database"]).hex != state["database"]
            ):
                raise ControlStorageError()
            self._marker = state
            if "migrating" in state:
                self._validate(state["migrating"])
                self._initialize(state["migrating"])
            else:
                with self._transaction() as db:
                    if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                        raise ControlStorageError()
        except Exception:  # noqa: BLE001 -- never expose storage paths
            raise ControlStorageError() from None

    def _initialize(self, legacy):
        # Store the generation marker BEFORE committing any data. A crash between
        # the DB commit and the final KV switch can replay this migration only.
        with closing(self._connect(create=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            populated = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
            ).fetchone()
            current = self._kv.get(KEY)
            if self._marker is None:
                if (
                    populated
                    or current != legacy
                    and not (current is None and legacy == self._empty())
                ):
                    raise ControlStorageError()
                self._marker = {
                    "version": 2,
                    "owner": self._owner,
                    "database": uuid.uuid4().hex,
                    "migrating": legacy,
                }
                self._kv.set(KEY, self._marker)
            elif current != self._marker:
                raise ControlStorageError()
            if not populated:
                db.execute("CREATE TABLE header(owner TEXT, token TEXT)")
                db.execute(
                    "INSERT INTO header VALUES(?,?)",
                    (self._owner, self._marker["database"]),
                )
                db.execute(
                    "CREATE TABLE bindings(key TEXT PRIMARY KEY, generation TEXT NOT NULL, "
                    "aa TEXT NOT NULL, native TEXT NOT NULL, data TEXT NOT NULL,"
                    "UNIQUE(generation,aa), UNIQUE(generation,native))"
                )
                db.execute(
                    "CREATE TABLE ops(binding TEXT REFERENCES bindings(key), id TEXT, "
                    "kind TEXT NOT NULL, fingerprint TEXT NOT NULL, clientId TEXT, "
                    "status TEXT NOT NULL, choices TEXT, PRIMARY KEY(binding,id)) WITHOUT ROWID"
                )
                db.execute("CREATE INDEX creates ON ops(clientId) WHERE kind='create'")
                for key, b in legacy["bindings"].items():
                    self._insert_binding(db, key, b)
                for op in legacy["operations"].values():
                    db.execute(
                        "INSERT INTO ops(binding,id,kind,fingerprint,clientId,status) "
                        "VALUES(:binding,:id,:kind,:fingerprint,:clientId,:status)",
                        op,
                    )
                for op in legacy["operations"].values():
                    if op["kind"] in ("queue", "steer"):
                        self._compact(db, op["binding"], op["id"])
            self._verify(db)
        marker = {k: v for k, v in self._marker.items() if k != "migrating"}
        self._kv.set(KEY, marker)
        self._marker = marker

    def _connect(self, *, create=False):
        if self.path is None or self.path.is_symlink():
            raise ControlStorageError()
        if self.path.exists() and self.path.stat().st_size > _MAX_DB_BYTES:
            raise ControlStorageError()
        mode = "rwc" if create else "rw"
        db = sqlite3.connect(
            self.path.as_uri() + "?mode=" + mode, uri=True, timeout=0.25
        )
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(f"PRAGMA max_page_count={_MAX_DB_BYTES // 4096}")
            if db.execute("PRAGMA page_size").fetchone()[0] != 4096:
                raise ControlStorageError()
            return db
        except BaseException:
            db.close()
            raise

    def _verify(self, db):
        row = db.execute("SELECT owner,token FROM header").fetchone()
        if row is None or tuple(row) != (self._owner, self._marker["database"]):
            raise ControlStorageError()

    @contextmanager
    def _transaction(self, *, write=False):
        if self._failed:
            raise ControlStorageError()
        try:
            if self._marker is None:
                if not write:
                    if (
                        self.path is not None
                        and self.path.exists()
                        and self.path.stat().st_size
                    ):
                        raise ControlStorageError()
                    yield None
                    return
                self._initialize(self._empty())
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                self._verify(db)
                yield db
        except RuntimeConflictError:
            raise
        except Exception:  # noqa: BLE001 -- quarantine the store until restart
            self._failed = True
            raise ControlStorageError() from None

    def _empty(self):
        return {"version": 1, "owner": self._owner, "bindings": {}, "operations": {}}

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
            or len(bindings) > _LEGACY_BINDINGS
            or not isinstance(operations, dict)
            or len(operations) > _LEGACY_OPERATIONS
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
                not in (
                    "create",
                    "queue",
                    "steer",
                    "selection",
                    "options",
                    "interaction",
                    "command",
                )
                or op["status"] not in ("prepared", "accepted", "observed", "rejected")
                or (op["clientId"] is not None and not _text(op["clientId"]))
                or key != digest([op["binding"], op["id"]])
            ):
                raise ValueError()

    def _read_binding(self, db, key):
        if db is None:
            return None
        row = db.execute(
            "SELECT generation,aa,native,data FROM bindings WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return None
        b = json.loads(row["data"])
        self._validate({**self._empty(), "bindings": {key: b}})
        if any(b[field] != row[field] for field in ("generation", "aa", "native")):
            raise ControlStorageError()
        return b

    @staticmethod
    def _insert_binding(db, key, b):
        db.execute(
            "INSERT INTO bindings VALUES(?,?,?,?,?)",
            (key, b["generation"], b["aa"], b["native"], json.dumps(b)),
        )

    def _update(self, db, key, b):
        self._validate({**self._empty(), "bindings": {key: b}})
        db.execute("UPDATE bindings SET data=? WHERE key=?", (json.dumps(b), key))

    def binding(self, generation, native):
        with self._transaction() as db:
            return self._read_binding(db, digest([generation, native]))

    def native_for(self, generation, aa):
        with self._transaction() as db:
            if db is None:
                return None
            row = db.execute(
                "SELECT key FROM bindings WHERE generation=? AND aa=?", (generation, aa)
            ).fetchone()
            return self._read_binding(db, row["key"])["native"] if row else None

    def claim_create(self, generation, aa, client_id):
        with self._transaction() as db:
            if (
                db is not None
                and db.execute(
                    "SELECT 1 FROM ops JOIN bindings ON bindings.key=ops.binding "
                    "WHERE kind='create' AND clientId=? AND generation=? AND aa<>?",
                    (client_id, generation, aa),
                ).fetchone()
            ):
                raise RuntimeConflictError(
                    "OpenCode create request already belongs to another AA session"
                )

    def bind(
        self, generation, native, aa, *, takeover=False, created=None, origin="imported"
    ):
        key = digest([generation, native])
        with self._transaction(write=True) as db:
            b = self._read_binding(db, key)
            if b is not None:
                if b["aa"] != aa:
                    raise RuntimeConflictError("OpenCode session is already bound")
                return b
            if db.execute(
                "SELECT 1 FROM bindings WHERE generation=? AND aa=?", (generation, aa)
            ).fetchone():
                raise RuntimeConflictError("AA session is already bound to OpenCode")
            b = {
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
            self._validate({**self._empty(), "bindings": {key: b}})
            self._insert_binding(db, key, b)
            return b

    def update_binding(self, generation, native, *, takeover=None, created=None):
        key = digest([generation, native])
        with self._transaction(write=True) as db:
            b = self._read_binding(db, key)
            if created is not None:
                if b["created"] is not None and b["created"] != created:
                    raise RuntimeConflictError(
                        "OpenCode native session identity changed"
                    )
                b["created"] = created
            if takeover is not None:
                b.update(takeover=takeover, released=not takeover)
            self._update(db, key, b)

    @staticmethod
    def _compact(db, key, msg):
        # A prompt fingerprint already commits to the text, ID and delivery.
        # Keep the choice fingerprint too. Incomplete pre-prompt intents must
        # stay separate until a prompt is durably recorded.
        prefix = "options-" + msg
        row = db.execute(
            "SELECT fingerprint FROM ops WHERE binding=? AND id=?", (key, prefix)
        ).fetchone()
        db.execute(
            "UPDATE ops SET choices=? WHERE binding=? AND id=?",
            (row[0] if row else digest({}), key, msg),
        )
        db.execute(
            "DELETE FROM ops WHERE binding=? AND id IN (?,?,?,?)",
            (
                key,
                prefix,
                "input-" + msg,
                "selection-agent-" + msg,
                "selection-model-" + msg,
            ),
        )

    def _operation(self, db, key, op_id):
        if db is None:
            return None
        row = db.execute(
            "SELECT * FROM ops WHERE binding=? AND id=?", (key, op_id)
        ).fetchone()
        if row is None:
            return None
        op = dict(row)
        choices = op.pop("choices")
        if op["kind"] in ("queue", "steer") and (
            not _text(choices) or len(choices) != 64
        ):
            raise ControlStorageError()
        self._validate(
            {
                **self._empty(),
                "bindings": {key: self._read_binding(db, key)},
                "operations": {digest([key, op_id]): op},
            }
        )
        return {**op, "choices": choices}

    def prepare(
        self,
        generation,
        native,
        op_id,
        fingerprint,
        kind,
        client_id=None,
        *,
        choices=None,
    ):
        key = digest([generation, native])
        with self._transaction(write=True) as db:
            previous = self._operation(db, key, op_id)
            if previous is not None:
                if (
                    previous["fingerprint"] != fingerprint
                    or previous["kind"] != kind
                    or previous["clientId"] != client_id
                    or choices is not None
                    and previous["choices"] != choices
                ):
                    raise RuntimeConflictError(
                        "OpenCode message identity was reused with different input"
                    )
                return previous, False
            db.execute(
                "INSERT INTO ops(binding,id,kind,fingerprint,clientId,status) VALUES(?,?,?,?,?,'prepared')",
                (key, op_id, kind, fingerprint, client_id),
            )
            if kind in ("queue", "steer"):
                self._compact(db, key, op_id)
            saved = self._operation(db, key, op_id)
            if choices is not None and saved["choices"] != choices:
                raise RuntimeConflictError(
                    "OpenCode selection changed during admission"
                )
            return saved, True

    def operation(self, generation, native, op_id):
        with self._transaction() as db:
            return self._operation(db, digest([generation, native]), op_id)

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
        key = digest([generation, native])
        with self._transaction(write=True) as db:
            b = self._read_binding(db, key)
            b.update(head=head, busy=busy, frozen=frozen, confirmed=True)
            self._update(db, key, b)
            if observed_id is not None:
                db.execute(
                    "UPDATE ops SET status='observed' WHERE binding=? AND id=? "
                    "AND kind IN ('queue','steer') AND status='accepted'",
                    (key, observed_id),
                )

    def finish(self, generation, native, op_id, status):
        key = digest([generation, native])
        with self._transaction(write=True) as db:
            if (
                db.execute(
                    "UPDATE ops SET status=? WHERE binding=? AND id=?",
                    (status, key, op_id),
                ).rowcount
                != 1
            ):
                raise ControlStorageError()
            self._operation(db, key, op_id)

    def client_id(self, generation, native, message_id):
        op = self.operation(generation, native, message_id)
        if (
            op is None
            or op["kind"] not in ("queue", "steer")
            or op["status"] == "rejected"
        ):
            return None
        return op["clientId"]
